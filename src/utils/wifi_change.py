"""Post-commissioning Change Wi-Fi: open the per-unit setup hotspot from Cloud.

A ``wifi_setup`` command never carries an SSID or a password. The unit
acks Cloud while it is still on the site network, then raises the same
open ``BlueSignal Setup XXXX`` page used at first boot. Ownership, keys, site
config, calibration and stored readings are not touched. The previous
Wi-Fi profile stays saved. If nobody joins a new network within
``WIFI_SETUP_HOLD_S``, the hotspot comes down and the unit reconnects to
that saved network.

Raising and tearing down the hotspot needs root. The firmware process
runs as the install user, so ``begin_wifi_setup`` / ``restore_previous_wifi``
ask ``utils.join_service`` (the existing root helper) to do the radio work.
The session file under ``/run/bluesignal`` is how a restart finds an
acked-but-not-yet-open or already-open window and resumes it.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

from utils import join, join_service, netctl
from utils.atomic import atomic_write_text
from utils.captive_portal import ensure_portal_service
from utils.identity import ap_name

logger = logging.getLogger("wqm1.wifi_change")

WIFI_SETUP_HOLD_S = 600
SESSION_NAME = "wifi-setup-session.json"
SESSION_MODE = 0o644
WATCH_NAME = "wqm1-wifi-setup-watch"
RESUME_NAME = "wqm1-wifi-setup-resume"
WATCH_POLL_S = 1.0
# A Connect tap at the deadline still gets the join budget.
WATCH_JOIN_GRACE_S = netctl.JOIN_BUDGET_S
DONE_STATUSES = frozenset({"", "joined", "expired", "pending", "aborted"})

_SESSION_LOCK = threading.Lock()
_BEGIN_LOCK = threading.Lock()
_RESUME_LOCK = threading.Lock()
_WATCH_STARTED = False
_RESUME_STARTED = False


def session_path() -> Path:
    override = os.environ.get("WQM1_WIFI_SETUP_SESSION")
    return Path(override) if override else Path("/run/bluesignal") / SESSION_NAME


def session_holds_ap(now: float | None = None) -> bool:
    """True while a Cloud-opened BlueSignal Setup window is still in force.

    ``retry_saved_station`` must skip in this window: otherwise the 5-minute
    Wi-Fi retry timer would pull the unit back onto the old network before
    the installer could join ``BlueSignal Setup``.
    """
    row = read_session()
    if str(row.get("status") or "") != "open":
        return False
    deadline = row.get("deadline")
    if not isinstance(deadline, int | float):
        return False
    return (time.time() if now is None else now) < float(deadline)


def needs_begin() -> bool:
    """True when Cloud was (or will be) acked and BlueSignal Setup is not up."""
    return str(read_session().get("status") or "") in {"pending", "acked"}


def read_session() -> dict[str, Any]:
    try:
        raw = json.loads(session_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def request_wifi_setup() -> dict[str, Any]:
    """Record a pending session. Does not drop the current Wi-Fi link.

    A second command while the window is already open (or acked) must not
    rewrite the session to ``pending``: that would cancel the hold timer
    and, if the new result POST then failed, leave no watch running.
    """
    row = read_session()
    status = str(row.get("status") or "")
    # Keep an acked or still-open session, including one past its deadline:
    # rewriting that to pending would kill the restore watch.
    if status == "acked" or status == "open":
        return {
            "openSetup": True,
            "ssid": str(row.get("ssid") or ap_name()),
            "holdS": int(row.get("holdS") or WIFI_SETUP_HOLD_S),
            "already": True,
        }
    previous = [
        {"name": str(item.get("name") or ""), "ssid": str(item.get("ssid") or "")}
        for item in netctl.saved_wifi()
        if isinstance(item, dict)
    ]
    ssid = ap_name()
    _write_session(
        {
            "status": "pending",
            "ssid": ssid,
            "holdS": WIFI_SETUP_HOLD_S,
            "previous": previous,
            "requestedAt": time.time(),
        }
    )
    return {
        "openSetup": True,
        "ssid": ssid,
        "holdS": WIFI_SETUP_HOLD_S,
    }


def mark_acked() -> None:
    """Persist that Cloud has the result, before the radio drops."""
    row = read_session()
    if str(row.get("status") or "") == "pending":
        _write_session({**row, "status": "acked"})


def begin_wifi_setup(*, watch: bool = True, radio: bool = False) -> dict[str, Any]:
    """Scan, raise BlueSignal Setup, and start the hold timer.

    Call only after Cloud has the command result. ``start_ap`` takes a fresh
    scan before it disconnects the station, matching the boot-fallback path.

    ``radio=True`` runs hostapd in this process (the root join helper).
    The firmware process leaves it false and asks that helper over the
    socket, because ``bluesignal-wqm`` is the install user.
    """
    row = read_session()
    status = str(row.get("status") or "")
    if status == "open":
        if session_holds_ap():
            if watch:
                _ensure_watch()
            return {
                "ok": True,
                "already": True,
                "ssid": str(row.get("ssid") or ap_name()),
                "holdS": WIFI_SETUP_HOLD_S,
            }
        # Deadline passed. Do not raise Setup again over a restore in flight.
        ssid = str(row.get("ssid") or ap_name())
        logger.info("wifi_setup: hold elapsed; not raising %s again", ssid)
        return {
            "ok": True,
            "expired": True,
            "ssid": ssid,
            "holdS": WIFI_SETUP_HOLD_S,
        }
    mark_acked()
    if not radio and join_service._use_socket():
        opened = join_service.request_open_setup()
        if not opened.get("ok"):
            logger.error(
                "wifi_setup join helper could not raise %s: %s",
                ap_name(),
                opened.get("error") or opened,
            )
            if "ok" not in opened:
                return {"ok": False, "error": str(opened.get("error") or "unavailable")}
        return opened
    if not _BEGIN_LOCK.acquire(blocking=False):
        return {"ok": True, "busy": True, "ssid": ap_name(), "holdS": WIFI_SETUP_HOLD_S}
    try:
        return _begin_wifi_setup_radio(watch=watch)
    finally:
        _BEGIN_LOCK.release()


def restore_previous_wifi(
    sleep: Any = time.sleep,
    clock: Any = time.monotonic,
    *,
    radio: bool = False,
) -> dict[str, Any]:
    """Tear down BlueSignal Setup and reconnect to the saved site network."""
    if not radio and join_service._use_socket():
        restored = join_service.request_restore_wifi()
        if "ok" not in restored and "skipped" not in restored:
            return {"ok": False, "error": str(restored.get("error") or "unavailable")}
        return restored
    if join._lock_held():
        return {"skipped": "join in progress"}
    with netctl.wifi_radio_lock(blocking=False) as held:
        if not held:
            return {"skipped": "wlan0 in use"}
        return _restore_previous_wifi_locked(sleep, clock)


def resume_wifi_setup(*, radio: bool = False) -> dict[str, Any] | None:
    """Continue an acked or open window after a process restart.

    ``pending`` is left alone: Cloud has not got the result yet, so the
    firmware must not drop the station. ``acked`` means the POST landed;
    raise the hotspot. ``open`` restarts the hold watch, or restores the
    saved network if the deadline already passed.
    """
    row = read_session()
    status = str(row.get("status") or "")
    if status == "acked":
        return begin_wifi_setup(watch=True, radio=radio)
    if status == "open":
        if session_holds_ap():
            if radio or not join_service._use_socket():
                _ensure_watch()
            return {"ok": True, "resumed": True, "ssid": str(row.get("ssid") or ap_name())}
        return restore_previous_wifi(radio=radio)
    return None


def kick_resume_wifi_setup() -> None:
    """Resume an acked or expired window without blocking the caller.

    ``CommandWorker`` must not wait on hostapd or a saved-network join: those
    can run past the 60s liveness deadline and starve the supervisor
    watchdog. One background thread at a time. An ``open`` window that is
    still in force is left to the join-helper watch.
    """
    row = read_session()
    status = str(row.get("status") or "")
    if status == "acked" or (status == "open" and not session_holds_ap()):
        _ensure_resume_thread()


def _ensure_resume_thread() -> None:
    global _RESUME_STARTED
    with _RESUME_LOCK:
        if _RESUME_STARTED:
            return
        thread = threading.Thread(
            target=_resume_safe,
            name=RESUME_NAME,
            daemon=True,
        )
        thread.start()
        _RESUME_STARTED = True


def _resume_safe() -> None:
    global _RESUME_STARTED
    try:
        resume_wifi_setup()
    except Exception:  # noqa: BLE001 — a failed resume must not kill the process
        logger.exception("wifi_setup resume failed")
    finally:
        with _RESUME_LOCK:
            _RESUME_STARTED = False


def watch_wifi_setup(
    sleep: Any = time.sleep,
    clock: Any = time.time,
    poll_s: float = WATCH_POLL_S,
) -> str:
    """Hold BlueSignal Setup until a new join or the deadline. Returns the end status."""
    join_grace_until = 0.0
    while True:
        row = read_session()
        status = str(row.get("status") or "")
        if status in DONE_STATUSES:
            return status or "idle"
        if join._lock_held():
            join_grace_until = max(join_grace_until, time.time() + WATCH_JOIN_GRACE_S)
            sleep(poll_s)
            continue
        if netctl.station_connected() and not netctl.ap_active():
            _write_session({**row, "status": "joined"})
            return "joined"
        deadline = row.get("deadline")
        now = clock()
        if isinstance(deadline, int | float) and now >= float(deadline) and now >= join_grace_until:
            restored = restore_previous_wifi()
            if restored.get("skipped"):
                sleep(poll_s)
                continue
            return str(read_session().get("status") or "expired")
        sleep(poll_s)


def _begin_wifi_setup_radio(*, watch: bool) -> dict[str, Any]:
    row = read_session()
    previous = row.get("previous") if isinstance(row.get("previous"), list) else None
    if previous is None:
        previous = [
            {"name": str(item.get("name") or ""), "ssid": str(item.get("ssid") or "")}
            for item in netctl.saved_wifi()
            if isinstance(item, dict)
        ]
    ssid, passphrase = netctl.ap_credentials()
    started = netctl.start_ap(ssid, passphrase)
    if not started.get("ok"):
        logger.error("wifi_setup could not raise %s: %s", ssid, started.get("error"))
        restored = restore_previous_wifi(radio=True)
        if restored.get("skipped"):
            # Leave status acked so resume_wifi_setup retries.
            return started
        if str(read_session().get("status") or "") == "acked":
            _write_session(
                {
                    **row,
                    "status": "aborted",
                    "previous": previous,
                    "error": str(started.get("error") or "start_ap failed"),
                }
            )
        logger.warning(
            "wifi_setup: hotspot did not start; previous Wi-Fi %s",
            "restored" if restored.get("ok") else restored.get("skipped") or restored,
        )
        return started
    portal = ensure_portal_service()
    if not portal.get("ok"):
        logger.warning("Captive portal service: %s", portal.get("error"))
    joiner = join_service.ensure_join_service()
    if not joiner.get("ok"):
        logger.warning("Wi-Fi join service: %s", joiner.get("error"))
    _write_session(
        {
            "status": "open",
            "ssid": ssid,
            "holdS": WIFI_SETUP_HOLD_S,
            "previous": previous,
            "deadline": time.time() + WIFI_SETUP_HOLD_S,
        }
    )
    if watch:
        _ensure_watch()
    logger.info(
        "wifi_setup: %s is up for %ss; previous Wi-Fi kept",
        ssid,
        WIFI_SETUP_HOLD_S,
    )
    return {"ok": True, "ssid": ssid, "holdS": WIFI_SETUP_HOLD_S}


def _restore_previous_wifi_locked(sleep: Any, clock: Any) -> dict[str, Any]:
    if netctl.station_connected() and not netctl.ap_active():
        _write_session({**read_session(), "status": "joined"})
        return {"ok": True, "mode": "station", "already": True}
    row = read_session()
    previous = [p for p in (row.get("previous") or []) if isinstance(p, dict) and p.get("name")]
    if not previous:
        previous = netctl.saved_wifi()
    if netctl.ap_active():
        netctl.stop_ap()
    joined, last_error = netctl._retry_profiles(
        previous,
        netctl.DEFAULT_WIFI_IFACE,
        sleep,
        clock,
        netctl.RETRY_STATION_WAIT_S,
    )
    if joined is not None:
        _write_session({**row, "status": "joined", "previous": previous})
        return joined
    # Nothing saved answered. Put BlueSignal Setup back so the unit is not
    # dark: a Cloud-opened window that cannot restore still has a phone path.
    ssid, passphrase = netctl.ap_credentials()
    raised = netctl.start_ap(ssid, passphrase)
    _write_session({**row, "status": "expired", "previous": previous})
    logger.warning(
        "wifi_setup: previous Wi-Fi did not return (%s); %s %s",
        last_error or "no saved network",
        ssid,
        "is up" if raised.get("ok") else "did not come back",
    )
    return {
        "ok": bool(raised.get("ok")),
        "mode": "ap",
        "ap": bool(raised.get("ok")),
        "station_failure": last_error or "could not join",
    }


def _ensure_watch() -> None:
    global _WATCH_STARTED
    with _SESSION_LOCK:
        if _WATCH_STARTED:
            return
        thread = threading.Thread(
            target=_watch_safe,
            name=WATCH_NAME,
            daemon=True,
        )
        thread.start()
        _WATCH_STARTED = True


def _watch_safe() -> None:
    global _WATCH_STARTED
    try:
        watch_wifi_setup()
    except Exception:  # noqa: BLE001 — a failed watch must not kill the process
        logger.exception("wifi_setup watch failed")
    finally:
        with _SESSION_LOCK:
            _WATCH_STARTED = False


def _write_session(row: dict[str, Any]) -> None:
    path = session_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, json.dumps(row, separators=(",", ":")), mode=SESSION_MODE)
    except OSError as exc:
        logger.warning("wifi_setup session not written: %s", exc)
