"""Post-commissioning Change Wi-Fi: open BlueSignal Setup from Cloud.

A ``wifi_setup`` command never carries an SSID or a password. The unit
acks Cloud while it is still on the site network, then raises the same
open ``BlueSignal Setup`` page used at first boot. Ownership, keys, site
config, calibration and stored readings are not touched. The previous
Wi-Fi profile stays saved. If nobody joins a new network within
``WIFI_SETUP_HOLD_S``, the hotspot comes down and the unit reconnects to
that saved network.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

from utils import join, netctl
from utils.atomic import atomic_write_text
from utils.captive_portal import ensure_portal_service
from utils.identity import SETUP_SSID
from utils.join_service import ensure_join_service

logger = logging.getLogger("wqm1.wifi_change")

WIFI_SETUP_HOLD_S = 600
SESSION_NAME = "wifi-setup-session.json"
SESSION_MODE = 0o644
WATCH_NAME = "wqm1-wifi-setup-watch"
WATCH_POLL_S = 1.0
# A Connect tap at the deadline still gets the join budget.
WATCH_JOIN_GRACE_S = netctl.JOIN_BUDGET_S

_SESSION_LOCK = threading.Lock()
_WATCH_STARTED = False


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
    if row.get("status") != "open":
        return False
    deadline = row.get("deadline")
    if not isinstance(deadline, int | float):
        return False
    return (time.time() if now is None else now) < float(deadline)


def read_session() -> dict[str, Any]:
    try:
        raw = json.loads(session_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def request_wifi_setup() -> dict[str, Any]:
    """Record a pending session. Does not drop the current Wi-Fi link."""
    previous = [
        {"name": str(row.get("name") or ""), "ssid": str(row.get("ssid") or "")}
        for row in netctl.saved_wifi()
        if isinstance(row, dict)
    ]
    _write_session(
        {
            "status": "pending",
            "ssid": SETUP_SSID,
            "holdS": WIFI_SETUP_HOLD_S,
            "previous": previous,
            "requestedAt": time.time(),
        }
    )
    return {
        "openSetup": True,
        "ssid": SETUP_SSID,
        "holdS": WIFI_SETUP_HOLD_S,
    }


def begin_wifi_setup(*, watch: bool = True) -> dict[str, Any]:
    """Scan, raise BlueSignal Setup, and start the hold timer.

    Call only after Cloud has the command result. ``start_ap`` takes a fresh
    scan before it disconnects the station, matching the boot-fallback path.
    """
    row = read_session()
    previous = row.get("previous") if isinstance(row.get("previous"), list) else None
    if previous is None:
        previous = [
            {"name": str(p.get("name") or ""), "ssid": str(p.get("ssid") or "")}
            for p in netctl.saved_wifi()
            if isinstance(p, dict)
        ]
    ssid, passphrase = netctl.ap_credentials()
    started = netctl.start_ap(ssid, passphrase)
    if not started.get("ok"):
        logger.error("wifi_setup could not raise %s: %s", ssid, started.get("error"))
        return started
    portal = ensure_portal_service()
    if not portal.get("ok"):
        logger.warning("Captive portal service: %s", portal.get("error"))
    joiner = ensure_join_service()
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


def restore_previous_wifi(
    sleep: Any = time.sleep,
    clock: Any = time.monotonic,
) -> dict[str, Any]:
    """Tear down BlueSignal Setup and reconnect to the saved site network."""
    if join._lock_held():
        return {"skipped": "join in progress"}
    with netctl.wifi_radio_lock(blocking=False) as held:
        if not held:
            return {"skipped": "wlan0 in use"}
        return _restore_previous_wifi_locked(sleep, clock)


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
        if status in {"", "joined", "expired", "pending"}:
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
            restore_previous_wifi()
            return str(read_session().get("status") or "expired")
        sleep(poll_s)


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
