#!/usr/bin/env python3
"""
Boot-time AP fallback (commissioning plan, PR 4).

Run once by ``bluesignal-ap-fallback.service`` after NetworkManager is up.
The service does not wait for ``bluesignal-wqm`` and does not wait for
``network-online.target``: a failed sensor must not stop setup, and an
unconfigured unit has no network for that target to announce. This script
unblocks the radio, brings ``wlan0`` up, waits out the station grace period
only when a Wi-Fi profile is actually saved, and retries the hotspot if the
interface is still down. The hotspot is hostapd (plain WPA-PSK), with
dnsmasq on 192.168.4.1, not a NetworkManager shared connection. An
installer with a phone then gets the captive
sheet at http://192.168.4.1/setup/ (port 80). The Service Window on 8080
stays up for a unit already on the site LAN. At a well head with no Wi-Fi,
or with a card flashed for a network that does not exist here, the hotspot
is how the phone reaches the unit.

The setup network is ``BlueSignal Setup XXXX`` (last 4 hex of the derived
Unit ID / Pi serial), and it is open (``utils.netctl.ap_credentials``).
The page on it sets only the unit's Wi-Fi; nothing else on the unit answers
there.
"""

from __future__ import annotations

import logging
import signal
import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(_SRC))

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s [ap-fallback] %(message)s"
)
logger = logging.getLogger("wqm1.ap_fallback")


def resolve_credentials() -> tuple[str, str | None]:
    from utils.netctl import ap_credentials

    return ap_credentials()


def service_window_port(config_path: str = "/etc/bluesignal/config.yaml") -> int:
    """The Service Window's port from the firmware config (default 8080)."""
    try:
        import yaml

        with open(config_path) as f:
            raw = yaml.safe_load(f) or {}
        return int((raw.get("service_window") or {}).get("port") or 8080)
    except (OSError, ValueError, TypeError, ImportError):
        return 8080


def hotspot_failure_status(detail: object, passphrase: str | None) -> str:
    """``failed: <reason>`` for wqm1-status.txt.

    The reason is the line hostapd or dnsmasq returned when the AP did not
    come up. The passphrase is removed so a secret echoed in that line
    cannot land on the boot partition. The word "passphrase" is not used
    in this line: the publisher refuses a file that contains it.
    """
    error = ""
    if isinstance(detail, dict):
        error = str(detail.get("error") or "")
    elif detail:
        error = str(detail)
    error = " ".join(error.split())
    if passphrase:
        error = error.replace(passphrase, "[redacted]")
    return f"failed: {error or 'unknown'}"


def _write_status(
    *,
    hotspot: str,
    portal: str,
    ssid: str | None = None,
    station: str | None = None,
) -> None:
    """Best-effort. A status-file failure must not decide whether the AP
    stays up — the file is how a pulled card is read, not the hotspot."""
    try:
        from diagnostics.boot_status import write_boot_status

        if ssid is None:
            write_boot_status(hotspot=hotspot, portal=portal, station=station)
        else:
            write_boot_status(hotspot=hotspot, ssid=ssid, portal=portal, station=station)
    except Exception as e:  # noqa: BLE001 — never fail the AP over the status file
        logger.error("Could not write boot status: %s", e)


def retry() -> int:
    """bluesignal-wifi-retry.timer: try the saved site network again while the
    hotspot is up and nobody is on it. Always exits 0 — a timer that fails
    stops being scheduled."""
    from utils.netctl import retry_saved_station

    def _stop(_signum: int, _frame: object) -> None:
        # systemd's SIGTERM at TimeoutStartSec would otherwise end the
        # process mid-retry with the hotspot down. SystemExit runs the
        # retry's own restore on the way out.
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _stop)
    ssid, passphrase = resolve_credentials()
    try:
        result = retry_saved_station(ssid, passphrase)
    except Exception as e:  # noqa: BLE001 — never leave the timer failed
        logger.error("Saved-network retry failed: %s", e)
        return 0
    logger.info("Saved-network retry: %s", result)
    return 0


def guard() -> int:
    """bluesignal-hotspot-guard.timer, about once a minute: a unit on neither
    its site Wi-Fi nor its own hotspot gets the hotspot back. Always exits 0
    — a timer that fails stops being scheduled."""
    from utils.netctl import guard_hotspot

    def _stop(_signum: int, _frame: object) -> None:
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _stop)
    ssid, passphrase = resolve_credentials()
    try:
        result = guard_hotspot(ssid, passphrase)
    except Exception as e:  # noqa: BLE001 — never leave the timer failed
        logger.error("Hotspot guard failed: %s", e)
        return 0
    if result.get("skipped"):
        logger.debug("Hotspot guard: %s", result["skipped"])
        return 0
    logger.warning("Hotspot guard: %s", result)
    if result.get("raised"):
        from utils.captive_portal import ensure_portal_service, wait_until_reachable
        from utils.join_service import ensure_join_service

        for name, ensure in (
            ("captive portal", ensure_portal_service),
            ("join", ensure_join_service),
        ):
            started = ensure()
            if not started.get("ok"):
                logger.warning("%s service: %s", name, started.get("error"))
        _write_status(hotspot="up", ssid=ssid, portal=wait_until_reachable())
    return 0


def main() -> int:
    if "--retry" in sys.argv[1:]:
        return retry()
    if "--guard" in sys.argv[1:]:
        return guard()
    # Before the radio wait. A card pulled while hostapd is still coming
    # up would otherwise show a stale hotspot line, or none.
    _write_status(hotspot="starting", portal="down: starting")
    from utils.captive_portal import (
        ensure_dnsmasq_conf,
        ensure_portal_service,
        wait_until_reachable,
    )
    from utils.join_service import ensure_join_service
    from utils.netctl import ensure_reachable, remove_legacy_captive_nat

    # Captive DNS (wildcard + DHCP option 114) before the AP comes up, so
    # the first lease the phone gets already names the portal. start_ap
    # writes the same file again and starts the dedicated dnsmasq. The
    # legacy NAT rule is removed first: it would steal port 80 from the
    # listener and send the phone to :8080. A station link does not get
    # either one.
    ensure_dnsmasq_conf()
    remove_legacy_captive_nat(service_window_port())
    ssid, passphrase = resolve_credentials()
    result = ensure_reachable(ssid, passphrase)
    if result.get("mode") == "station":
        ip = str(result.get("ip") or "").strip()
        logger.info("Station link present%s — AP not needed", f" at {ip}" if ip else "")
        _write_status(
            hotspot="station",
            ssid=ssid,
            portal="down: station",
            station=f"ok {ip}".strip(),
        )
        return 0
    if result.get("ap"):
        # ensure_reachable already armed the listener. Start the unit (root
        # copies it on an image that has not re-run setup.sh) and then probe
        # port 80. A portal that does not answer is a commissioning failure
        # in the status file; it is not a reason to tear the AP down and
        # blink the SSID.
        logger.warning("No station link — setup AP %s is up at 192.168.4.1", ssid)
        started = ensure_portal_service()
        if not started.get("ok"):
            logger.warning("Captive portal service: %s", started.get("error"))
        # The page's joins run here as root (install plan §4).
        joiner = ensure_join_service()
        if not joiner.get("ok"):
            logger.warning("Wi-Fi join service: %s", joiner.get("error"))
        portal = wait_until_reachable()
        logger.info("Captive portal: %s", portal)
        station_failure = result.get("station_failure")
        _write_status(
            hotspot="up",
            ssid=ssid,
            portal=portal,
            station=f"fail: {station_failure}" if station_failure else None,
        )
        return 0
    failure = hotspot_failure_status(result.get("detail"), passphrase)
    logger.error("No station link and the AP could not be raised: %s", failure)
    _write_status(hotspot=failure, ssid=ssid, portal="down: hotspot down")
    return 1


if __name__ == "__main__":
    sys.exit(main())
