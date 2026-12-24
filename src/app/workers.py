"""
Worker threads for the WQM-1 v2 firmware.

Each worker owns one I/O domain and exposes:
- ``name``       — liveness/error-counter key
- ``interval_s`` — current cadence (re-read every cycle, so hot config
                   changes and adaptive sampling apply live)
- ``step()``     — one unit of work; exceptions are caught by the runner

``run_forever(stop_event, state, on_error)`` is the shared runner: step,
beat, wait. A crashing step never kills the thread — it logs, bumps the
error counter, applies backoff, and tries again (graceful degradation:
sampling + relay rules keep running while cloud/GPS/LoRa are down).
"""

import json
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, TypeVar

from app.state import StateStore
from cloud.client import RESULT_POST_DROP
from cloud.device_commands import HANDLED_COMMANDS_MAX
from cloud.register import STOP_BACKOFF_S, attempt_register, set_config_path
from utils import wifi_change
from utils.config import FIRMWARE_VERSION
from utils.device_keys import load_http_key, load_register_state

logger = logging.getLogger("wqm1.workers")

# What a sensor read returns: a bare float from `read()`, a SensorResult from
# `read_detailed()`. `_safe_read` wraps either without caring which.
_T = TypeVar("_T")

# After this many consecutive failures a worker backs off to its max backoff
# and the supervisor lights the FAULT LED.
FAULT_STREAK = 5
_BACKOFF_S = (5, 15, 30, 60)


def _cloud_http_ready(cloud: Any, settings: Any) -> bool:
    """True when heartbeat / ingest / commands should run.

    A CloudClient with an empty key idles until self-registration stores one.
    Test doubles that have no ``_api_key`` attribute are treated as ready.
    ``cloud_enabled`` is only enforced when the settings object carries it.
    """
    if hasattr(settings, "cloud_enabled") and not settings.cloud_enabled:
        return False
    if not hasattr(cloud, "_api_key"):
        return True
    return bool(cloud._api_key)


class Worker:
    """Base class — subclasses set name/error_bucket and implement step()."""

    name = "worker"
    error_bucket = "sensor"

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self.consecutive_errors = 0

    def interval_s(self) -> float:
        raise NotImplementedError

    def step(self) -> None:
        raise NotImplementedError

    def _idle(self, stop_event: threading.Event, wait: float) -> None:
        """Sleep until the next step, stop, or a subclass wake-up."""
        if wait > 0:
            stop_event.wait(wait)

    def run_forever(
        self,
        stop_event: threading.Event,
        state: StateStore,
        on_fault: Callable[[str], None] | None = None,
    ) -> None:
        """Run until stop_event; called as a thread target by the supervisor."""
        while not stop_event.is_set():
            started = self._clock()
            try:
                self.step()
                self.consecutive_errors = 0
            except Exception as e:  # noqa: BLE001 — the runner is the failure boundary
                self.consecutive_errors += 1
                state.incr_error(self.error_bucket)
                logger.error(
                    "%s step failed (streak %d): %s",
                    self.name,
                    self.consecutive_errors,
                    e,
                    exc_info=self.consecutive_errors == 1,
                )
                if self.consecutive_errors >= FAULT_STREAK and on_fault:
                    on_fault(self.name)
            state.beat(self.name)
            elapsed = self._clock() - started
            wait = max(0.0, self.interval_s() - elapsed)
            if self.consecutive_errors:
                backoff = _BACKOFF_S[min(self.consecutive_errors - 1, len(_BACKOFF_S) - 1)]
                wait = max(wait, float(backoff))
            self._idle(stop_event, wait)


# The reading columns that carry an actual measurement. Position/battery/relay
# state are metadata: a row holding only those is not a reading, and the cloud
# rejects it as "Missing sensors data".
_SENSOR_FIELDS = (
    "ph",
    "tds_ppm",
    "turbidity_ntu",
    "orp_mv",
    "temp_c",
    "chlorine_mgl",
    "conductivity_uscm",
    "salinity_ppt",
    # Flow meter (2.3.0): the lifetime totalizer and the rate. A row carrying
    # only the totalizer is a reading — an idle AWG's frozen register is a
    # measurement of zero production, and the cloud accrues from it.
    "flow_total_gal",
    "flow_rate_gpm",
)


class SamplingWorker(Worker):
    """Reads all sensors, evaluates relay rules, stores the reading.

    Optional collaborators (wired when the sensing package is enabled):
    ``monitor`` (SensorMonitor: flatline/spike/drift events + rule
    suspension), ``adaptive`` (AdaptiveSampler: dynamic cadence),
    ``irrigation_hold`` (IrrigationHold: evaluated once per cycle, right
    after the rules), ``apple_home`` (AppleHomeBridge: handed the reading and
    the hold's state after both, so the Home app sees what the unit stored).
    """

    name = "sampling"
    error_bucket = "sensor"

    def __init__(
        self,
        settings_provider: Callable[[], Any],
        sensors: dict[str, Any],
        db: Any,
        rules: Any,
        relays: Any,
        leds: Any,
        health: Any,
        state: StateStore,
        monitor: Any = None,
        adaptive: Any = None,
        clock: Callable[[], float] = time.monotonic,
        now_utc: Callable[[], datetime] | None = None,
        clock_source: Callable[[], str] | None = None,
        irrigation_hold: Any = None,
        apple_home: Any = None,
        home_assistant: Any = None,
        maintenance: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(clock)
        self._settings = settings_provider
        # Optional boot hook: retry a sensor that failed to initialise.
        # Exceptions are logged once — a retry that raises every cycle would
        # be the same spam loop a fatal init used to cause via systemd.
        self._maintenance = maintenance
        self._maintenance_logged = False
        # Set by the app when the ADC (or the whole sensor set) is faulted,
        # so the empty-reading path says why once instead of "no probes fitted".
        self.hardware_note: str | None = None
        self.irrigation_hold = irrigation_hold
        self.apple_home = apple_home
        self.home_assistant = home_assistant
        self._sensors = sensors  # {"temperature": DS18B20, "ph": ..., "tds": ..., ...}
        # Which clock the timestamp below can be trusted to — 'ntp', 'gps' or
        # 'unsynced' (utils.clock.ClockDiscipline.source). Without a provider
        # nothing has vouched for the clock, and the reading says so.
        self._clock_source: Callable[[], str] = clock_source or (lambda: "unsynced")
        self._db = db
        self._rules = rules
        self._relays = relays
        self._leds = leds
        self._health = health
        self._state = state
        self.monitor = monitor
        self.adaptive = adaptive
        self._no_sensor_cycles = 0
        self._empty_cycles = 0
        # The wall clock a reading is stamped with. Injectable so a virtual
        # unit (sensors/sim) can compress a month into minutes and script a
        # clock jump; a real unit never passes one.
        self._now_utc: Callable[[], datetime] = now_utc or (lambda: datetime.now(UTC))

    def interval_s(self) -> float:
        if self.adaptive is not None:
            try:
                return float(self.adaptive.current_interval_s())
            except Exception as e:  # noqa: BLE001 — adaptive is advisory
                logger.debug("adaptive interval failed: %s", e)
        return float(self._settings().sensor_read_s)

    def _safe_read(self, name: str, fn: Callable[[], _T | None]) -> _T | None:
        """Run a sensor read, swallowing and accounting for a driver failure.

        Generic because it is a try/except wrapper and nothing more: callers
        pass it a `float`-returning `read()` or a `SensorResult`-returning
        `read_detailed()`, and it has no opinion on either. Pinned to `float`
        it silently mistyped every detailed read as a number.
        """
        try:
            return fn()
        except Exception as e:  # noqa: BLE001 — one dead sensor must not stop the rest
            logger.warning("%s read failed: %s", name, e)
            self._state.incr_error("sensor")
            if self._leds:
                self._leds.error_pattern(2)
            return None

    def _read_channel(
        self,
        name: str,
        channel: str,
        sensor: Any,
        status_out: dict[str, str],
        **kwargs: Any,
    ) -> float | None:
        """Read one channel, recording WHY when there is no number.

        Drivers that expose `read_detailed()` return a reason along with the
        value (see sensors/status.py); the rest — pH, ORP, chlorine, the RS485
        probe, and any driver written later — only have `read()`. Falling back
        rather than requiring the richer method keeps this a per-driver upgrade
        instead of a flag day, and means a driver that has not been converted
        behaves exactly as it did before.

        Lives on SamplingWorker, not Worker: it is built on `_safe_read`, which
        is a sampling concern (it counts sensor errors and drives the status
        LEDs). On the base class it type-checked as calling a method half its
        subclasses do not have.
        """
        detailed = getattr(sensor, "read_detailed", None)
        if detailed is None:
            return self._safe_read(name, lambda: sensor.read(**kwargs))

        result = self._safe_read(name, lambda: detailed(**kwargs))
        if result is None:
            # _safe_read swallowed an exception; it already logged and counted.
            return None
        if not result.ok:
            status_out[channel] = result.status
        return result.value

    def step(self) -> None:
        if self._maintenance is not None:
            try:
                self._maintenance()
            except Exception as e:  # noqa: BLE001 — a retry must not stop sampling
                if not self._maintenance_logged:
                    self._maintenance_logged = True
                    logger.error("Deferred hardware retry failed: %s", e)
        # No probe is fitted at all — record nothing.
        #
        # A reading with every sensor field null is not a measurement, and
        # manufacturing one has a cost that is invisible until you go looking:
        # the cloud rejects a sensor-less row outright, the firmware marks it
        # failed_permanent, and it is never retried. A unit sitting with no
        # probes connected quietly builds a graveyard — one field unit reached
        # 13,938 dead rows that way while every heartbeat and diagnostic
        # reported healthy.
        #
        # This first guard catches the cheap case — nothing declared, so there
        # is nothing to sample. It is NOT sufficient on its own: a driver may
        # hand back a live object for absent hardware (DS18B20.__init__ catches
        # NoSensorFoundError and still returns an instance), so a unit that
        # declares a probe it does not physically have sails past here and
        # produces all-null rows anyway. One did, for 1,459 rows in a night.
        # The second guard, below the read, is what actually holds.
        if not any(self._sensors.values()):
            if self.hardware_note:
                # The probes are declared. They were not built because the
                # board or a sensor failed to initialise. Say that once.
                if self._no_sensor_cycles == 0:
                    logger.error("%s", self.hardware_note)
                self._no_sensor_cycles += 1
                return
            if self._no_sensor_cycles == 0:
                logger.warning(
                    "No probes declared fitted — not recording readings. "
                    "Declare the fitted probes in the Service Window "
                    "(Sensors) or in /etc/bluesignal/config.yaml."
                )
            self._no_sensor_cycles += 1
            # Roughly hourly at the default 60 s cadence, so the reason stays
            # discoverable in the journal without flooding it.
            if self._no_sensor_cycles % 60 == 0:
                logger.warning(
                    "Still no probes declared fitted — %d cycles with nothing to record.",
                    self._no_sensor_cycles,
                )
            return
        self._no_sensor_cycles = 0

        temp = self._sensors.get("temperature")
        temp_c = self._safe_read("Temperature", temp.read_temp_c) if temp else None

        # RS485 5-in-1 probe first: one bus read yields pH/EC/temp/TDS/salinity,
        # and its values supersede the analog equivalents (precedence decided
        # at wiring time by which sensors main.py enables). A failed digital
        # read falls back to the analog probes for this cycle rather than
        # blanking the reading.
        multi_s = self._sensors.get("multi485")
        # isinstance rather than a cast: _safe_read is annotated float|None for
        # the scalar probes, and a belt-and-braces check here also protects the
        # cycle if a driver ever returns a scalar where a dict was expected.
        multi_raw = self._safe_read("5-in-1", multi_s.read_all) if multi_s else None
        multi: dict = multi_raw if isinstance(multi_raw, dict) else {}
        if multi.get("temp_c") is not None:
            temp_c = multi["temp_c"]

        ph_s, tds_s, turb_s, orp_s, chlorine_s = (
            self._sensors.get("ph"),
            self._sensors.get("tds"),
            self._sensors.get("turbidity"),
            self._sensors.get("orp"),
            self._sensors.get("chlorine"),
        )
        # Analog pH, TDS and turbidity report a STATUS as well as a value, so
        # a channel with no number this cycle can say why instead of
        # vanishing. See sensors/status.py: clean water is a value, an open
        # or dry probe is a fault, an uncalibrated pH electrode is a fault,
        # and all must reach the customer's dashboard as themselves.
        # `sensor_status` below carries the non-ok ones.
        channel_status: dict[str, str] = {}
        ph = multi.get("ph")
        if ph is None and ph_s:
            ph = self._read_channel("pH", "ph", ph_s, channel_status, temp_c=temp_c)
        tds = multi.get("tds_ppm")
        if tds is None and tds_s:
            tds = self._read_channel("TDS", "tds", tds_s, channel_status, temp_c=temp_c)
        turb = (
            self._read_channel("Turbidity", "turbidity", turb_s, channel_status) if turb_s else None
        )
        orp = self._safe_read("ORP", orp_s.read) if orp_s else None
        chlorine = self._safe_read("Chlorine", chlorine_s.read) if chlorine_s else None

        # Flow meter: one driver, two channels, each with its own status
        # (sensors/flow.py). An unfitted meter is simply absent from the
        # sensors dict, so a unit with no meter stores NULL in both columns
        # and sends neither key — never a zero nobody measured.
        flow_total: float | None = None
        flow_rate: float | None = None
        flow_s = self._sensors.get("flow")
        if flow_s:
            flow_raw = self._safe_read("Flow", flow_s.read_detailed)
            if isinstance(flow_raw, dict):
                for key, result in flow_raw.items():
                    if result is None:
                        continue
                    if result.ok:
                        if key == "flow_total_gal":
                            flow_total = result.value
                        elif key == "flow_rate_gpm":
                            flow_rate = result.value
                    else:
                        channel_status[key] = result.status
                        logger.warning("Flow %s: %s (%s)", key, result.status, result.detail)

        gps = self._state.gps()
        reading = {
            "timestamp": self._now_utc().strftime("%Y-%m-%dT%H:%M:%SZ"),
            "ph": ph,
            "tds_ppm": tds,
            "turbidity_ntu": turb,
            "orp_mv": orp,
            "temp_c": temp_c,
            "chlorine_mgl": chlorine,
            "conductivity_uscm": multi.get("conductivity_uscm"),
            "salinity_ppt": multi.get("salinity_ppt"),
            "flow_total_gal": flow_total,
            "flow_rate_gpm": flow_rate,
            "lat": gps.lat,
            "lon": gps.lon,
            "alt_m": gps.alt_m,
            "relay_state": self._relays.get_state_bitmask() if self._relays else 0,
            # Only non-ok channels appear, so a healthy cycle stores nothing
            # extra. None rather than "{}" keeps the column NULL for those.
            "sensor_status": json.dumps(channel_status) if channel_status else None,
            "clock_source": self._clock_source(),
        }

        # Sensor-health monitoring first: a stuck sensor's rules are suspended
        # BEFORE this cycle's rule evaluation, so a flatlined probe can't keep
        # (or start) actuating a relay on frozen data.
        #
        # `suspended` is None when there is no information this cycle — no
        # monitor, or a monitor that threw — and a SET (possibly empty) when the
        # monitor ran. An empty set is a real answer and must be forwarded: it
        # is how a probe that recovers after a no-data suspension gets its rules
        # (and the irrigation hold's condition) back. This used to forward only
        # a non-empty set, so a sensor suspended after flatline_window_min of
        # no data stayed suspended until the service restarted. A monitor error
        # still forwards nothing, so an exception can never look like recovery.
        suspended: set[str] | None = None
        if self.monitor is not None:
            try:
                for event in self.monitor.observe(reading):
                    if not self._state.emit_event(event):
                        logger.warning("event queue full — dropped %s", event.get("type"))
                suspended = set(self.monitor.suspended_sensors())
            except Exception as e:  # noqa: BLE001 — monitoring must not block sampling
                logger.error("Sensor monitor error: %s", e)

        if self._rules:
            try:
                if suspended is not None and hasattr(self._rules, "set_suspended_sensors"):
                    self._rules.set_suspended_sensors(suspended)
                self._rules.evaluate(reading)
            except Exception as e:  # noqa: BLE001
                logger.error("Rules evaluation error: %s", e)

        if self.irrigation_hold is not None:
            try:
                # Hot: the engine snapshots its settings each cycle (a no-op
                # when nothing changed). No monitor at all means nothing is
                # suspended; a monitor that threw passes None, which the engine
                # reads as "reuse the last known set".
                self.irrigation_hold.configure(self._settings())
                self.irrigation_hold.evaluate(
                    reading, suspended if self.monitor is not None else set()
                )
            except Exception as e:  # noqa: BLE001 — the hold must not stop sampling
                logger.error("Irrigation hold evaluation error: %s", e)

        if self.apple_home is not None:
            try:
                # Same contract as the hold: configure() is hot and cheap, and
                # the accessory is told what the unit measured this cycle plus
                # the hold's contact state. It takes nothing back.
                self.apple_home.configure(self._settings())
                hold_payload = (
                    self.irrigation_hold.payload() if self.irrigation_hold is not None else None
                )
                self.apple_home.update(
                    reading, hold_payload, suspended if self.monitor is not None else set()
                )
            except Exception as e:  # noqa: BLE001 — the accessory must not stop sampling
                logger.error("Apple Home update error: %s", e)

        if self.home_assistant is not None:
            try:
                # Same contract again: the publisher is told what was measured
                # and the hold's contact state, and takes nothing back.
                self.home_assistant.configure(self._settings())
                hold_payload = (
                    self.irrigation_hold.payload() if self.irrigation_hold is not None else None
                )
                self.home_assistant.update(
                    reading, hold_payload, suspended if self.monitor is not None else set()
                )
            except Exception as e:  # noqa: BLE001 — the publisher must not stop sampling
                logger.error("Home Assistant update error: %s", e)

        if self.adaptive is not None:
            try:
                self.adaptive.observe(reading)
            except Exception as e:  # noqa: BLE001
                logger.debug("Adaptive sampler error: %s", e)

        # Nothing measured this cycle — do not persist it.
        #
        # Every sensor field null means no measurement was taken, whatever the
        # reason. The cloud rejects such a row ("Missing sensors data"), the
        # firmware marks it failed_permanent, and it is never retried — so
        # storing it does not record the fault, it only builds a graveyard.
        #
        # The fault is still surfaced, through the channel built for it:
        # _safe_read has already logged each failure and incremented the
        # "sensor" error counter, which rides out on the heartbeat. That is
        # where a dead probe should show up — not as a row the server throws
        # away.
        if all(reading[field] is None for field in _SENSOR_FIELDS):
            self._empty_cycles += 1
            if self.hardware_note:
                if self._empty_cycles == 1:
                    logger.error("%s", self.hardware_note)
                return
            if self._empty_cycles == 1 or self._empty_cycles % 60 == 0:
                logger.warning(
                    "No sensor produced a value (%d cycle(s)) — nothing recorded. "
                    "Check that every declared probe is fitted and reading.",
                    self._empty_cycles,
                )
            return
        self._empty_cycles = 0

        try:
            row_id = self._db.insert_reading(reading)
            self._health.update_last_seen()
            logger.info(
                "Stored id=%d: pH=%s TDS=%s Turb=%s ORP=%s T=%s",
                row_id,
                f"{ph:.2f}" if ph is not None else "N/A",
                f"{tds:.1f}" if tds is not None else "N/A",
                f"{turb:.1f}" if turb is not None else "N/A",
                f"{orp:.1f}" if orp is not None else "N/A",
                f"{temp_c:.1f}°C" if temp_c is not None else "N/A",
            )
        except Exception:
            self._state.incr_error("db")
            if self._leds:
                self._leds.error_pattern(3)
            raise


class GpsWorker(Worker):
    """Acquires GPS fixes (blocking UART reads, up to gps_fix_timeout_s) —
    isolated in its own thread so a slow fix never stalls sampling or LoRa."""

    name = "gps"
    error_bucket = "gps"

    def __init__(
        self,
        settings_provider: Callable[[], Any],
        gps: Any,
        leds: Any,
        state: StateStore,
        clock: Callable[[], float] = time.monotonic,
        on_time: Callable[[datetime | None], Any] | None = None,
    ) -> None:
        super().__init__(clock)
        self._settings = settings_provider
        self._gps = gps
        self._leds = leds
        self._state = state
        # Fed the fix's RMC date+time so the system clock can be disciplined
        # when NTP is absent (utils.clock.ClockDiscipline.observe_gps).
        self._on_time = on_time

    def interval_s(self) -> float:
        return float(self._settings().gps_fix_s)

    def step(self) -> None:
        """Acquire one fix, then put the module back to sleep.

        The unit is bolted to a structure and its coordinate cannot change, so
        this runs daily (see GPS_FIX_MIN_S) rather than every ten minutes, and
        the module spends the interval in power save rather than tracking a
        position nobody asked for.

        The retry is the important part. EXTINT is a toggle with no readback,
        so `wake()` may have done the opposite of what it believes. Rather than
        trusting the bookkeeping, an attempt that yields nothing pulses again
        and tries once more — the module's own output is the only honest
        report of which state it is in. Without this a single desync would
        cost every subsequent fix and never say so.
        """
        if self._gps is None:
            return
        if self._leds:
            self._leds.gps_fix_on()
        try:
            timeout_s = self._settings().gps_fix_timeout_s
            self._gps.wake()
            fix = self._gps.get_fix(timeout_s=timeout_s)
            if fix is None:
                self._gps.resync()
                fix = self._gps.get_fix(timeout_s=timeout_s)

            if fix:
                self._state.set_gps(fix.latitude, fix.longitude, fix.altitude, fix.satellites)
                logger.info("GPS fix: %.6f, %.6f", fix.latitude, fix.longitude)
                if self._on_time is not None:
                    try:
                        self._on_time(getattr(fix, "timestamp", None))
                    except Exception as e:  # noqa: BLE001 — clock discipline never blocks the fix
                        logger.error("clock discipline failed: %s", e)
                self._gps.sleep()
            elif self._state.gps().lat is None:
                # Never had a fix at all: a cold module is a different problem
                # from a drifted toggle, and a full power cycle is the bigger
                # hammer. Leave it awake so the next attempt starts warm.
                self._gps.power_cycle()
            else:
                # We have a known-good coordinate from before and this attempt
                # failed. Nothing is broken about the position we hold, so go
                # back to sleep rather than burning the interval searching.
                self._gps.sleep()
        finally:
            if self._leds:
                self._leds.gps_fix_off()


class RadioWorker(Worker):
    """Owns the SX1262 exclusively: LoRa uplinks + Class-A downlink windows.
    Never blocked by GPS/cloud I/O so RX1/RX2 timing holds."""

    name = "radio"
    error_bucket = "lora"

    def __init__(
        self,
        settings_provider: Callable[[], Any],
        lorawan: Any,
        radio: Any,
        db: Any,
        rules: Any,
        leds: Any,
        health: Any,
        state: StateStore,
        persist_session: Callable[[], None],
        cayenne_encode: Callable[[dict[str, Any]], bytes],
        fport_app: int,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(clock)
        self._settings = settings_provider
        self._lorawan = lorawan
        self._radio = radio
        self._db = db
        self._rules = rules
        self._leds = leds
        self._health = health
        self._state = state
        self._persist_session = persist_session
        self._encode = cayenne_encode
        self._fport = fport_app

    def interval_s(self) -> float:
        return float(self._settings().lora_tx_s)

    def step(self) -> None:
        if not self._lorawan or not self._lorawan.session.joined:
            return
        latest = self._db.get_latest()
        if not latest:
            return
        payload = self._encode(latest)
        if not payload:
            return
        if self._leds:
            self._leds.lora_tx_on()
        try:
            downlink = self._lorawan.send_uplink(payload, fport=self._fport)
            self._persist_session()
            if self._radio:
                rssi = self._radio.get_rssi()
                self._health.update_rssi(rssi)
                self._state.set_lora_rssi(rssi)
            if downlink and self._rules:
                self._rules.process_downlink_command(downlink[0], downlink[1:])
        finally:
            if self._leds:
                self._leds.lora_tx_off()


class CloudSyncWorker(Worker):
    """Drains the SQLite buffer to the cloud (store-and-forward + backfill)."""

    name = "cloud-sync"
    error_bucket = "cloud"

    def __init__(
        self,
        settings_provider: Callable[[], Any],
        cloud: Any,
        db: Any,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(clock)
        self._settings = settings_provider
        self._cloud = cloud
        self._db = db

    def interval_s(self) -> float:
        return float(self._settings().sync_interval_s)

    def step(self) -> None:
        if not _cloud_http_ready(self._cloud, self._settings()):
            return
        n = self._cloud.sync_readings(self._db)
        if n:
            logger.info("Cloud sync: uploaded %d reading(s)", n)


class CommandWorker(Worker):
    """Polls the command queue, applies commands, uploads queued device
    events, and reconciles remote config when the poll signals a new version."""

    name = "cloud-cmd"
    error_bucket = "cloud"

    def __init__(
        self,
        settings_provider: Callable[[], Any],
        cloud: Any,
        state: StateStore,
        apply_command: Callable[[dict[str, Any]], None],
        on_config_version: Callable[[int | None], None] | None = None,
        on_ota_pending: Callable[[], None] | None = None,
        apply_device_command: Callable[[dict[str, Any]], Any] | None = None,
        on_pending_response: Callable[[dict[str, Any]], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(clock)
        self._settings = settings_provider
        self._cloud = cloud
        self._state = state
        self._apply_command = apply_command
        self._on_config_version = on_config_version
        self._on_ota_pending = on_ota_pending
        self._apply_device_command = apply_device_command
        self._on_pending_response = on_pending_response
        self._unposted_device_results: OrderedDict[
            str, tuple[str, Any, str, Callable[[], None] | None]
        ] = OrderedDict()

    def interval_s(self) -> float:
        return float(self._settings().command_poll_s)

    def step(self) -> None:
        if not _cloud_http_ready(self._cloud, self._settings()):
            return
        poll = self._cloud.poll()
        for cmd in poll.get("commands", []):
            try:
                self._apply_command(cmd)
            except Exception as e:  # noqa: BLE001 — one bad command must not stop the rest
                logger.error("Apply command %s failed: %s", cmd.get("id"), e)

        config_version = poll.get("configVersion")
        if self._on_config_version:
            # Fire even when the server reports no config version (None):
            # the handler also owns the periodic water-profile refresh, which
            # must run for devices that have never been remotely configured.
            self._on_config_version(config_version if isinstance(config_version, int) else None)

        if poll.get("otaPending") and self._on_ota_pending:
            self._on_ota_pending()

        self._apply_pending_device_commands()

        # Ship queued device events (monitor findings, config acks, ...).
        for event in self._state.drain_events():
            self._cloud.send_event(
                event.get("type", "degraded"),
                message=event.get("message"),
                sensor=event.get("sensor"),
                details=event.get("details"),
            )

    def _apply_pending_device_commands(self) -> None:
        """GET pending Cloud commands and POST each result. Optional on fakes.

        OTAA credentials ride as a sibling ``lorawan`` object (marketplace
        PR #1909), including when the command list is empty, so the fetch
        runs even without a command dispatcher.
        """
        apply = self._apply_device_command
        post = getattr(self._cloud, "post_command_result", None)
        if apply is not None:
            self._resume_wifi_setup()
            self._retry_unposted_device_results(post)
        fetch = getattr(self._cloud, "fetch_pending_commands", None)
        if not callable(fetch):
            return
        try:
            commands = fetch()
        except Exception as exc:  # noqa: BLE001 — pending must not stall the legacy poll
            logger.error("Fetch pending commands failed: %s", exc)
            return
        if self._on_pending_response:
            resp = getattr(self._cloud, "last_pending_response", None)
            if isinstance(resp, dict) and resp:
                try:
                    self._on_pending_response(resp)
                except Exception as exc:  # noqa: BLE001 — OTAA handoff must not stall commands
                    logger.error("Apply LoRaWAN credentials from pending poll failed: %s", exc)
        if apply is None or not isinstance(commands, list):
            return
        for cmd in commands:
            if not isinstance(cmd, dict):
                continue
            cmd_id = cmd.get("id")
            after_ack: Callable[[], None] | None = None
            try:
                outcome = apply(cmd)
                status = getattr(outcome, "status", "rejected")
                result = getattr(outcome, "result", None)
                message = getattr(outcome, "message", "")
                if status == "applied":
                    maybe_ack = getattr(outcome, "after_ack", None)
                    after_ack = maybe_ack if callable(maybe_ack) else None
            except Exception as exc:  # noqa: BLE001 — one bad command must not stop the rest
                logger.error("Apply device command %s failed: %s", cmd_id, exc)
                status, result, message = "rejected", None, str(exc)
            self._deliver_device_result(
                post, cmd_id, status, result, str(message), after_ack=after_ack
            )

    def _resume_wifi_setup(self) -> None:
        try:
            wifi_change.kick_resume_wifi_setup()
        except Exception:  # noqa: BLE001 — a stuck session must not stall commands
            logger.exception("Could not resume a wifi_setup window")

    def _coalesce_after_ack(
        self, cmd_id: str, after_ack: Callable[[], None] | None
    ) -> Callable[[], None] | None:
        if callable(after_ack):
            return after_ack
        stored = self._unposted_device_results.get(cmd_id)
        if stored and len(stored) > 3 and callable(stored[3]):
            return stored[3]
        return after_ack

    def _retry_unposted_device_results(self, post: Any) -> None:
        if not callable(post) or not self._unposted_device_results:
            return
        for cmd_id, stored in list(self._unposted_device_results.items()):
            status, result, message, *rest = stored
            after_ack = rest[0] if rest else None
            self._deliver_device_result(post, cmd_id, status, result, message, after_ack=after_ack)

    def _deliver_device_result(
        self,
        post: Any,
        cmd_id: Any,
        status: str,
        result: Any,
        message: str,
        after_ack: Callable[[], None] | None = None,
    ) -> None:
        if not callable(post) or not isinstance(cmd_id, str) or not cmd_id:
            return
        after_ack = self._coalesce_after_ack(cmd_id, after_ack)
        posted = post(cmd_id, status, result, message[:200])
        if posted is False:
            if cmd_id not in self._unposted_device_results:
                while len(self._unposted_device_results) >= HANDLED_COMMANDS_MAX:
                    self._unposted_device_results.popitem(last=False)
            self._unposted_device_results[cmd_id] = (
                status,
                result,
                message[:200],
                after_ack,
            )
            logger.warning(
                "Result POST for %s failed; will retry the stored result",
                cmd_id,
            )
            return
        self._unposted_device_results.pop(cmd_id, None)
        if posted == RESULT_POST_DROP:
            logger.warning(
                "Result POST for %s dropped (terminal); will not retry",
                cmd_id,
            )
            return
        if callable(after_ack):
            try:
                wifi_change.mark_acked()
                after_ack()
            except Exception:  # noqa: BLE001 — Cloud already has the result
                logger.exception("After-ack action for %s failed", cmd_id)


class HeartbeatWorker(Worker):
    """Periodic self-report: uptime, buffer depth, disk, temps, link quality,
    error counters, per-sensor plain-language health, config/firmware versions."""

    name = "heartbeat"
    error_bucket = "cloud"

    def __init__(
        self,
        settings_provider: Callable[[], Any],
        cloud: Any,
        db: Any,
        health: Any,
        state: StateStore,
        config_version_provider: Callable[[], int | None],
        sensor_health_provider: Callable[[], dict[str, Any] | None] | None = None,
        on_heartbeat_response: Callable[[dict[str, Any]], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(clock)
        self._settings = settings_provider
        self._cloud = cloud
        self._db = db
        self._health = health
        self._state = state
        self._config_version = config_version_provider
        self._sensor_health = sensor_health_provider
        self._on_heartbeat_response = on_heartbeat_response

    def interval_s(self) -> float:
        return float(self._settings().heartbeat_s)

    def send_now(self) -> bool:
        """Build and send one heartbeat (also used by the `diagnostics` command)."""
        if not _cloud_http_ready(self._cloud, self._settings()):
            return False
        sensor_health = None
        if self._sensor_health is not None:
            try:
                sensor_health = self._sensor_health()
            except Exception as e:  # noqa: BLE001
                logger.debug("sensor health provider failed: %s", e)
        payload = self._health.build_heartbeat(
            db=self._db,
            error_counts=self._state.error_counts(),
            sensor_health=sensor_health,
            config_version=self._config_version(),
            db_path=self._settings().db_path,
        )
        ok = bool(self._cloud.send_heartbeat(payload))
        if ok and self._on_heartbeat_response:
            resp = getattr(self._cloud, "last_heartbeat_response", None)
            if isinstance(resp, dict) and resp:
                self._on_heartbeat_response(resp)
        return ok

    def step(self) -> None:
        self.send_now()


class DeviceRegisterWorker(Worker):
    """POSTs /v2/devices/register once the unit has a link; persists pending state."""

    name = "register"
    error_bucket = "cloud"

    def __init__(
        self,
        settings_provider: Callable[[], Any],
        config_path: str,
        on_api_key: Callable[[str], None] | None = None,
        joined_provider: Callable[[], bool] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(clock)
        self._settings = settings_provider
        self._config_path = config_path
        self._on_api_key = on_api_key
        self._joined_provider = joined_provider
        self._attached_key: str | None = None
        set_config_path(config_path)

    def interval_s(self) -> float:
        state = load_register_state()
        if state.get("status") == "conflict":
            return float(STOP_BACKOFF_S)
        # A revoked key is written as pending by CloudClient. Do not sleep the
        # 1h registered cadence or we would miss it until the next hour.
        if state.get("status") == "registered" and load_http_key():
            return 30.0
        delay = float(state.get("backoff_s") or 5)
        due = float(state.get("next_attempt_unix") or 0)
        wait = due - time.time()
        if wait > 0:
            return min(wait, float(STOP_BACKOFF_S))
        return max(1.0, min(delay, float(STOP_BACKOFF_S)))

    def _attach_key(self, key: str) -> None:
        """Hot-attach a key this process has not handed to Cloud yet.

        The setup page kicks registration in its own thread/process. When it
        wins the race, it persists the key and marks the state registered
        before this worker runs. Returning early without attaching the key
        left CloudClient with an empty key: heartbeat, ingest and command
        polling idled while the separate OTA agent (which reads config.yaml)
        kept polling, so the dashboard showed Offline on a connected unit.
        """
        if not key or self._on_api_key is None or key == self._attached_key:
            return
        self._on_api_key(key)
        self._attached_key = key

    def step(self) -> None:
        state = load_register_state()
        status = str(state.get("status") or "pending")
        if status == "conflict":
            return
        if status == "registered":
            key = load_http_key()
            if key:
                self._attach_key(key)
                return
        due = float(state.get("next_attempt_unix") or 0)
        if due and time.time() < due:
            return
        settings = self._settings()
        # Pass the provider, not a snapshot: a join can finish during HTTP.
        result = attempt_register(
            api_base=getattr(settings, "cloud_api_base", "") or None,
            config_path=self._config_path,
            fw=FIRMWARE_VERSION,
            joined_provider=self._joined_provider,
        )
        if result.get("status") == "registered":
            key = load_http_key()
            if key:
                self._attach_key(key)
