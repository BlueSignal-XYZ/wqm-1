"""
Network MUTATION for commissioning — the access point and the Wi-Fi join.

``utils.netinfo`` reports and must never reconfigure the link it is served
over (``tests/test_netinfo.py::TestReadOnlyBoundary``). That intent is right:
a page that reconfigures the network it is being read over can strand the
installer on a dead tab. This module is the deliberate sibling that DOES
mutate, with its own boundary: nothing here is called from a request handler
without the page first saying what is about to happen to the connection.

Two jobs (commissioning plan, PR 4):

* **The access point.** At boot, if no known Wi-Fi network associates within
  ``AP_GRACE_S``, raise the open setup network ``BlueSignal Setup XXXX``
  (last 4 hex of the derived Unit ID / Pi serial; ``BlueSignal Setup`` only
  when no serial is available). It is a FALLBACK,
  never concurrent with a station link — AP+STA on ``brcmfmac`` is fragile, so
  the rule avoids the question. Zero W, Zero 2 W, Pi 3 and Pi 4 all expose
  the onboard radio as ``wlan0`` under that driver (the chip differs; this
  call does not). The AP stays up while the unit is
  unassociated, which is also how a permanently-offline well head is reached
  next year.
* **The Wi-Fi join.** From the Service Window's network step: list networks,
  join one. Success is association to that SSID, a usable IPv4 address
  (not link-local), and a gateway or DNS that answers, within about a
  minute. Joining tears the AP down, so ``join_network`` brings the AP and
  the port-80 portal straight back on failure — an installer locked out by
  a typo, a missing DHCP lease, or a router that does not answer is worse
  than no feature.

Two more since site flow v2 (2026-10-03):

* **Forget the bench network.** ``forget_saved_wifi(keep=…)`` deletes every
  saved Wi-Fi profile except the one the unit is now using (and the AP's own
  profile). The golden image remembers the shop network; a unit in the field
  must not, both because every card would otherwise carry the shop password
  and because a unit near the shop would prefer it to the customer's.
* **The captive portal.** While the AP is up, ``utils.captive_portal`` listens
  on 192.168.4.1:80 (not as root) and answers captive probes with a redirect
  to ``http://192.168.4.1/setup/``. ``start_ap`` arms that listener;
  ``join_network`` disarms it the moment a station joins, so port 80 is not
  left open on the site LAN. DNS and DHCP for that subnet are a dedicated
  dnsmasq bound to ``wlan0`` (wildcard to 192.168.4.1, DHCP option 114).
  It is stopped before the join, so it does not answer on the site LAN.
  ``remove_legacy_captive_nat`` deletes the old port-80 NAT redirect: that
  rule stole the packets from the listener and sent phones to ``:8080``.
  Root only, from the boot-time AP fallback.

The setup AP is hostapd, not NetworkManager shared mode. NetworkManager
1.52.1 always adds ``WPA-PSK-SHA256`` when ``key-mgmt`` is ``wpa-psk`` and
the supplicant supports PMF; ``pmf=disable`` only drops SAE in AP mode.
``brcmfmac`` treats that SHA256 AKM as the MFP suite, and BCM43430/1
firmware 7.45.98 does not complete the handshake when a phone selects it
with management-frame protection off. hostapd is told ``wpa_key_mgmt=WPA-PSK``
and ``ieee80211w=0``. While the AP is up, ``wlan0`` is unmanaged in
NetworkManager. The join still uses ``nmcli`` after the interface is handed
back. Every call returns a result dict and never raises.

**Simulated units never reach this code's subprocesses.** When
``WQM1_VIRTUAL_NET`` is set, every function delegates to ``utils.netsim`` — a
virtual radio — so a simulator running the real Service Window on a laptop
cannot scan or reconnect that laptop's own Wi-Fi.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import signal
import socket
import ssl
import subprocess  # nosec B404 - fixed argv, no shell, resolved binaries only
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from utils import netsim
from utils.atomic import atomic_write_text
from utils.captive_portal import (
    arm_portal,
    disarm_portal,
    ensure_dnsmasq_conf,
    wait_until_reachable,
)
from utils.captive_portal import read_mode as read_portal_mode
from utils.cardmove import confirm_binding, wifi_reconfirm_required
from utils.identity import ap_name
from utils.wifi_setup import (
    CAPTIVE_JOIN_MESSAGE,
    annotate_network,
    format_station_rssi,
    parse_iw_link,
    parse_nmcli_wifi,
    probe_sign_in_page,
)
from utils.wifi_setup import parse_iw_scan as _parse_iw_scan

logger = logging.getLogger("wqm1.netctl")

AP_CONNECTION_NAME = "wqm1-setup-ap"
# How long boot keeps actively trying a SAVED network before it raises the
# setup hotspot. 45 s of passive waiting was not enough on a Pi Zero W
# (WQM-10001, 2026-10-21); the grace now rescans and brings the profile up
# itself, and it is long enough for two full attempts.
AP_GRACE_S = 90
# A saved-profile listing that FAILS (NetworkManager not answering yet at
# boot) is retried this many times before it is read as "nothing saved".
SAVED_LIST_RETRIES = 6
SAVED_LIST_RETRY_S = 3.0
# The setup AP is hostapd on wlan0, not an NM shared connection. NM 1.52.1
# cannot be told to offer WPA-PSK without WPA-PSK-SHA256, and that AKM
# fails the 4-way handshake on BCM43430/1 firmware 7.45.98 when PMF is off.
HOSTAPD_UNIT = "wqm1-setup-hostapd.service"
DNSMASQ_UNIT = "wqm1-setup-dnsmasq.service"
# Where setup.sh installs units. Patchable so a test can point at a tmp dir.
# An image that has the units here and not under the release tree must still
# be able to start hostapd.
SYSTEMD_DIR = Path("/etc/systemd/system")
HOSTAPD_CTRL = "/run/wqm1/hostapd"
# Channel 6. 11 is the other non-overlapping 2.4 GHz channel; one is pinned
# so the beacon does not move between boots.
AP_CHANNEL = 6
AP_CHANNELS = (6, 11)
# How long to wait for wlan0 to leave "unavailable" (rfkill, firmware still
# loading, interface not created yet) before the hotspot attempt. The Pi
# Zero W's SDIO radio is often still down well after NetworkManager has
# finished starting; one shot against that interface never comes up.
RADIO_WAIT_S = 20.0
AP_ATTEMPTS = 3
# Bringing the hotspot back after a failed join (Jacques, 2026-11-17, Pi 4 on
# 50c7151: "the device forgets its own hotspot"). Three tries two seconds
# apart gave a radio that had just been a station six seconds to let go, and
# every hostapd that died on a busy radio was restarted by systemd and counted
# against the unit's start limit (8 in 10 minutes), after which no start was
# allowed for ten minutes. The restore now keeps trying for AP_RESTORE_S,
# clears systemd's count before every start, and cycles the link between
# tries. AP_RESTORE_MAX_TRIES bounds it whatever the clock does.
AP_RESTORE_S = 45.0
AP_RESTORE_PAUSE_S = 3.0
AP_RESTORE_MAX_TRIES = 12
# After ``_restore_ap`` gives up, keep trying so a failed join cannot leave
# BlueSignal Setup down until a power cycle (bench Pi 4, firmware 2.4.0:
# hotspot: down for 13.5 h). Sleeps happen without the radio lock. Each try
# takes the lock or skips if a join already holds it.
HOTSPOT_RECOVERY_BACKOFF_S = (5.0, 10.0, 20.0, 40.0)
# After hostapd lets go, NetworkManager can still report wlan0 unmanaged for
# a few seconds. Activating a ``bs-try-`` profile in that window is the
# bench ``not available on device`` failure.
DEVICE_SETTLE_S = 8.0
DEVICE_SETTLE_POLL_S = 0.25
# hostapd on brcmfmac can take several seconds to reach ENABLED on a radio
# that was a station a moment ago.
HOSTAPD_WAIT_S = 10.0
HOSTAPD_POLL_S = 0.25
AP_SUBNET = "192.168.4.1/24"
AP_ADDRESS = "192.168.4.1"
AP_NETWORK = "192.168.4.0/24"
DEFAULT_WIFI_IFACE = "wlan0"
# Issue #163: join_network and retry_saved_station both drive wlan0.
# Exclusive flock; join waits, retry skips. Created by setup.sh tmpfiles.
WIFI_LOCK_PATH = Path("/run/wqm1/wifi.lock")
WIFI_LOCK_MODE = 0o644
JOIN_TIMEOUT_S = 40
# Getting onto the router — scan, association and an address — has ONE
# budget (Jacques, 2026-11-15: "either connected or the hotspot returns
# within ~60 s with the plain-language reason"). Before this, the three
# connect attempts, the scan waits and the address wait could add up to about
# four minutes with the hotspot down, which read on the phone as "it never
# came back". The BlueSignal proof after the unit is on the router keeps its
# own hold (BLUESIGNAL_HOLD_S, spec D5).
JOIN_BUDGET_S = 55.0
# How long a skip waits before checking the lock again. Shorter than the
# later backoff steps so a join that finishes is noticed without spending a
# restore slot.
HOTSPOT_RECOVERY_SKIP_S = 5.0
# How long recovery will wait for the radio lock before giving up. Restore
# time is not counted: a slow ``_restore_ap`` must not drop later backoff
# tries. Long enough for one join plus a guard restore that holds wlan0.
HOTSPOT_RECOVERY_SKIP_BUDGET_S = JOIN_BUDGET_S + AP_RESTORE_S
# Join passwords remembered for ``wqm1-apfail.txt``. Recovery can outlive a
# later join, so a frozen ``secrets_to_hide`` on the recovery thread is not
# enough: NetworkManager journal lines like ``tried psk <password>`` are not
# matched by ``psk=`` / ``psk:`` stripping.
_JOIN_SECRETS_LOCK = threading.Lock()
_JOIN_SECRETS: list[str] = []
_JOIN_SECRETS_MAX = 16
# Whether the running join took BlueSignal Setup down after it held the
# radio lock. The worker snapshots ``ap_active`` before ``join_network``
# waits; a recovery can raise the hotspot during that wait.
_JOIN_HAD_AP = threading.local()
# A connect that NetworkManager reported as done late in the budget still gets
# this long to show its address.
ADDRESS_GRACE_S = 10.0
# Not worth starting another connect attempt with less than this left.
MIN_ATTEMPT_S = 8.0
# A radio that can join 5 GHz (Pi 3B+, 4, 5) lets wpa_supplicant pick either
# side of a dual-band name. When that first try cannot get on, the same name
# is tried once more locked to 2.4 GHz (Jacques, 2026-11-17: a Pi 4 on a
# Spectrum router never associated). The first try is capped so the second
# fits inside JOIN_BUDGET_S.
FIRST_BAND_ATTEMPT_S = 25.0
# The 2.4 GHz retry runs on these failures. A network that is not in the scan
# at all has its own path (rescan, then a hidden probe); a profile NetworkManager
# refused is the answer.
_BAND_RETRY_KINDS = frozenset({None, "wrong_password"})
# The stage `_connect` reports when NetworkManager would not create the join
# profile. Nothing was brought up, so the join fails at once.
PROFILE_REFUSED = "profile"
# Whole join, including association, DHCP, and a gateway or DNS probe.
# nmcli's own activation timeout is JOIN_TIMEOUT_S and sits inside this budget.
ADDRESS_WAIT_S = 55.0
# A join is tried under a temporary profile name. Only a join that reached
# BlueSignal renames it to the SSID; a failure deletes only the temporary
# profile, so a wrong password re-typed for a proven network keeps it (I3).
TRY_PROFILE_PREFIX = "bs-try-"
# An older profile for the same SSID, renamed aside until the new one is in place.
OLD_PROFILE_PREFIX = "bs-old-"
# Success means BlueSignal answered over HTTPS through this network. A router
# that asks the owner to approve new devices (Eero, Firewalla) is approved in
# this window without anyone redoing the join (spec D5). One minute, not
# three: the hotspot is down for all of it (Jacques, 2026-11-23: "Shorten
# it"). A slower approval fails as no_bluesignal, whose page sentence says to
# approve the unit in the router app and tap Connect again.
BLUESIGNAL_HOLD_S = 60.0
BLUESIGNAL_POLL_S = 10.0
HTTPS_TIMEOUT_S = 8.0
# The HTTP Date header is unauthenticated. It may move a stuck clock forward
# by at most this many calendar years, inclusive; never backwards (spec D6).
CLOCK_STEP_MAX_YEARS = 2
ADDRESS_POLL_S = 2.0
# After the setup AP lets go of wlan0, NetworkManager's scan list is EMPTY:
# it could not scan while hostapd held the radio. `nmcli device wifi connect`
# against an empty list answers "No network with SSID ... found" at once, so
# a join that did not wait for a scan failed every time (field, 2026-10-21:
# WQM-10001 could not join a router in the same room). The join rescans and
# waits up to SCAN_WAIT_S for the SSID before connecting.
SCAN_WAIT_S = 20.0
SCAN_POLL_S = 2.0
PROBE_TIMEOUT_S = 0.8
_SSID_RE = re.compile(r"^[^\x00-\x1f]{1,32}$")
_INET_RE = re.compile(r"\binet\s+(\d+\.\d+\.\d+\.\d+)")
_GW_RE = re.compile(r"^default\s+via\s+(\d+\.\d+\.\d+\.\d+)", re.MULTILINE)

# Short tails for ``wqm1-status.txt`` (``station: fail: <this>``). The setup
# page uses the longer sentences in ``_JOIN_MESSAGES``.
_STATION_FAIL = {
    "wrong_password": "wrong password",  # nosec B105 — failure word, not a secret
    "not_found": "network not found",
    "no_dhcp": "no address",
    "no_internet": "no internet",
    "no_association": "could not join",
    "device_unavailable": "radio not ready",
    "invalid_ssid": "invalid network name",
    "captive_sign_in": "sign-in page",
    "no_bluesignal": "no BlueSignal",
}
_JOIN_MESSAGES = {
    "wrong_password": (
        "The password was not accepted (wrong password). "  # nosec B105 — failure sentence, not a secret
        "Check it with the owner and try again."
    ),
    "not_found": ("That network was not found. Move the unit closer to the router and scan again."),
    "no_dhcp": (
        "The unit joined the Wi-Fi but did not get an address from the router (no DHCP). "
        "Check that the router is handing out addresses, then try again."
    ),
    "no_dhcp_link_local": (
        "The unit joined the Wi-Fi but only has a link-local address (169.254.x), "
        "not one from the router. Check that the router is handing out addresses, "
        "then try again."
    ),
    "no_internet": (
        "The unit has an address but cannot reach the router or DNS (no internet). "
        "Check the router's connection, then try again."
    ),
    "captive_sign_in": CAPTIVE_JOIN_MESSAGE,
    "no_association": (
        "The unit could not connect to that network. Move it closer to the router and try again."
    ),
    "device_unavailable": (
        "The unit's radio was not ready to join that network. Try again in a moment."
    ),
    "internal_error": "The unit hit an internal error while joining. Try again.",
    "invalid_ssid": "That network name cannot be used. Pick one from the list.",
    "no_bluesignal": (
        "The unit is on the Wi-Fi but could not reach BlueSignal. If the router asks "
        "you to approve new devices, approve this one, then try again."
    ),
}


def valid_ssid(ssid: str) -> bool:
    """1–32 characters with no control character: what nmcli is given."""
    return bool(_SSID_RE.match(ssid or ""))


def _run(argv: list[str], timeout: float = 15.0) -> tuple[int, str, str]:
    """Run a fixed argv with no shell. Returns (rc, stdout, stderr); a
    missing binary is rc 127."""
    exe = shutil.which(argv[0])
    if not exe:
        return 127, "", f"{argv[0]} not found"
    try:
        out = subprocess.run(  # nosec B603 - resolved path, fixed argv, shell=False
            [exe, *argv[1:]],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        # str() of the exception carries the whole argv, which for
        # `nmcli connection add` holds the password. The first three words
        # say what timed out.
        return 124, "", f"{' '.join(argv[:3])} timed out after {timeout:.0f} s"
    except (OSError, subprocess.SubprocessError) as e:
        return 1, "", str(e)
    return out.returncode, out.stdout.strip(), out.stderr.strip()


def _nmcli(*args: str, timeout: float = 15.0) -> tuple[int, str, str]:
    return _run(["nmcli", *args], timeout=timeout)


def ap_credentials() -> tuple[str, str | None]:
    """(SSID, passphrase) for the setup network: ``(ap_name(), None)``.

    The SSID is ``BlueSignal Setup XXXX`` from the last 4 hex of the derived
    Unit ID / Pi serial, or ``BlueSignal Setup`` when no serial is available.
    The network is open. The page on it sets only the unit's Wi-Fi (spec
    decision 1) and the Service Window is closed to it (§3, §4), so a
    passphrase protected nothing a phone could reach there. An
    ``ap_passphrase`` a bench card still carries is ignored.
    """
    return ap_name(), None


def _regdom(text: str) -> str:
    """Country code from ``iw reg get``, or "" when it did not say."""
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("country "):
            token = line.split()[1] if len(line.split()) > 1 else ""
            return token.split(":", 1)[0]
    return ""


def prepare_wifi_radio(iface: str = DEFAULT_WIFI_IFACE) -> None:
    """Make the onboard radio usable for a hotspot.

    Raspberry Pi OS leaves the radio soft-blocked until a regulatory domain
    is set, and ``brcmfmac`` keeps ``wlan0`` down (IFF_UP clear — cloud-init
    reports ``Up=False``) while the domain is world/unset (``00``). The
    golden image's first-boot script does this too, but that script is not
    installed by ``setup.sh`` and it is not ordered before
    ``network-online.target``, so the access-point path has to do it itself.
    Every call is best-effort and idempotent. Never raises.
    """
    if netsim.is_virtual():
        return
    _run(["rfkill", "unblock", "wifi"])
    _run(["rfkill", "unblock", "wlan"])
    rc, out, _ = _run(["iw", "reg", "get"])
    # Only fill in an unset domain. Do not overwrite a country an installer
    # already chose. US matches the golden image's kernel command line.
    if rc != 0 or _regdom(out) in ("", "00", "UNSET"):
        _run(["iw", "reg", "set", "US"])
    _nmcli("radio", "wifi", "on")
    _run(["ip", "link", "set", iface, "up"])
    # The brcmfmac probe enables power save before any connection profile
    # exists. start_ap turns it off again once hostapd is beaconing.
    _run(["iw", "dev", iface, "set", "power_save", "off"])
    _nmcli("device", "set", iface, "managed", "yes")
    from utils.wifi_radio import detect_station_bands

    detect_station_bands(run=_run)


_USABLE_STATES = frozenset(
    {
        "connected",
        "disconnected",
        "connecting",
        "deactivating",
        "disconnecting",
        # The setup AP takes wlan0 away from NetworkManager. unmanaged is
        # that state, not a radio that has failed to appear.
        "unmanaged",
    }
)


def iface_state(iface: str = DEFAULT_WIFI_IFACE) -> str | None:
    """NetworkManager's state for ``iface``, or None if it is not listed."""
    if netsim.is_virtual():
        return "disconnected"
    rc, out, _ = _nmcli("-t", "-f", "DEVICE,STATE", "device", "status")
    if rc != 0:
        return None
    for line in out.splitlines():
        parts = line.split(":")
        if len(parts) >= 2 and parts[0] == iface:
            return parts[1] or None
    return None


def iface_usable(iface: str = DEFAULT_WIFI_IFACE) -> bool:
    """True when ``iface`` can host the setup AP or a station join.

    ``unavailable`` is rfkill or firmware that has not come up.
    ``unmanaged`` means NetworkManager is not configuring it, which is
    what AP mode asks for. A missing interface is not usable.
    """
    return iface_state(iface) in _USABLE_STATES


def station_connected(iface: str = DEFAULT_WIFI_IFACE) -> bool:
    """True when the Wi-Fi interface has an active NetworkManager connection
    that is NOT our own access point."""
    if netsim.is_virtual():
        return netsim.station_connected()
    rc, out, _ = _nmcli("-t", "-f", "DEVICE,STATE,CONNECTION", "device", "status")
    if rc != 0:
        return False
    for line in out.splitlines():
        parts = line.split(":")
        if len(parts) >= 3 and parts[0] == iface:
            return parts[1] == "connected" and parts[2] != AP_CONNECTION_NAME
    return False


def hostapd_conf_path() -> Path:
    override = os.environ.get("WQM1_HOSTAPD_CONF")
    if override:
        return Path(override)
    return Path("/run/wqm1/hostapd.conf")


def wifi_country() -> str:
    """Regulatory domain hostapd should advertise.

    The same rule as ``prepare_wifi_radio``: a country ``iw reg get``
    already reports is kept, and an unset domain is US.
    """
    if netsim.is_virtual():
        return "US"
    rc, out, _ = _run(["iw", "reg", "get"])
    code = _regdom(out) if rc == 0 else ""
    if len(code) == 2 and code.isalpha():
        return code.upper()
    return "US"


def hostapd_config(
    ssid: str,
    passphrase: str | None = None,
    iface: str = DEFAULT_WIFI_IFACE,
    country: str = "US",
    channel: int = AP_CHANNEL,
) -> str:
    """hostapd configuration for the setup AP.

    With no passphrase the network is open: no ``wpa``, ``wpa_key_mgmt``,
    ``wpa_passphrase`` or ``rsn_pairwise`` line (install plan §5). With one,
    ``wpa_key_mgmt`` is ``WPA-PSK`` and nothing else (no SHA256 AKM, no SAE)
    with ``rsn_pairwise=CCMP``. ``ieee80211w=0`` either way. The country code
    is the one ``prepare_wifi_radio`` leaves set.
    """
    code = (country or "").strip().upper()
    if len(code) != 2 or not code.isalpha():
        code = "US"
    use_channel = channel if channel in AP_CHANNELS else AP_CHANNEL
    lines = [
        f"interface={iface}",
        "driver=nl80211",
        f"ssid={ssid}",
        "hw_mode=g",
        f"channel={use_channel}",
        f"country_code={code}",
        "ieee80211d=1",
        "auth_algs=1",
    ]
    if passphrase:
        lines += [
            "wpa=2",
            "wpa_key_mgmt=WPA-PSK",
            f"wpa_passphrase={passphrase}",
            "rsn_pairwise=CCMP",
        ]
    lines += [
        "ieee80211w=0",
        f"ctrl_interface={HOSTAPD_CTRL}",
        "ctrl_interface_group=0",
    ]
    return "\n".join(lines) + "\n"


def hostapd_state() -> str | None:
    """hostapd control-interface state, or None when it cannot be asked.

    ``ENABLED`` means the AP is beaconing. ``""`` means hostapd_cli ran and
    the AP is not up. None means the binary is missing or the socket
    refused this user, which a status file must not record as "down".
    """
    if netsim.is_virtual():
        return "ENABLED" if netsim.ap_active() else ""
    rc, out, err = _run(["hostapd_cli", "-p", HOSTAPD_CTRL, "status"], timeout=5)
    if rc == 127:
        return None
    blob = "\n".join(part for part in (out, err) if part)
    if "permission denied" in blob.lower():
        return None
    for line in blob.splitlines():
        if line.startswith("state="):
            return line.split("=", 1)[1].strip()
    return ""


def ap_active(iface: str = DEFAULT_WIFI_IFACE) -> bool:
    """True when hostapd reports ``state=ENABLED`` on ``iface``.

    The interface argument is kept for callers that used to ask
    NetworkManager. The control socket is the one ``hostapd_config`` sets.
    """
    del iface
    if netsim.is_virtual():
        return netsim.ap_active()
    return hostapd_state() == "ENABLED"


def _nm_error(rc: int, out: str, err: str) -> str:
    """One line, stderr first. nmcli puts ``Error: ...`` on stderr."""
    parts: list[str] = []
    for chunk in (err, out):
        text = " ".join((chunk or "").split())
        if text and text not in parts:
            parts.append(text)
    return " | ".join(parts) if parts else f"nmcli rc {rc}"


def _write_private(path: Path, text: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, mode)
    tmp.replace(path)


def _systemctl(*args: str, timeout: float = 30.0) -> tuple[int, str, str]:
    return _run(["systemctl", *args], timeout=timeout)


def _set_managed(iface: str, managed: bool) -> tuple[int, str, str]:
    return _nmcli("device", "set", iface, "managed", "yes" if managed else "no")


def _packaged_unit(name: str) -> Path | None:
    packaged = Path(__file__).resolve().parents[2] / "systemd" / name
    if packaged.is_file():
        return packaged
    installed = Path("/opt/bluesignal/current/systemd") / name
    if installed.is_file():
        return installed
    return None


def ensure_ap_units() -> dict[str, Any]:
    """Install the hostapd and dnsmasq units if this process is root.

    ``setup.sh`` copies them into the release tree and into
    ``SYSTEMD_DIR``. An image that has not re-run setup still needs them
    the first time the AP is raised. A unit already installed under
    ``SYSTEMD_DIR`` is enough when the release tree has no ``systemd/``
    directory — that is the bench image that reported the unit missing
    and never started hostapd. They are not enabled: nothing starts
    them at boot except ``start_ap``.
    """
    try:
        root = os.geteuid() == 0
    except AttributeError:
        root = False
    if not root:
        return {"ok": True, "skipped": "not root"}
    changed = False
    for name in (HOSTAPD_UNIT, DNSMASQ_UNIT):
        src = _packaged_unit(name)
        dest = SYSTEMD_DIR / name
        if src is None:
            if dest.is_file():
                continue
            return {"ok": False, "error": f"{name} unit file missing"}
        text = src.read_text(encoding="utf-8")
        try:
            if dest.is_file() and dest.read_text(encoding="utf-8") == text:
                continue
            dest.write_text(text, encoding="utf-8")
        except OSError as e:
            return {"ok": False, "error": str(e)}
        changed = True
    if changed:
        rc, _out, err = _systemctl("daemon-reload")
        if rc != 0:
            return {"ok": False, "error": err or f"daemon-reload rc {rc}"}
    return {"ok": True, "reloaded": changed}


def _wait_hostapd(wait_s: float = HOSTAPD_WAIT_S) -> bool:
    deadline = time.monotonic() + wait_s
    while True:
        if hostapd_state() == "ENABLED":
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(HOSTAPD_POLL_S)


def _reset_ap_units() -> None:
    """Clear systemd's failed state and start-limit count for both AP units.

    hostapd runs with Restart=on-failure, so one that dies on a radio still
    held by wpa_supplicant is restarted and each restart counts against
    StartLimitBurst. Once the count is spent systemd refuses every start for
    the rest of the interval, which is how the hotspot stayed down. The cap
    still stops a crash loop between our own starts.
    """
    _systemctl("reset-failed", HOSTAPD_UNIT, DNSMASQ_UNIT)


def _settle_radio(iface: str) -> None:
    """Between hotspot tries: stop both units and take the link down.

    ``start_ap`` brings the link back up after NetworkManager has let go of
    it. Cycling the link resets a brcmfmac interface left mid-scan or
    mid-association by the station attempt.
    """
    _systemctl("stop", DNSMASQ_UNIT)
    _systemctl("stop", HOSTAPD_UNIT)
    _reset_ap_units()
    _run(["ip", "link", "set", iface, "down"])


def _release_ap_iface(iface: str) -> None:
    """Stop both units, drop 192.168.4.1, and give wlan0 back to NM."""
    _systemctl("stop", DNSMASQ_UNIT)
    _systemctl("stop", HOSTAPD_UNIT)
    _run(["ip", "addr", "flush", "dev", iface])
    _nmcli("connection", "delete", AP_CONNECTION_NAME)
    _set_managed(iface, True)


def start_ap(
    ssid: str,
    passphrase: str | None = None,
    iface: str = DEFAULT_WIFI_IFACE,
    *,
    scan: bool = True,
) -> dict[str, Any]:
    """Raise the setup hotspot with hostapd on 192.168.4.1/24.

    No passphrase is an open network, which is what the unit raises (install
    plan §5): the page on it sets only Wi-Fi, and nothing else on the unit
    answers there. A passphrase that is given must be 8 characters or more
    (the WPA2 minimum); a shorter one is refused, never silently opened.

    NetworkManager is told to leave ``wlan0`` alone, then hostapd beacons
    and dnsmasq serves DHCP and the captive DNS. A leftover
    ``wqm1-setup-ap`` NM profile is deleted so a later ``managed yes``
    cannot raise the shared-mode AP that advertises WPA-PSK-SHA256.

    ``scan=False`` skips the station scan that fills the page's network list.
    A retry passes it: the list from the first try is still there, and a scan
    in progress is one more thing holding the radio.
    """
    if not _SSID_RE.match(ssid or ""):
        return {"ok": False, "error": "invalid ssid"}
    if passphrase:
        if len(passphrase) < 8:
            return {"ok": False, "error": "passphrase must be at least 8 characters"}
        if any(ord(ch) < 32 for ch in passphrase):
            return {"ok": False, "error": "invalid passphrase"}
    else:
        passphrase = None
    if netsim.is_virtual():
        if not netsim.ap_active() and scan:
            _cache_scan_before_ap(iface)
        result = netsim.start_ap(ssid, passphrase)
        if result.get("ok"):
            _arm_portal()
        return result
    if ap_active(iface):
        _arm_portal()
        return {"ok": True, "ssid": ssid, "already": True}
    installed = ensure_ap_units()
    if not installed.get("ok"):
        return {"ok": False, "error": str(installed.get("error") or "ap units")}
    if scan:
        _cache_scan_before_ap(iface)
    # Best-effort. An unmanaged or idle interface has nothing to disconnect.
    _nmcli("device", "disconnect", iface)
    _nmcli("connection", "delete", AP_CONNECTION_NAME)
    rc, out, err = _set_managed(iface, False)
    if rc != 0:
        reason = _nm_error(rc, out, err)
        logger.error("Could not unmanage %s: %s", iface, reason)
        return {"ok": False, "error": reason}
    try:
        _write_private(
            hostapd_conf_path(),
            hostapd_config(ssid, passphrase, iface, wifi_country(), AP_CHANNEL),
            0o600,
        )
    except OSError as e:
        _set_managed(iface, True)
        return {"ok": False, "error": str(e)}
    dns = ensure_dnsmasq_conf()
    if not dns.get("ok"):
        _set_managed(iface, True)
        return {"ok": False, "error": str(dns.get("error") or "dnsmasq config")}
    _run(["ip", "link", "set", iface, "up"])
    rc, out, err = _run(["ip", "addr", "replace", AP_SUBNET, "dev", iface])
    if rc != 0:
        _set_managed(iface, True)
        return {"ok": False, "error": err or out or f"ip addr rc {rc}"}
    _reset_ap_units()
    rc, out, err = _systemctl("start", HOSTAPD_UNIT)
    if rc != 0 or not _wait_hostapd():
        reason = _nm_error(rc, out, err) if rc != 0 else "hostapd did not reach ENABLED"
        logger.error("hostapd start failed: %s", reason)
        _release_ap_iface(iface)
        return {"ok": False, "error": reason}
    _run(["iw", "dev", iface, "set", "power_save", "off"])
    rc, out, err = _systemctl("start", DNSMASQ_UNIT)
    if rc != 0:
        reason = _nm_error(rc, out, err)
        logger.error("dnsmasq start failed: %s", reason)
        _release_ap_iface(iface)
        return {"ok": False, "error": reason}
    logger.info("Setup AP up: %s on %s", ssid, iface)
    _arm_portal()
    return {"ok": True, "ssid": ssid, "address": AP_ADDRESS}


def stop_ap(iface: str = DEFAULT_WIFI_IFACE) -> dict[str, Any]:
    """Stop dnsmasq, then hostapd, flush 192.168.4.1, and return wlan0 to NM."""
    if netsim.is_virtual():
        return netsim.stop_ap()
    _release_ap_iface(iface)
    return {"ok": True}


def parse_iw_scan(text: str) -> list[dict[str, Any]]:
    """SSIDs from ``iw dev wlan0 scan``, strongest first.

    NetworkManager cannot scan while ``wlan0`` is unmanaged for hostapd.
    ``iw`` can. Band, bars, and security (enterprise, WPA3-only, open) come
    from the same text. A hidden SSID is kept so the setup page can ask for
    the name.
    """
    return _parse_iw_scan(text)


def _scan_iw(iface: str) -> list[dict[str, Any]]:
    rc, out, _ = _run(["iw", "dev", iface, "scan"], timeout=20)
    if rc != 0:
        return []
    return parse_iw_scan(out)


def scan_networks(iface: str = DEFAULT_WIFI_IFACE) -> list[dict[str, Any]]:
    """Visible networks, strongest first. Never raises; empty on failure.

    While the setup AP holds ``wlan0``, NetworkManager is not managing it,
    so the scan goes through ``iw``. A station link still uses ``nmcli``.
    """
    if netsim.is_virtual():
        return [annotate_network(n) for n in netsim.scan_networks()]
    if ap_active(iface) or iface_state(iface) == "unmanaged":
        return _scan_iw(iface)
    _nmcli("device", "wifi", "rescan", "ifname", iface, timeout=20)
    rc, out, _ = _nmcli(
        "-t",
        "-f",
        "SSID,SIGNAL,SECURITY,FREQ",
        "device",
        "wifi",
        "list",
        "ifname",
        iface,
    )
    if rc != 0:
        return []
    return parse_nmcli_wifi(out)


SCAN_CACHE = Path("/run/bluesignal/scan.json")
# Readable by the port-80 page (the install user). Network names in range,
# no secret: the rows are ``annotate_network`` output and carry no password.
SCAN_CACHE_MODE = 0o644


def scan_cache_path() -> Path:
    override = os.environ.get("WQM1_SCAN_CACHE")
    return Path(override) if override else SCAN_CACHE


def write_scan_cache(networks: list[dict[str, Any]]) -> bool:
    """Record a scan for the port-80 page. Never raises."""
    payload = {
        "at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "networks": [annotate_network(n) for n in networks],
    }
    try:
        atomic_write_text(scan_cache_path(), json.dumps(payload), mode=SCAN_CACHE_MODE)
    except OSError as e:
        logger.warning("Scan list not cached: %s", e)
        return False
    return True


def read_scan_cache() -> dict[str, Any]:
    """The last cached scan: ``{"at": str | None, "networks": [...]}``."""
    try:
        raw = json.loads(scan_cache_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"at": None, "networks": []}
    rows = raw.get("networks") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        return {"at": None, "networks": []}
    networks = [annotate_network(r) for r in rows if isinstance(r, dict)]
    return {"at": raw.get("at") if isinstance(raw.get("at"), str) else None, "networks": networks}


def _cache_scan_before_ap(iface: str) -> None:
    """Scan while the radio is still a station and keep the list.

    The spec lists scanning in AP mode as unverified on the BCM43430, so the
    port-80 page shows this list first and a rescan is only a refresh.
    """
    try:
        rows = scan_networks(iface)
        if not rows and not netsim.is_virtual():
            # NetworkManager's list fills a few seconds after a rescan.
            time.sleep(SCAN_POLL_S)
            rows = scan_networks(iface)
    except Exception:  # noqa: BLE001 - a scan never decides whether the AP comes up
        logger.exception("Scan before the setup network failed")
        return
    if rows:
        write_scan_cache(rows)


def refresh_scan_cache(iface: str = DEFAULT_WIFI_IFACE) -> dict[str, Any]:
    """Rescan for the port-80 page without dropping the setup network.

    While the setup network is up the scan is ``iw dev <iface> scan ap-force``
    (root). An error or an empty answer keeps the cached list: dropping the
    setup network to rescan would drop the phone. Returns ``{"ok", "count"}``.
    """
    if netsim.is_virtual():
        rows = scan_networks(iface)
    elif ap_active(iface):
        rc, out, _err = _run(["iw", "dev", iface, "scan", "ap-force"], timeout=20)
        rows = parse_iw_scan(out) if rc == 0 else []
    else:
        rows = scan_networks(iface)
    if not rows:
        return {"ok": False, "count": 0}
    return {"ok": write_scan_cache(rows), "count": len(rows)}


def read_station_rssi(iface: str = DEFAULT_WIFI_IFACE) -> int | None:
    """dBm of the station link just joined, or None when ``iw`` did not say.

    Called after a successful join so ``wqm1-status.txt`` can record
    ``station_rssi``. A simulated unit reports the virtual radio.
    """
    if netsim.is_virtual():
        return netsim.rssi_dbm()
    rc, out, _ = _run(["iw", "dev", iface, "link"], timeout=5)
    if rc != 0:
        return None
    return parse_iw_link(out)


def _sign_in_verdict() -> str:
    """``captive``, ``clear``, or ``unknown``. A probe error stays unknown."""
    try:
        return probe_sign_in_page()
    except Exception:  # noqa: BLE001 — the join result must not depend on the probe
        logger.debug("Sign-in probe failed", exc_info=True)
        return "unknown"


def usable_host_ipv4(addr: str) -> bool:
    """True for a unicast IPv4 that can be a gateway or DNS server.

    Link-local ``169.254.x``, loopback, ``0.0.0.0``, and multicast are not.
    A site router may live at ``192.168.4.1`` — that address is only
    forbidden as *this unit's* station address (see ``usable_ipv4``).
    """
    text = (addr or "").split("/", 1)[0].strip()
    try:
        ip = ipaddress.IPv4Address(text)
    except (ValueError, ipaddress.AddressValueError):
        return False
    return not (ip.is_link_local or ip.is_loopback or ip.is_unspecified or ip.is_multicast)


def usable_ipv4(addr: str) -> bool:
    """True for a DHCP (or static) IPv4 address an installer can reach.

    Link-local ``169.254.x`` is what the stack invents when no one answered
    DHCP. Loopback, ``0.0.0.0``, multicast, and the setup AP address
    (``192.168.4.1``) are not a site address either. The AP address is the
    hotspot itself; treating it as a station LAN IP made ``/status`` report
    ``Station: ok 192.168.4.1`` after a live join (bench, 2026-12-21).
    """
    text = (addr or "").split("/", 1)[0].strip()
    if text == AP_ADDRESS:
        return False
    return usable_host_ipv4(addr)


def _is_link_local(addr: str) -> bool:
    text = (addr or "").split("/", 1)[0].strip()
    try:
        return ipaddress.IPv4Address(text).is_link_local
    except (ValueError, ipaddress.AddressValueError):
        return False


def parse_ipv4_addrs(text: str) -> list[str]:
    """IPv4 addresses from ``ip -4 -o addr`` output, in order."""
    return _INET_RE.findall(text or "")


def parse_default_gateway(text: str) -> str | None:
    """The ``default via`` address on one interface's route table, if any."""
    match = _GW_RE.search(text or "")
    return match.group(1) if match else None


def _redact_secret(text: str, secret: str | None) -> str:
    cleaned = " ".join((text or "").split())
    if secret and len(secret) >= 4 and secret in cleaned:
        cleaned = cleaned.replace(secret, "[redacted]")
    return cleaned


def _classify_connect_error(text: str) -> str | None:
    """A fast failure from nmcli's own text, before the address wait.

    DHCP and route failures are not decided here: the poll is what tells
    a late lease from a dead router.

    ``device_unavailable`` is NetworkManager refusing to activate the
    profile on wlan0 (typical wording: "Connection 'bs-try-…' is not
    available on device wlan0 because …"). That is not a wrong password
    and not a reason to lock the next try to 2.4 GHz.
    """
    low = (text or "").lower()
    if "secret" in low or "wrong password" in low or "invalid password" in low:
        return "wrong_password"
    if "not available on device" in low or "is not available" in low:
        return "device_unavailable"
    if (
        "no network with ssid" in low
        or "ssid not found" in low
        # `nmcli connection up` words it these ways (NetworkManager 1.52).
        or "network could not be found" in low
        or "no compatible access point" in low
    ):
        return "not_found"
    return None


def _join_message(kind: str, link_local: list[str]) -> str:
    if kind == "no_dhcp" and link_local:
        return _JOIN_MESSAGES["no_dhcp_link_local"]
    return _JOIN_MESSAGES.get(kind, _JOIN_MESSAGES["no_association"])


def _join_result(
    *,
    ok: bool,
    connected: bool,
    ap_restored: bool,
    error: str | None,
    message: str | None = None,
    reason: str | None = None,
    ip: str | None = None,
) -> dict[str, Any]:
    return {
        "ok": ok,
        "connected": connected,
        "ap_restored": ap_restored,
        "error": error,
        "message": message,
        "reason": reason,
        "ip": ip,
    }


def associated_ssid(iface: str = DEFAULT_WIFI_IFACE) -> str | None:
    """SSID of the active station on ``iface``, or None when it is the AP
    or there is no association."""
    if netsim.is_virtual():
        return netsim.current_ssid()
    rc, out, _ = _nmcli("-t", "-f", "DEVICE,STATE,CONNECTION", "device", "status")
    if rc != 0:
        return None
    for line in out.splitlines():
        parts = line.split(":")
        if len(parts) >= 3 and parts[0] == iface and parts[1] == "connected":
            name = parts[2]
            if not name or name in ("--", AP_CONNECTION_NAME):
                return None
            rc2, ssid, _ = _nmcli("-g", "802-11-wireless.ssid", "connection", "show", name)
            return (ssid or name) if rc2 == 0 else name
    return None


def read_iface_net(iface: str = DEFAULT_WIFI_IFACE) -> dict[str, Any]:
    """Association, IPv4 addresses, gateway, and DNS for ``iface``.

    Never raises. A simulated unit reports the virtual station address and
    does not read the laptop's routes.
    """
    empty: dict[str, Any] = {
        "ssid": None,
        "usable": [],
        "link_local": [],
        "gateway": None,
        "dns": [],
    }
    if netsim.is_virtual():
        ssid = netsim.current_ssid()
        if not ssid:
            return empty
        return {
            "ssid": ssid,
            "usable": ["192.168.1.57"],
            "link_local": [],
            "gateway": "192.168.1.1",
            "dns": ["192.168.1.1"],
        }
    ssid = associated_ssid(iface)
    rc, out, _ = _run(["ip", "-4", "-o", "addr", "show", "dev", iface])
    addrs = parse_ipv4_addrs(out if rc == 0 else "")
    usable = [addr for addr in addrs if usable_ipv4(addr)]
    link_local = [addr for addr in addrs if _is_link_local(addr)]
    rc2, routes, _ = _run(["ip", "-4", "route", "show", "dev", iface])
    gateway = parse_default_gateway(routes if rc2 == 0 else "")
    dns: list[str] = []
    rc3, dns_out, _ = _nmcli("-g", "IP4.DNS", "device", "show", iface)
    if rc3 == 0:
        for line in (dns_out or "").splitlines():
            host = line.strip().split("/", 1)[0]
            if host and host != "--" and usable_host_ipv4(host):
                dns.append(host)
    return {
        "ssid": ssid,
        "usable": usable,
        "link_local": link_local,
        "gateway": gateway,
        "dns": dns,
    }


def _tcp_answered(host: str, port: int, timeout: float) -> bool:
    """True when ``host`` accepts the TCP connection or refuses it.

    A refusal means the host is on the network and answered. A timeout or
    an unreachable route does not.
    """
    if not host:
        return False
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        rc = sock.connect_ex((host, int(port)))
    except OSError:
        return False
    finally:
        sock.close()
    return rc in (0, errno.ECONNREFUSED)


def _dns_query() -> bytes:
    """One recursive A query for example.com. Any DNS reply counts."""
    header = b"\x00\x01\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00"
    question = b"\x07example\x03com\x00\x00\x01\x00\x01"
    return header + question


def _dns_answered(host: str, timeout: float) -> bool:
    if not host:
        return False
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.settimeout(timeout)
        sock.sendto(_dns_query(), (host, 53))
        data, _addr = sock.recvfrom(512)
    except OSError:
        return False
    finally:
        sock.close()
    return len(data) >= 12


def reach_gateway_or_dns(
    gateway: str | None,
    dns: list[str],
    *,
    timeout: float = PROBE_TIMEOUT_S,
    clock: Any = time.monotonic,
    deadline: float | None = None,
) -> bool:
    """True when the gateway answers TCP/80 or TCP/443, or a DNS server answers.

    Stops at ``deadline`` so a dead router cannot stretch the join past
    ``ADDRESS_WAIT_S``. Connection refused counts: the host is there.
    """

    def pending() -> bool:
        return deadline is None or clock() < deadline

    if (
        gateway
        and pending()
        and (_tcp_answered(gateway, 443, timeout) or _tcp_answered(gateway, 80, timeout))
    ):
        return True
    targets: list[str] = []
    for host in [*(dns or []), gateway or ""]:
        if host and host not in targets:
            targets.append(host)
    for host in targets:
        if not pending():
            return False
        if _dns_answered(host, timeout):
            return True
    return False


# ``ssl`` verify codes for a certificate the clock says is not valid yet,
# or no longer valid. Either means the unit's clock may be wrong.
_CERT_TIME_CODES = {9, 10}


def _is_cert_time_error(err: BaseException | None) -> bool:
    if isinstance(err, ssl.SSLCertVerificationError):
        if getattr(err, "verify_code", None) in _CERT_TIME_CODES:
            return True
        text = str(getattr(err, "verify_message", "") or err).lower()
        return "not yet valid" in text or "has expired" in text
    return False


def _https_status(url: str, timeout: float = HTTPS_TIMEOUT_S) -> str:
    """``ok`` when the HTTPS server at ``url`` answered with any status,
    ``time`` on a certificate-time error, else ``fail``.

    Certificate verification stays on: an answer proves DNS, routing and TLS
    through this network. The status code does not matter.
    """
    request = urllib.request.Request(url, method="HEAD")  # noqa: S310 - https only
    try:
        with urllib.request.urlopen(  # nosec B310 - fixed https URL, verified TLS
            request, timeout=timeout, context=ssl.create_default_context()
        ):
            return "ok"
    except urllib.error.HTTPError:
        return "ok"
    except urllib.error.URLError as e:
        return "time" if _is_cert_time_error(e.reason) else "fail"
    except ssl.SSLCertVerificationError as e:
        return "time" if _is_cert_time_error(e) else "fail"
    except (OSError, ValueError):
        return "fail"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Stop at the first answer. A host that sends plain HTTP on to HTTPS
    answers with a 3xx that already carries ``Date``; following it would
    hit the very certificate check a wrong clock fails."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN201
        return None


_DATE_OPENER = urllib.request.build_opener(_NoRedirect)


def _http_date(url: str, timeout: float = HTTPS_TIMEOUT_S) -> datetime | None:
    """The ``Date`` header from a plain-HTTP answer, or None. Unauthenticated.

    Any status counts, a redirect included: it is not followed.
    """
    request = urllib.request.Request(url, method="HEAD")  # noqa: S310 - Date only
    headers: Any = None
    try:
        with _DATE_OPENER.open(  # nosec B310 - fixed URL; only the Date header is read
            request, timeout=timeout
        ) as resp:
            headers = resp.headers
    except urllib.error.HTTPError as e:
        headers = e.headers
    except (OSError, ValueError):
        return None
    raw = headers.get("Date") if headers is not None else None
    if not raw:
        return None
    try:
        parsed = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if parsed is None or parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _add_years(when: datetime, years: int) -> datetime:
    try:
        return when.replace(year=when.year + years)
    except ValueError:  # 29 February into a year without one
        return when.replace(year=when.year + years, day=28)


def clock_step_allowed(now: datetime, header: datetime) -> bool:
    """True when ``header`` is ahead of ``now`` by at most CLOCK_STEP_MAX_YEARS
    calendar years (inclusive). Never backwards.

    The cap bounds a forged ``Date``; it does not make the header trusted. A
    unit further behind recovers through GPS (``utils.clock.observe_gps``).
    """
    return now < header <= _add_years(now, CLOCK_STEP_MAX_YEARS)


CLOCK_STEP_MARKER = Path("/run/bluesignal/clock-stepped")


def clock_step_marker() -> Path:
    """Written after a clock step; /run is emptied by a reboot."""
    override = os.environ.get("WQM1_CLOCK_STEP_MARKER")
    return Path(override) if override else CLOCK_STEP_MARKER


# Set by a step in this process. The marker is what a reboot clears; this is
# what still refuses a second step when the marker could not be written.
_STEPPED_IN_PROCESS = False


def _clock_stepped_this_boot() -> bool:
    return _STEPPED_IN_PROCESS or clock_step_marker().exists()


def _mark_clock_stepped() -> None:
    global _STEPPED_IN_PROCESS
    _STEPPED_IN_PROCESS = True
    try:
        path = clock_step_marker()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") + "\n")
    except OSError as e:
        logger.warning(
            "Clock step not recorded on disk; refusing further steps in this process: %s", e
        )


def _ntp_synced() -> bool:
    from utils.clock import ClockDiscipline

    return ClockDiscipline().ntp_synced()


def _set_clock(when: datetime) -> bool:
    from utils.clock import _set_system_time

    return _set_system_time(when)


def _repair_clock(
    host: str,
    *,
    http_date: Callable[[str], datetime | None],
    now: Callable[[], datetime],
    set_time: Callable[[datetime], bool],
    ntp_synced: Callable[[], bool],
    stepped_this_boot: Callable[[], bool] = _clock_stepped_this_boot,
    mark_stepped: Callable[[], None] = _mark_clock_stepped,
) -> dict[str, Any]:
    """Move a stuck clock forward from the API host's ``Date`` header.

    At most once per boot. The header is unauthenticated, so the cap bounds
    one forged step; refusing a second one stops a LAN that keeps forging it
    from walking the clock forward two years per join.
    """
    if ntp_synced():
        return {"action": "none", "reason": "ntp"}
    if stepped_this_boot():
        logger.warning("Not moving the clock again: it was already set forward this boot")
        return {"action": "refused", "reason": "once_per_boot"}
    header = http_date(f"http://{host}/")
    current = now()
    if header is None:
        return {"action": "none", "reason": "no_date"}
    if not clock_step_allowed(current, header):
        logger.warning(
            "Not moving the clock from %s to an HTTP Date of %s (outside the %d-year cap)",
            current.strftime("%Y-%m-%dT%H:%M:%SZ"),
            header.strftime("%Y-%m-%dT%H:%M:%SZ"),
            CLOCK_STEP_MAX_YEARS,
        )
        return {"action": "refused", "reason": "step"}
    ok = False
    try:
        ok = bool(set_time(header))
    except Exception as e:  # noqa: BLE001 - a failed correction is logged, never fatal
        logger.error("clock correction from HTTP Date failed: %s", e)
    if ok:
        mark_stepped()
        logger.warning(
            "System clock set forward from the API host's Date header: %s -> %s",
            current.strftime("%Y-%m-%dT%H:%M:%SZ"),
            header.strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
    return {"action": "set" if ok else "set_failed", "reason": "cert_time"}


def reach_bluesignal(
    api_base: str,
    *,
    sleep: Callable[[float], Any] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    hold_s: float = BLUESIGNAL_HOLD_S,
    poll_s: float = BLUESIGNAL_POLL_S,
    probe: Callable[[str], str] | None = None,
    http_date: Callable[[str], datetime | None] | None = None,
    now: Callable[[], datetime] | None = None,
    set_time: Callable[[datetime], bool] | None = None,
    ntp_synced: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """True only when BlueSignal answered over HTTPS through this network.

    Tries every ``poll_s`` for ``hold_s``. On a certificate-time error with
    timesyncd unsynced, moves the clock forward from the API host's ``Date``
    header (bounded by ``clock_step_allowed``) and retries once.
    Returns ``{"ok", "clock"}``.
    """
    probe = probe or _https_status
    http_date = http_date or _http_date
    now = now or (lambda: datetime.now(UTC))
    set_time = set_time or _set_clock
    ntp_synced = ntp_synced or _ntp_synced
    host = urlparse(api_base or "").hostname
    if not host:
        logger.error("No BlueSignal API host configured; the join cannot be proven")
        return {"ok": False, "clock": None}
    url = f"https://{host}/"
    deadline = clock() + hold_s
    clock_record: dict[str, Any] | None = None
    while True:
        verdict = probe(url)
        if verdict == "ok":
            return {"ok": True, "clock": clock_record}
        if verdict == "time" and clock_record is None:
            clock_record = _repair_clock(
                host,
                http_date=http_date,
                now=now,
                set_time=set_time,
                ntp_synced=ntp_synced,
            )
            if clock_record.get("action") == "set" and probe(url) == "ok":
                return {"ok": True, "clock": clock_record}
        if clock() >= deadline:
            logger.warning("BlueSignal did not answer through this network in %.0f s", hold_s)
            return {"ok": False, "clock": clock_record}
        sleep(poll_s)


def _default_api_base() -> str:
    try:
        from utils.config import get_settings

        return str(get_settings().cloud_api_base or "")
    except Exception as e:  # noqa: BLE001 - an unreadable config is a failed proof, not a crash
        logger.error("Could not read cloud_api_base: %s", e)
        return ""


def _publish_station(**fields: Any) -> None:
    """Best-effort ``wqm1-status.txt`` update. A failed write must not decide
    whether the join, or the hotspot that follows it, succeeded."""
    try:
        from diagnostics.boot_status import write_boot_status

        write_boot_status(**fields)
    except Exception as e:  # noqa: BLE001 — the join result is the status, not the file
        logger.error("Could not record station status: %s", e)


def _station_ready(iface: str = DEFAULT_WIFI_IFACE) -> dict[str, Any] | None:
    """Station link plus a usable IPv4, or None.

    Used at boot. Gateway reachability is deliberately not required: an
    ISP outage during reboot must not drop a commissioned unit off the
    site Wi-Fi and raise the setup hotspot in its place. ``join_network``
    is the stricter check.
    """
    if not station_connected(iface):
        return None
    snap = read_iface_net(iface)
    if not snap.get("usable"):
        return None
    return snap


def _restore_ap(
    had_ap: bool,
    ap_ssid: str | None,
    ap_passphrase: str | None,
    iface: str,
    sleep: Any,
    clock: Any = time.monotonic,
    *,
    secrets_to_hide: tuple[str | None, ...] = (),
) -> bool:
    """Bring the setup hotspot back. ``start_ap`` arms the portal.

    At least ``AP_ATTEMPTS`` tries, and then more until ``AP_RESTORE_S`` has
    passed since the first, never more than ``AP_RESTORE_MAX_TRIES``. Between
    tries the units are stopped, their start-limit count is cleared and the
    link is cycled (``_settle_radio``). Only the first try scans. When every
    try fails, hostapd's and NetworkManager's last journal lines go onto the
    card as ``wqm1-apfail.txt`` with ``secrets_to_hide`` removed, so the
    reason can be read on a laptop.
    """
    if not (had_ap and ap_ssid):
        return False
    started = clock()
    last: dict[str, Any] = {}
    for attempt in range(max(1, AP_RESTORE_MAX_TRIES)):
        last = start_ap(ap_ssid, ap_passphrase, iface, scan=attempt == 0)
        if last.get("ok"):
            if attempt:
                logger.info("Setup hotspot back on try %d", attempt + 1)
            return True
        tries = attempt + 1
        if tries >= max(1, AP_ATTEMPTS) and clock() - started >= AP_RESTORE_S:
            break
        if tries >= AP_RESTORE_MAX_TRIES:
            break
        logger.warning("Setup hotspot try %d failed: %s", tries, last.get("error"))
        _settle_radio(iface)
        sleep(2 if tries < AP_ATTEMPTS else AP_RESTORE_PAUSE_S)
    logger.error("Setup hotspot did not come back: %s", last.get("error"))
    # _settle_radio took the link down before the last try, and a try that
    # failed before `ip link set up` leaves it there. NetworkManager gets it
    # back, so a saved network can still be joined while the guard waits.
    _run(["ip", "link", "set", iface, "up"])
    _set_managed(iface, True)
    _record_ap_failure(str(last.get("error") or "unknown"), secrets_to_hide)
    return False


def _schedule_hotspot_recovery(
    had_ap: bool,
    ap_ssid: str | None,
    ap_passphrase: str | None,
    iface: str,
    sleep: Any,
    *,
    secrets_to_hide: tuple[str | None, ...] = (),
) -> None:
    """Start a backed-off hotspot retry in this process, or no-op in tests.

    Tests inject a fake ``sleep``. They call ``_recover_hotspot`` themselves
    so join-path assertions (try counts, ``ap_restored``) stay exact.
    Production ``join_network`` uses ``time.sleep`` and the join service
    stays up, so the thread outlives the failed join. ``secrets_to_hide``
    is the site Wi-Fi password: a failed recovery restore must not write
    it onto the card.
    """
    if not (had_ap and ap_ssid) or netsim.is_virtual():
        return
    if sleep is not time.sleep:
        return
    thread = threading.Thread(
        target=_recover_hotspot,
        name="wqm1-hotspot-recovery",
        kwargs={
            "ap_ssid": ap_ssid,
            "ap_passphrase": ap_passphrase,
            "iface": iface,
            "secrets_to_hide": secrets_to_hide,
        },
        daemon=True,
    )
    thread.start()


def _retry_hotspot(
    had_ap: bool,
    ap_ssid: str | None,
    ap_passphrase: str | None,
    iface: str,
    sleep: Any,
    *,
    secrets_to_hide: tuple[str | None, ...] = (),
) -> None:
    """After an attempted restore failed, kick the guard and keep retrying.

    A join that started with BlueSignal Setup already down must not reset
    the saved-network grace: the 1-minute timer is already on that case.
    """
    if not (had_ap and ap_ssid):
        return
    for secret in secrets_to_hide:
        _remember_join_secret(secret)
    _clear_guard()
    _schedule_hotspot_recovery(
        True, ap_ssid, ap_passphrase, iface, sleep, secrets_to_hide=secrets_to_hide
    )


def _recover_hotspot(
    ap_ssid: str,
    ap_passphrase: str | None,
    iface: str = DEFAULT_WIFI_IFACE,
    sleep: Any = time.sleep,
    clock: Any = time.monotonic,
    backoff: tuple[float, ...] | None = None,
    *,
    secrets_to_hide: tuple[str | None, ...] = (),
    skip_budget: float | None = None,
) -> bool:
    """Bring BlueSignal Setup back after ``_restore_ap`` gave up.

    Sleeps without the radio lock. Each restore try takes ``wifi_radio_lock``
    non-blocking and skips if a join already holds it. A skip does not
    spend a backoff slot, so recovery still runs after the lock is free.
    Skip waiting is bounded separately; time spent inside ``_restore_ap``
    does not drop later backoff tries. Stops when the hotspot is up, the
    unit is on site Wi-Fi, the restore backoff is spent, or skip waiting
    is spent. ``secrets_to_hide`` is passed to ``_restore_ap`` so a failed
    recovery cannot overwrite ``wqm1-apfail.txt`` with the site Wi-Fi
    password.
    """
    waits = backoff if backoff is not None else HOTSPOT_RECOVERY_BACKOFF_S
    if skip_budget is None:
        # Tests pass a short ``backoff``; keep their skip bound to that tuple.
        skip_budget = sum(waits) if backoff is not None else HOTSPOT_RECOVERY_SKIP_BUDGET_S
    skip_wait = min(HOTSPOT_RECOVERY_SKIP_S, waits[0]) if waits else HOTSPOT_RECOVERY_SKIP_S
    last_error = "not attempted"
    restore_i = 0
    skipped = False
    skip_spent = 0.0
    while restore_i < len(waits):
        wait_s = skip_wait if skipped else waits[restore_i]
        sleep(wait_s)
        if skipped:
            skip_spent += wait_s
        with wifi_radio_lock(blocking=False) as held:
            if not held:
                logger.warning(
                    "Hotspot recovery try %d skipped: radio in use",
                    restore_i + 1,
                )
                last_error = "wlan0 in use"
                if skip_spent >= skip_budget:
                    break
                skipped = True
                continue
            skipped = False
            if ap_active(iface):
                logger.info("Hotspot recovery: setup network already up")
                return True
            if _station_ready(iface):
                logger.info("Hotspot recovery: unit is on the site network")
                return True
            restored = _restore_ap(
                True,
                ap_ssid,
                ap_passphrase,
                iface,
                sleep,
                clock,
                secrets_to_hide=secrets_to_hide,
            )
            if restored:
                portal = wait_until_reachable(seconds=3.0, pause=sleep)
                _publish_station(hotspot="up", ssid=ap_ssid, portal=portal)
                logger.warning("Setup hotspot back on recovery try %d", restore_i + 1)
                return True
            last_error = "start_ap failed"
            restore_i += 1
    logger.error(
        "Setup hotspot did not come back after %d recovery tries: %s",
        restore_i,
        last_error,
    )
    return False


def _remember_join_secret(secret: str | None) -> None:
    """Keep ``secret`` so a later ``wqm1-apfail.txt`` write can redact it."""
    if not secret or len(secret) < 4:
        return
    with _JOIN_SECRETS_LOCK:
        if secret not in _JOIN_SECRETS:
            _JOIN_SECRETS.append(secret)
        del _JOIN_SECRETS[:-_JOIN_SECRETS_MAX]


def _hidden_join_secrets() -> tuple[str, ...]:
    with _JOIN_SECRETS_LOCK:
        return tuple(_JOIN_SECRETS)


def _clear_join_secrets() -> None:
    with _JOIN_SECRETS_LOCK:
        _JOIN_SECRETS.clear()


def _note_join_had_ap(had_ap: bool) -> None:
    _JOIN_HAD_AP.value = bool(had_ap)


def _join_had_ap() -> bool:
    """True when this join's locked section found BlueSignal Setup up."""
    return bool(getattr(_JOIN_HAD_AP, "value", False))


def _record_ap_failure(error: str, secrets_to_hide: tuple[str | None, ...] = ()) -> None:
    """Write why the hotspot is down onto the boot partition. Never raises."""
    try:
        from diagnostics.ap_fail import known_passphrases, publish_clue, strip_passphrases

        text = (
            f"setup hotspot did not come back: {' '.join(error.split())}\n"
            f"--- {HOSTAPD_UNIT}\n{_journal_for_clue(HOSTAPD_UNIT, 25)}"
            f"--- NetworkManager.service\n{_journal_for_clue('NetworkManager.service', 25)}"
        )
        hide: list[str] = []
        seen: set[str] = set()
        for secret in (*secrets_to_hide, *_hidden_join_secrets(), *known_passphrases()):
            if secret and secret not in seen:
                seen.add(secret)
                hide.append(secret)
        # Longer secrets first: a short password that is a prefix of a later
        # one must not split the later secret before it is redacted.
        hide.sort(key=len, reverse=True)
        for secret in hide:
            text = _redact_secret_lines(text, secret)
        if not publish_clue(strip_passphrases(text, hide)):
            logger.warning("Could not write wqm1-apfail.txt")
    except Exception:  # noqa: BLE001 - the clue never decides the hotspot
        logger.exception("Could not record why the hotspot is down")


def _journal_for_clue(unit: str, lines: int) -> str:
    from diagnostics.ap_fail import journal_tail

    return journal_tail(unit, lines)


def _redact_secret_lines(text: str, secret: str) -> str:
    """``text`` with ``secret`` replaced, line by line (keeps the newlines)."""
    if not secret or len(secret) < 4:
        return text
    return text.replace(secret, "[redacted]")


def _visible_ssids(iface: str) -> set[str]:
    """SSIDs in NetworkManager's scan list right now (no rescan here)."""
    rc, out, _ = _nmcli(
        "-t",
        "-f",
        "SSID,SIGNAL,SECURITY,FREQ",
        "device",
        "wifi",
        "list",
        "ifname",
        iface,
    )
    if rc != 0:
        return set()
    return {str(n.get("ssid") or "") for n in parse_nmcli_wifi(out) if n.get("ssid")}


def wait_for_ssid(
    ssid: str,
    iface: str = DEFAULT_WIFI_IFACE,
    sleep: Any = time.sleep,
    clock: Any = time.monotonic,
    wait_s: float = SCAN_WAIT_S,
) -> bool:
    """Rescan until ``ssid`` is in NetworkManager's list, or ``wait_s`` passes.

    True when it was seen. False is not a verdict on its own: a hidden
    network never appears in a scan, so the caller still tries the join.
    """
    deadline = clock() + wait_s
    while True:
        _nmcli("device", "wifi", "rescan", "ifname", iface, timeout=20)
        if ssid in _visible_ssids(iface):
            return True
        if clock() >= deadline:
            return False
        sleep(SCAN_POLL_S)


def try_profile_argv(
    name: str,
    ssid: str,
    password: str | None,
    iface: str,
    *,
    hidden: bool = False,
    lock_2g4: bool = False,
) -> list[str]:
    """``nmcli connection add`` for the ONE profile a join activates.

    Complete before it is brought up: the SSID, the security and password, and
    on a 2.4 GHz-only radio the band lock (``802-11-wireless.band bg``), so
    wpa_supplicant associates with the 2.4 GHz side of a dual-band name.

    Why not ``nmcli device wifi connect … name <n>`` on a pre-made profile
    (what #181 did): nmcli reuses a same-named profile only when it already
    fits the access point (``nm_access_point_connection_valid``). A bare
    profile with no security never fits a WPA2 router, so nmcli built a second
    profile with the same name, the password and no band lock. The lock never
    reached the profile that associated, and the rename after a good join
    could pick either of the two (nmcli 1.52 ``src/nmcli/devices.c``,
    ``do_device_wifi_connect``).

    WPA-PSK covers WPA2 and WPA2/WPA3 transition networks. WPA3-only,
    enterprise and WEP are refused before a join starts (``block_code``).
    The password is one argv element; nothing logs this argv.

    ``lock_2g4`` adds the 2.4 GHz lock on any radio: the second try a
    dual-band radio makes when the first could not get on.
    """
    from utils.wifi_radio import station_nm_settings

    argv = [
        "connection",
        "add",
        "type",
        "wifi",
        "con-name",
        name,
        "ifname",
        iface,
        "ssid",
        ssid,
        *station_nm_settings(frozenset({"2.4"}) if lock_2g4 else None),
    ]
    if hidden:
        argv.extend(["802-11-wireless.hidden", "yes"])
    if password:
        argv.extend(["wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password])
    return argv


def _radio_allows_5ghz() -> bool:
    try:
        from utils.wifi_radio import allows_5ghz

        return allows_5ghz()
    except Exception:  # noqa: BLE001 - an unknown radio is treated as 2.4 GHz only
        logger.exception("Could not read the radio's bands")
        return False


def _iw_link_ssid(iface: str) -> str | None:
    """SSID ``iw`` says the radio is associated to, or None."""
    rc, out, _ = _run(["iw", "dev", iface, "link"], timeout=5)
    if rc != 0:
        return None
    for line in (out or "").splitlines():
        key, sep, val = line.strip().partition(":")
        if sep and key.strip() == "SSID":
            return val.strip() or None
    return None


def _associated_to(ssid: str, iface: str) -> bool:
    """True when the radio is on ``ssid`` already (an address may still be coming)."""
    return _iw_link_ssid(iface) == ssid or associated_ssid(iface) == ssid


def _settle_managed_device(
    iface: str,
    sleep: Any,
    clock: Any,
    deadline: float | None,
) -> None:
    """Hand ``iface`` back to NetworkManager and wait until it is disconnected.

    ``start_ap`` sets wlan0 unmanaged; ``stop_ap`` sets managed yes, but
    brcmfmac can still report unmanaged or unavailable for a few seconds.
    Activating a ``bs-try-`` profile in that window is the bench failure
    ``Connection 'bs-try-…' is not available on device wlan0``. Bounded by
    ``DEVICE_SETTLE_S`` and the join's ``deadline``.
    """
    _set_managed(iface, True)
    cap = clock() + DEVICE_SETTLE_S
    if deadline is not None:
        cap = min(cap, deadline)
    while clock() < cap:
        if iface_state(iface) == "disconnected":
            return
        sleep(DEVICE_SETTLE_POLL_S)


def _connect(
    ssid: str,
    password: str | None,
    iface: str,
    sleep: Any,
    clock: Any,
    *,
    name: str | None = None,
    hidden: bool = False,
    deadline: float | None = None,
) -> tuple[int, str, str]:
    """Scan, connect, and retry the failures a slow scan or a band causes.

    1. Wait for the SSID to appear in a fresh scan (a just-released radio
       has an empty list).
    2. If NetworkManager still answers "not found", rescan once more and
       retry.
    3. Then try it as a hidden network (an active probe for this SSID),
       which does not need the network to be in the list at all.

    A radio that can join 5 GHz makes its first try with no band lock, capped
    at ``FIRST_BAND_ATTEMPT_S``. If that try fails for any reason but "not
    found", and the radio is not on the network (an address can still be
    coming), the same name is tried once more locked to 2.4 GHz, and every
    later try keeps the lock. A 2.4 GHz-only radio is locked from the start
    and never makes that extra try.

    A ``hidden`` network is never in a scan, so it goes straight to the
    active probe. Each attempt builds one complete profile under ``name``
    (``try_profile_argv``) and brings exactly that profile up; a failed
    attempt's profile is deleted before the next one.

    ``deadline`` (a ``clock()`` value) bounds the whole thing: waits shrink to
    fit and no attempt starts with less than ``MIN_ATTEMPT_S`` left.

    Returns (rc, nmcli text with the password redacted, last stage).
    """
    name = name or f"{TRY_PROFILE_PREFIX}{secrets.token_hex(4)}"

    def left(cap: float) -> float:
        if deadline is None:
            return cap
        return max(0.0, min(cap, deadline - clock()))

    if hidden:
        attempts = [("hidden", True)]
    else:
        seen = wait_for_ssid(ssid, iface, sleep=sleep, clock=clock, wait_s=left(SCAN_WAIT_S))
        if not seen:
            logger.warning("%s not seen in a scan yet; trying the join anyway", ssid)
        attempts = [("scan", False), ("rescan", False), ("hidden", True)]
    band_retry_left = _radio_allows_5ghz()
    lock_2g4 = False
    unmanaged_retried = False
    rc, nm_text, stage = 0, "", attempts[0][0]
    i = 0
    while i < len(attempts):
        stage, probe_hidden = attempts[i]
        if i and left(float(JOIN_TIMEOUT_S)) < MIN_ATTEMPT_S:
            logger.warning("Join %s: out of time after %d attempt(s)", ssid, i)
            break
        if stage == "rescan":
            wait_for_ssid(ssid, iface, sleep=sleep, clock=clock, wait_s=left(SCAN_WAIT_S / 2))
        if i:
            _nmcli("connection", "delete", name)
        rc, out, err = _nmcli(
            *try_profile_argv(name, ssid, password, iface, hidden=probe_hidden, lock_2g4=lock_2g4)
        )
        if rc != 0:
            # A profile NetworkManager refuses (a malformed password, say) is
            # the answer: there is nothing to bring up.
            nm_text = _redact_secret(err or out or f"nmcli rc {rc}", password)
            logger.warning("Join %s: profile not created: %s", ssid, nm_text)
            return rc, nm_text, PROFILE_REFUSED
        cap = FIRST_BAND_ATTEMPT_S if band_retry_left else float(JOIN_TIMEOUT_S)
        rc, out, err = _nmcli(
            "connection",
            "up",
            name,
            "ifname",
            iface,
            timeout=max(1.0, left(cap)),
        )
        nm_text = _redact_secret(err or out or (f"nmcli rc {rc}" if rc else ""), password)
        if rc == 0:
            return rc, nm_text, stage
        kind = _classify_connect_error(nm_text)
        if kind == "device_unavailable" and not unmanaged_retried:
            # AP→STA hand-off: wlan0 is not yet managed/disconnected.
            # Re-ensure managed, wait for disconnected, retry this profile
            # once. Not a band retry and not a wrong password.
            unmanaged_retried = True
            logger.warning(
                "Join %s: radio not ready (%s) — handing wlan0 to NetworkManager and retrying once",
                ssid,
                nm_text,
            )
            _settle_managed_device(iface, sleep, clock, deadline)
            rc, out, err = _nmcli(
                "connection",
                "up",
                name,
                "ifname",
                iface,
                timeout=max(1.0, left(cap)),
            )
            nm_text = _redact_secret(err or out or (f"nmcli rc {rc}" if rc else ""), password)
            if rc == 0:
                return rc, nm_text, stage
            kind = _classify_connect_error(nm_text)
        if band_retry_left and kind in _BAND_RETRY_KINDS:
            band_retry_left = False
            if _associated_to(ssid, iface):
                # On the network, waiting for an address: the address wait decides.
                return rc, nm_text, stage
            logger.warning(
                "Join %s: %s (radio's own band choice) — trying the 2.4 GHz side", ssid, nm_text
            )
            lock_2g4 = True
            attempts.insert(i + 1, ("2.4ghz", probe_hidden))
            i += 1
            continue
        if kind != "not_found":
            return rc, nm_text, stage
        logger.warning("Join %s: %s (attempt %d/%d)", ssid, nm_text, i + 1, len(attempts))
        i += 1
    return rc, nm_text, stage


def wifi_lock_path() -> Path:
    """``/run/wqm1/wifi.lock``, or ``WQM1_WIFI_LOCK`` in tests."""
    override = os.environ.get("WQM1_WIFI_LOCK")
    return Path(override) if override else WIFI_LOCK_PATH


@contextlib.contextmanager
def wifi_radio_lock(*, blocking: bool = True) -> Any:
    """Exclusive flock on the radio. Yields True when this caller holds it.

    ``join_network`` waits (blocking). ``retry_saved_station`` skips when the
    lock is already held so the 5-minute timer cannot sit on systemd's
    TimeoutStartSec while a phone join runs (issue #163). A missing
    ``/run/wqm1`` must not fail commissioning: we log and yield True without
    a lock so a first boot still joins.
    """
    path = wifi_lock_path()
    fd: int | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, WIFI_LOCK_MODE)
        flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
        fcntl.flock(fd, flags)
    except BlockingIOError:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        yield False
        return
    except OSError as exc:
        logger.warning("Could not lock wlan0 (%s): %s", path, exc)
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        yield True
        return
    try:
        yield True
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)


def join_network(
    ssid: str,
    password: str | None,
    ap_ssid: str | None = None,
    ap_passphrase: str | None = None,
    iface: str = DEFAULT_WIFI_IFACE,
    sleep: Any = time.sleep,
    clock: Any = time.monotonic,
    address_wait_s: float = ADDRESS_WAIT_S,
    on_failure: Callable[[dict[str, Any]], None] | None = None,
    *,
    hidden: bool = False,
    api_base: str | None = None,
    reach: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Join ``ssid`` and report success only when the unit reached BlueSignal.

    Success requires all four, the first three polled until
    ``address_wait_s`` (about a minute): ``wlan0`` is associated to this
    SSID, it has a usable IPv4 address (a DHCP or static lease — not
    link-local ``169.254.x``), that network's gateway or a DNS server
    answers, and then BlueSignal answers over HTTPS (``reach_bluesignal``,
    up to ``BLUESIGNAL_HOLD_S``). The gateway/DNS step stays first, so
    ``no_internet`` remains a distinct reason from ``no_bluesignal``.

    The join runs under a temporary ``bs-try-`` profile. Success renames it
    to the SSID and deletes older profiles for that SSID; failure deletes
    only the temporary profile, so a proven network survives a wrong
    password typed for it (I3).

    On any failure the setup hotspot is raised again when its name was
    given, which also arms the port-80 portal. ``on_failure``
    runs after the reason is known and before that raise, so the setup page
    can store the sentence the phone will show the moment the hotspot is back.

    Returns ``ok``, ``connected``, ``ap_restored``, ``error`` (nmcli text, or
    None), ``message`` (installer sentence, or None), ``reason`` (short code,
    or None), and ``ip``. The caller MUST have warned the user before calling
    this: the AP goes down the moment the join starts.
    """
    if not _SSID_RE.match(ssid or ""):
        return _join_result(
            ok=False,
            connected=False,
            ap_restored=False,
            error="invalid ssid",
            message=_JOIN_MESSAGES["invalid_ssid"],
            reason="invalid_ssid",
        )
    if netsim.is_virtual():
        result = netsim.join_network(ssid, password, ap_ssid, ap_passphrase)
        if not result.get("connected"):
            _notify_failure(on_failure, result)
        _portal_after_join(result)
        if result.get("connected"):
            rssi = netsim.rssi_dbm()
            result["rssi"] = rssi
            _publish_station(
                station=f"ok {result.get('ip') or ''}".strip(),
                hotspot="station",
                portal="down: station",
                station_rssi=format_station_rssi(rssi),
            )
            _confirm_moved_card()
        else:
            short = _STATION_FAIL.get(str(result.get("reason") or ""), "could not join")
            _publish_station(
                station=f"fail: {short}",
                hotspot="up" if result.get("ap_restored") else "down",
                portal="up (80)" if result.get("ap_restored") else "down: hotspot down",
            )
        return result
    _note_join_had_ap(False)
    with wifi_radio_lock(blocking=True):
        return _join_network_locked(
            ssid,
            password,
            ap_ssid,
            ap_passphrase,
            iface,
            sleep,
            clock,
            address_wait_s,
            on_failure,
            hidden=hidden,
            api_base=api_base,
            reach=reach,
        )


def _join_network_locked(
    ssid: str,
    password: str | None,
    ap_ssid: str | None,
    ap_passphrase: str | None,
    iface: str,
    sleep: Any,
    clock: Any,
    address_wait_s: float,
    on_failure: Callable[[dict[str, Any]], None] | None,
    *,
    hidden: bool,
    api_base: str | None,
    reach: Callable[..., dict[str, Any]] | None,
) -> dict[str, Any]:
    had_ap = ap_active(iface)
    _note_join_had_ap(had_ap)
    if had_ap:
        stop_ap(iface)
        # The address is about to disappear. Close port 80 before the join
        # so a phone that is still associated is not kept on our portal,
        # and a successful join cannot leave the listener up (#136).
        _disarm_portal("joining")
    try_name = f"{TRY_PROFILE_PREFIX}{secrets.token_hex(4)}"
    # Scan, association and address share one budget, so the hotspot is back
    # within about a minute of a join that cannot get onto the router.
    budget_end = clock() + JOIN_BUDGET_S
    # One argv element for the password, so a space or a quote is the
    # password and not a shell metacharacter. Nothing here logs that element.
    rc, nm_text, stage = _connect(
        ssid, password, iface, sleep, clock, name=try_name, hidden=hidden, deadline=budget_end
    )
    # The address wait fits inside the budget; a connect NetworkManager
    # finished late still gets ADDRESS_GRACE_S to show its address.
    deadline = min(clock() + address_wait_s, budget_end)
    fast = _classify_connect_error(nm_text) if rc != 0 else None
    if rc == 0:
        deadline = max(deadline, clock() + ADDRESS_GRACE_S)
    elif fast is None and stage != PROFILE_REFUSED and _associated_to(ssid, iface):
        # nmcli gave up at the budget (its own timeout) while the radio is
        # already on this network and only the lease is still coming.
        # NetworkManager keeps activating after nmcli exits, so the address
        # gets the same grace a connect that finished late gets.
        deadline = max(deadline, clock() + ADDRESS_GRACE_S)
    if rc != 0 and stage == PROFILE_REFUSED:
        # No profile, nothing activating: waiting for an address would only
        # keep the hotspot down (Bugbot on #182).
        fast = fast or "no_association"
        snap = read_iface_net(iface)
        return _fail_join(
            ssid=ssid,
            password=password,
            kind=fast,
            nm_text=nm_text,
            link_local=list(snap.get("link_local") or []),
            had_ap=had_ap,
            ap_ssid=ap_ssid,
            ap_passphrase=ap_passphrase,
            iface=iface,
            sleep=sleep,
            on_failure=on_failure,
            profile=try_name,
            clock=clock,
        )
    if fast in ("wrong_password", "not_found", "device_unavailable"):
        snap = read_iface_net(iface)
        # A stale error string must not undo a link that is actually up.
        if snap.get("ssid") != ssid or not snap.get("usable"):
            return _fail_join(
                ssid=ssid,
                password=password,
                kind=fast,
                nm_text=nm_text,
                link_local=list(snap.get("link_local") or []),
                had_ap=had_ap,
                ap_ssid=ap_ssid,
                ap_passphrase=ap_passphrase,
                iface=iface,
                sleep=sleep,
                on_failure=on_failure,
                profile=try_name,
                clock=clock,
            )
    while True:
        snap = read_iface_net(iface)
        usable = list(snap.get("usable") or [])
        on_target = snap.get("ssid") == ssid and bool(usable)
        reached = on_target and reach_gateway_or_dns(
            snap.get("gateway"),
            list(snap.get("dns") or []),
            clock=clock,
            deadline=deadline,
        )
        if on_target and reached:
            if _sign_in_verdict() == "captive":
                return _fail_join(
                    ssid=ssid,
                    password=password,
                    kind="captive_sign_in",
                    nm_text=nm_text,
                    link_local=list(snap.get("link_local") or []),
                    had_ap=had_ap,
                    ap_ssid=ap_ssid,
                    ap_passphrase=ap_passphrase,
                    iface=iface,
                    sleep=sleep,
                    on_failure=on_failure,
                    profile=try_name,
                    clock=clock,
                )
            proof = (reach or reach_bluesignal)(
                api_base if api_base is not None else _default_api_base(),
                sleep=sleep,
                clock=clock,
            )
            if not proof.get("ok"):
                return _fail_join(
                    ssid=ssid,
                    password=password,
                    kind="no_bluesignal",
                    nm_text=nm_text,
                    link_local=list(snap.get("link_local") or []),
                    had_ap=had_ap,
                    ap_ssid=ap_ssid,
                    ap_passphrase=ap_passphrase,
                    iface=iface,
                    sleep=sleep,
                    on_failure=on_failure,
                    profile=try_name,
                    clock=clock,
                )
            _promote_try_profile(try_name, ssid, iface)
            ip = str(usable[0])
            rssi = read_station_rssi(iface)
            logger.info("Joined %s at %s", ssid, ip)
            _disarm_portal("station")
            _publish_station(
                station=f"ok {ip}",
                hotspot="station",
                portal="down: station",
                station_rssi=format_station_rssi(rssi),
            )
            _confirm_moved_card()
            joined = _join_result(
                ok=True,
                connected=True,
                ap_restored=False,
                error=None,
                ip=ip,
            )
            joined["rssi"] = rssi
            return joined
        if clock() >= deadline:
            kind = _failure_kind(ssid, snap, nm_text)
            if kind == "no_internet" and _sign_in_verdict() == "captive":
                kind = "captive_sign_in"
            return _fail_join(
                ssid=ssid,
                password=password,
                kind=kind,
                nm_text=nm_text,
                link_local=list(snap.get("link_local") or []),
                had_ap=had_ap,
                ap_ssid=ap_ssid,
                ap_passphrase=ap_passphrase,
                iface=iface,
                sleep=sleep,
                on_failure=on_failure,
                profile=try_name,
                clock=clock,
            )
        sleep(ADDRESS_POLL_S)


def _failure_kind(ssid: str, snap: dict[str, Any], nm_text: str) -> str:
    if snap.get("ssid") == ssid and snap.get("usable"):
        return "no_internet"
    if snap.get("ssid") == ssid:
        return "no_dhcp"
    low = (nm_text or "").lower()
    if "ip configuration" in low or "no available address" in low:
        return "no_dhcp"
    return _classify_connect_error(nm_text) or "no_association"


def _rename_profile(old: str, new: str) -> bool:
    rc, out, err = _nmcli("connection", "modify", old, "connection.id", new)
    if rc != 0:
        logger.warning("Could not rename %s to %s: %s", old, new, err or out)
    return rc == 0


def _promote_try_profile(try_name: str, ssid: str, iface: str = DEFAULT_WIFI_IFACE) -> None:
    """After a proven join, make the temporary profile the SSID's only one.

    Nothing is deleted until the new profile carries the SSID's name, so a
    failed step leaves the network saved (I3): older profiles for ``ssid``
    are first renamed out of the way (NetworkManager allows two profiles
    with one name, and a delete by that name would take both), the
    temporary profile is renamed to ``ssid``, and only then are the older
    ones deleted. If the rename fails, the older ones get their names back
    and the temporary profile stays saved under its own name.
    Renaming keeps the saved password; re-creating the profile would drop it.
    """
    older = [p["name"] for p in saved_wifi(iface) if p["ssid"] == ssid and p["name"] != try_name]
    parked: list[tuple[str, str]] = []
    for name in older:
        aside = f"{OLD_PROFILE_PREFIX}{secrets.token_hex(3)}"
        if not _rename_profile(name, aside):
            for original, moved in reversed(parked):
                _rename_profile(moved, original)
            return
        parked.append((name, aside))
    if not _rename_profile(try_name, ssid):
        for original, moved in reversed(parked):
            _rename_profile(moved, original)
        return
    for _original, moved in parked:
        _nmcli("connection", "delete", moved)


def _notify_failure(
    on_failure: Callable[[dict[str, Any]], None] | None, pending: dict[str, Any]
) -> None:
    if on_failure is None:
        return
    try:
        on_failure(dict(pending))
    except Exception:  # noqa: BLE001 — the hotspot still has to come back
        logger.exception("Join failure hook failed")


def _fail_join(
    *,
    ssid: str,
    password: str | None,
    kind: str,
    nm_text: str,
    link_local: list[str],
    had_ap: bool,
    ap_ssid: str | None,
    ap_passphrase: str | None,
    iface: str,
    sleep: Any,
    on_failure: Callable[[dict[str, Any]], None] | None,
    profile: str | None = None,
    clock: Any = time.monotonic,
) -> dict[str, Any]:
    """Record the reason, then raise the hotspot. The hook runs first so the
    setup page has the sentence before the phone can rejoin.

    Only ``profile`` (the temporary ``bs-try-`` profile) is deleted. The
    SSID's own profile, if one was proven earlier, is never deleted here.
    """
    message = _join_message(kind, link_local)
    short = _STATION_FAIL.get(kind, "could not join")
    logger.warning("Join %s failed (%s): %s", ssid, kind, nm_text or message)
    _remember_join_secret(password)
    # Drop the failed attempt's profile so NM does not keep retrying a bad
    # password and blocking the AP from coming back.
    if profile:
        _nmcli("connection", "delete", profile)
    pending = _join_result(
        ok=False,
        connected=False,
        ap_restored=False,
        error=_redact_secret(nm_text, password) or message,
        message=message,
        reason=kind,
    )
    _publish_station(station=f"fail: {short}", portal="down: joining")
    _notify_failure(on_failure, pending)
    restored = _restore_ap(
        had_ap, ap_ssid, ap_passphrase, iface, sleep, clock, secrets_to_hide=(password,)
    )
    pending["ap_restored"] = restored
    if restored:
        portal = wait_until_reachable(seconds=3.0, pause=sleep)
    else:
        _disarm_portal("hotspot down")
        portal = "down: hotspot down"
        # Immediate restore gave up. Kick the 1-minute guard so a previous
        # failed_at does not wait ten minutes, and keep retrying in this
        # process. A join that never had the hotspot leaves the guard alone.
        _retry_hotspot(had_ap, ap_ssid, ap_passphrase, iface, sleep, secrets_to_hide=(password,))
    _publish_station(
        station=f"fail: {short}",
        hotspot="up" if restored else "down",
        portal=portal,
    )
    return pending


def _confirm_moved_card() -> None:
    """A finished join is the reconfirm. A missing binding file is a no-op."""
    try:
        confirm_binding()
    except Exception:
        logger.exception("Could not record card reconfirm")


def _hold_site_wifi(iface: str) -> None:
    """Do not keep a site profile that belongs to the Pi this card left.

    Autoconnect is turned off and wlan0 is disconnected. The profiles stay,
    so the setup page can join one again. A virtual radio only drops its
    station; it must not call nmcli on the machine running the simulator.
    """
    if netsim.is_virtual():
        netsim.release_station()
        return
    for prof in saved_wifi(iface):
        _nmcli("connection", "modify", prof["name"], "connection.autoconnect", "no")
    if station_connected(iface):
        _nmcli("device", "disconnect", iface)


def ensure_reachable(
    ap_ssid: str,
    ap_passphrase: str | None = None,
    grace_s: float = AP_GRACE_S,
    iface: str = DEFAULT_WIFI_IFACE,
    sleep: Any = time.sleep,
    clock: Any = time.monotonic,
    radio_wait_s: float = RADIO_WAIT_S,
    ap_attempts: int = AP_ATTEMPTS,
) -> dict[str, Any]:
    """Boot-time rule: if a station link is up, keep it; otherwise raise the AP.

    Called by ``scripts/wqm1-ap-fallback.py`` from a oneshot unit. Never from
    the firmware's sampling loop, and never dependent on that process: a
    sensor that failed to initialise must not stop the setup hotspot.

    An unconfigured unit has no saved Wi-Fi profile, so there is nothing for
    the station grace period to wait for — waiting it out is how the hotspot
    was still down when ``wlan0`` itself was still down. The grace period
    stays for a unit that DOES have a saved network (a site whose AP is slow
    to answer). The radio is unblocked and ``wlan0`` is given ``radio_wait_s``
    to become usable before the hotspot command, and that command is retried:
    one hotspot activation against an interface that is still
    ``unavailable`` used to exit the oneshot for the rest of the boot.

    A card that moved off the Pi it was commissioned on, with a site
    profile still saved, does not take that station. Setup has to join
    again. See ``utils.cardmove``.
    """
    reconfirm = False
    try:
        reconfirm = wifi_reconfirm_required()
    except Exception:
        logger.exception("card move check failed")
    if reconfirm:
        logger.warning(
            "Card moved onto this Pi with a site network saved — "
            "not joining it until setup reconfirms"
        )
        _hold_site_wifi(iface)
    prepare_wifi_radio(iface)
    radio_deadline = clock() + radio_wait_s
    unusable_station = False

    def _take_station() -> dict[str, Any] | None:
        if reconfirm:
            return None
        snap = _station_ready(iface)
        if not snap:
            return None
        ip = str(snap["usable"][0])
        _disarm_portal("station")
        return {"ok": True, "mode": "station", "ap": False, "ip": ip}

    def _note_unusable() -> None:
        nonlocal unusable_station
        if station_connected(iface) and _station_ready(iface) is None:
            unusable_station = True

    while True:
        taken = _take_station()
        if taken:
            return taken
        _note_unusable()
        if iface_usable(iface) or clock() >= radio_deadline:
            break
        sleep(2)
    taken = _take_station()
    if taken:
        return taken
    _note_unusable()
    # None saved profiles → do not burn the grace period. A failure to list
    # profiles (nmcli missing or not up yet) also returns an empty list;
    # trying the AP is the point of this service, and the attempts below
    # still back off.
    # Ask for the saved profiles until NetworkManager answers. A failed
    # listing used to read as "nothing saved", so a slow NetworkManager at
    # boot skipped the grace entirely and the unit sat on its hotspot with
    # the site network saved and never tried.
    profiles: list[dict[str, str]] = []
    if not reconfirm:
        for i in range(SAVED_LIST_RETRIES):
            listed = _list_saved_wifi(iface)
            if listed is not None:
                profiles = listed
                break
            if i + 1 < SAVED_LIST_RETRIES:
                sleep(SAVED_LIST_RETRY_S)
    grace = grace_s if profiles else 0.0
    started = clock()
    last_error = ""
    while clock() - started < grace:
        taken = _take_station()
        if taken:
            return taken
        _note_unusable()
        if not station_connected(iface):
            # Drive it: a fresh scan, then bring each saved profile up. Waiting
            # for NetworkManager's own autoconnect was the passive half of the
            # field failure.
            for prof in profiles:
                # Each attempt can block 6 s + JOIN_TIMEOUT_S. One that would
                # end past the grace deadline is not started, so the oneshot
                # stays inside bluesignal-ap-fallback.service's
                # TimeoutStartSec and still raises the hotspot.
                if clock() - started + 6.0 + JOIN_TIMEOUT_S > grace:
                    break
                wait_for_ssid(prof["ssid"], iface, sleep=sleep, clock=clock, wait_s=6.0)
                rc, out, err = _nmcli(
                    "connection", "up", prof["name"], "ifname", iface, timeout=float(JOIN_TIMEOUT_S)
                )
                if rc == 0:
                    last_error = ""
                    break
                last_error = (err or out or f"nmcli rc {rc}").strip()
                logger.warning("Saved network %s did not come up: %s", prof["ssid"], last_error)
        # Give DHCP a moment before the next attempt.
        for _ in range(5):
            taken = _take_station()
            if taken:
                return taken
            if clock() - started >= grace:
                break
            sleep(3)
    # A station that associated and never got a lease still owns wlan0.
    # Release it so the hotspot command is not refused.
    if station_connected(iface) and _station_ready(iface) is None:
        unusable_station = True
        logger.warning(
            "Station on %s has no usable IPv4 — releasing it to raise the setup AP",
            iface,
        )
        _nmcli("device", "disconnect", iface)
    last: dict[str, Any] = {}
    attempts = max(1, ap_attempts)
    for attempt in range(attempts):
        taken = _take_station()
        if taken:
            return taken
        if not iface_usable(iface):
            prepare_wifi_radio(iface)
        last = start_ap(ap_ssid, ap_passphrase, iface)
        if last.get("ok"):
            break
        if attempt + 1 < attempts:
            logger.warning(
                "Setup AP attempt %d/%d failed (%s) — retrying",
                attempt + 1,
                attempts,
                last.get("error"),
            )
            sleep(2)
    ok = bool(last.get("ok"))
    result: dict[str, Any] = {"ok": ok, "mode": "ap", "ap": ok, "detail": last}
    if unusable_station:
        result["station_failure"] = "no address"
    elif last_error:
        # Written to wqm1-status.txt, which is how a pulled card is read.
        kind = _classify_connect_error(last_error) or "no_association"
        result["station_failure"] = _STATION_FAIL.get(kind, "could not join")
    return result


# While the setup hotspot is up and nobody is on it, a saved site network is
# tried again on this cadence (bluesignal-wifi-retry.timer). Power comes back
# after an outage and the Pi boots faster than the router; without a retry the
# unit sat on its hotspot until someone power-cycled it.
RETRY_STATION_WAIT_S = 40.0
# bluesignal-wifi-retry.service is killed at TimeoutStartSec=210. The retry
# starts no saved profile that could run past this, which leaves time to
# bring the hotspot back.
RETRY_BUDGET_S = 110.0
_RETRY_SSID_WAIT_S = 8.0


def ap_clients(iface: str = DEFAULT_WIFI_IFACE) -> int | None:
    """Phones associated to the setup hotspot right now, or None if unknown."""
    rc, out, _ = _run(["iw", "dev", iface, "station", "dump"], timeout=5)
    if rc != 0:
        return None
    return sum(1 for line in out.splitlines() if line.startswith("Station "))


def retry_saved_station(
    ap_ssid: str,
    ap_passphrase: str | None = None,
    iface: str = DEFAULT_WIFI_IFACE,
    sleep: Any = time.sleep,
    clock: Any = time.monotonic,
    wait_s: float = RETRY_STATION_WAIT_S,
) -> dict[str, Any]:
    """Try the saved site network again from the hotspot. Never strands anyone.

    Does nothing unless the hotspot is up, NO phone is associated to it (an
    installer mid-setup is never cut off), and a site network is saved. On
    failure the hotspot comes back with the same name.
    """
    if netsim.is_virtual():
        return {"skipped": "virtual radio"}
    # wifi_change imports this module; the reverse call is only this skip.
    from utils.wifi_change import session_holds_ap

    if session_holds_ap():
        return {"skipped": "wifi_setup session"}
    with wifi_radio_lock(blocking=False) as held:
        if not held:
            return {"skipped": "wlan0 in use"}
        return _retry_saved_station_locked(ap_ssid, ap_passphrase, iface, sleep, clock, wait_s)


def _retry_saved_station_locked(
    ap_ssid: str,
    ap_passphrase: str | None,
    iface: str,
    sleep: Any,
    clock: Any,
    wait_s: float,
) -> dict[str, Any]:
    if not ap_active(iface):
        return {"skipped": "hotspot not up"}
    clients = ap_clients(iface)
    if clients is None:
        return {"skipped": "could not read hotspot clients"}
    if clients > 0:
        return {"skipped": "a phone is on the hotspot"}
    profiles = _list_saved_wifi(iface) or []
    if not profiles:
        return {"skipped": "no saved network"}
    # A card that moved onto another Pi holds its saved site network until
    # setup confirms it (see ensure_reachable). The retry must hold it too,
    # or the unit joins the previous site's Wi-Fi six minutes after boot.
    try:
        if wifi_reconfirm_required():
            return {"skipped": "card moved; setup must confirm the site network"}
    except Exception:
        logger.exception("card move check failed")
        return {"skipped": "card move check failed"}
    # Count again just before the hotspot goes down: a phone may have joined
    # while the saved profiles were being listed.
    clients = ap_clients(iface)
    if clients is None:
        return {"skipped": "could not read hotspot clients"}
    if clients > 0:
        return {"skipped": "a phone is on the hotspot"}
    joined: dict[str, Any] | None = None
    last_error = ""
    restored = False
    failure = "could not join"
    try:
        # Inside the try: a SIGTERM or an error from here on must still
        # bring the hotspot back.
        stop_ap(iface)
        _disarm_portal("joining")
        joined, last_error = _retry_profiles(profiles, iface, sleep, clock, wait_s)
    finally:
        # Also on an exception: the hotspot is down from here on, and the
        # timer's next run skips a unit whose hotspot is not up. SIGTERM is
        # held until the hotspot is back, so systemd's stop cannot cut the
        # restore short; the held signal is delivered right after.
        if joined is None:
            with _sigterm_held():
                if station_connected(iface):
                    _nmcli("device", "disconnect", iface)
                restored = _restore_ap(True, ap_ssid, ap_passphrase, iface, sleep, clock)
                kind = (
                    "no_dhcp"
                    if last_error == "no address"
                    else (_classify_connect_error(last_error) or "no_association")
                )
                failure = _STATION_FAIL.get(kind, "could not join")
                _publish_station(
                    station=f"fail: {failure}",
                    hotspot="up" if restored else "down",
                    portal="up (80)" if restored else "down: hotspot down",
                )
    if joined is not None:
        return joined
    return {"ok": restored, "mode": "ap", "ap": restored, "station_failure": failure}


# bluesignal-hotspot-guard.timer runs guard_hotspot about once a minute. A
# unit on neither its site Wi-Fi nor its own hotspot cannot be reached by
# anyone; before the guard, a failed restore left it that way until a power
# cycle (the 5-minute retry only runs while the hotspot is up).
GUARD_STATE = Path("/run/bluesignal/hotspot-guard.json")
# A unit with a site network saved gets this long to get back onto it by
# itself (a router rebooting) before the hotspot is raised. A unit with none
# saved gets the hotspot on the first run that finds it on neither.
GUARD_SAVED_GRACE_S = 300.0
# A raise that failed is not tried again for this long. A radio that will not
# take the hotspot would otherwise be worked for most of every minute, and the
# card written each time.
GUARD_RETRY_AFTER_FAIL_S = 600.0
# Units that drive wlan0 without the radio lock. The guard waits for them.
_GUARD_WAIT_FOR_UNITS = ("bluesignal-ap-fallback.service",)


def guard_state_path() -> Path:
    env = os.environ.get("WQM1_HOTSPOT_GUARD_STATE")
    return Path(env) if env else GUARD_STATE


def _read_guard() -> dict[str, float]:
    """``since`` (first run that found neither network) and ``failed_at``."""
    try:
        raw = json.loads(guard_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out: dict[str, float] = {}
    if isinstance(raw, dict):
        for key in ("since", "failed_at"):
            try:
                out[key] = float(raw[key])
            except (KeyError, TypeError, ValueError):
                continue
    return out


def _write_guard(state: dict[str, float]) -> None:
    path = guard_state_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, json.dumps(state))
    except OSError as e:
        logger.debug("guard state write failed: %s", e)


def _clear_guard() -> None:
    with contextlib.suppress(OSError):
        guard_state_path().unlink()


def _unit_busy(unit: str) -> bool:
    rc, out, _ = _systemctl("is-active", unit, timeout=5)
    del rc  # is-active exits non-zero for every state but "active"
    return (out or "").strip() in ("activating", "deactivating", "reloading")


def guard_hotspot(
    ap_ssid: str,
    ap_passphrase: str | None = None,
    iface: str = DEFAULT_WIFI_IFACE,
    sleep: Any = time.sleep,
    clock: Any = time.monotonic,
) -> dict[str, Any]:
    """Raise the setup hotspot on a unit that is on neither network.

    Skips while a join or the saved-network retry holds the radio, while the
    boot fallback is still running, when the hotspot is up, and when the
    unit is on its site Wi-Fi with an address. The first run that finds it
    on neither records the time under /run; a unit with a site network saved
    then waits ``GUARD_SAVED_GRACE_S`` from that time, and one with none
    saved gets the hotspot straight away. The restore is ``_restore_ap``, so
    a radio that will not take the hotspot leaves its reason on the card.
    """
    if netsim.is_virtual():
        return {"skipped": "virtual radio"}
    for unit in _GUARD_WAIT_FOR_UNITS:
        if _unit_busy(unit):
            return {"skipped": f"{unit} running"}
    with wifi_radio_lock(blocking=False) as held:
        if not held:
            return {"skipped": "wlan0 in use"}
        return _guard_hotspot_locked(ap_ssid, ap_passphrase, iface, sleep, clock)


def _guard_hotspot_locked(
    ap_ssid: str,
    ap_passphrase: str | None,
    iface: str,
    sleep: Any,
    clock: Any,
) -> dict[str, Any]:
    if ap_active(iface):
        _clear_guard()
        if read_portal_mode() != "up":
            # BlueSignal Setup is on the air, so the page must answer. Its mode
            # file can go missing (an older unit file let a firmware restart
            # delete /run/bluesignal), and the page reads that as "down".
            logger.warning("Setup hotspot is up but the page was not armed; arming it")
            _arm_portal()
            return {"skipped": "hotspot up", "rearmed": True}
        return {"skipped": "hotspot up"}
    if _station_ready(iface):
        _clear_guard()
        return {"skipped": "on the site network"}
    if iface_state(iface) is None:
        return {"skipped": f"no {iface}"}
    now = clock()
    state = _read_guard()
    since = state.get("since")
    if since is None or since > now:
        since = now
        state = {"since": since}
        _write_guard(state)
    failed_at = state.get("failed_at")
    if failed_at is not None and failed_at <= now < failed_at + GUARD_RETRY_AFTER_FAIL_S:
        return {
            "skipped": "the last raise failed",
            "retry_in_s": round(failed_at + GUARD_RETRY_AFTER_FAIL_S - now),
        }
    profiles = _list_saved_wifi(iface)
    if profiles is None:
        return {"skipped": "NetworkManager not answering"}
    held_for_setup = False
    if profiles:
        try:
            held_for_setup = wifi_reconfirm_required()
        except Exception:
            logger.exception("card move check failed")
    grace = GUARD_SAVED_GRACE_S if profiles and not held_for_setup else 0.0
    waited = now - since
    if waited < grace:
        return {"skipped": "waiting for the saved network", "waited_s": round(waited)}
    logger.warning(
        "On neither the site Wi-Fi nor the setup hotspot for %.0f s — raising %s",
        waited,
        ap_ssid,
    )
    if not iface_usable(iface):
        prepare_wifi_radio(iface)
    restored = _restore_ap(True, ap_ssid, ap_passphrase, iface, sleep, clock)
    if restored:
        _clear_guard()
    else:
        _write_guard({"since": since, "failed_at": clock()})
    _publish_station(
        hotspot="up" if restored else "down",
        portal="up (80)" if restored else "down: hotspot down",
    )
    return {"ok": restored, "raised": restored, "waited_s": round(waited)}


@contextlib.contextmanager
def _sigterm_held() -> Any:
    """Hold SIGTERM for the block, then deliver it.

    The handler is swapped rather than the signal masked: a mask covers one
    thread, and a process-directed signal can land on another. Python runs
    signal handlers on the main thread only, so off it this does nothing.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = signal.getsignal(signal.SIGTERM)
    if previous is None:
        # Installed from C: Python cannot put it back, so leave it alone.
        yield
        return
    held: list[tuple[int, Any]] = []
    signal.signal(signal.SIGTERM, lambda signum, frame: held.append((signum, frame)))
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)
        if held:
            if callable(previous):
                previous(*held[0])
            elif previous == signal.SIG_DFL:
                os.kill(os.getpid(), signal.SIGTERM)


def _retry_profiles(
    profiles: list[dict[str, str]],
    iface: str,
    sleep: Any,
    clock: Any,
    wait_s: float,
) -> tuple[dict[str, Any] | None, str]:
    """Bring each saved profile up in turn, inside ``RETRY_BUDGET_S``.
    Returns the station result on a join, else None and the last error."""
    started = clock()
    per_profile = _RETRY_SSID_WAIT_S + JOIN_TIMEOUT_S + wait_s
    last_error = ""
    for i, prof in enumerate(profiles):
        # The first profile is always tried; a later one only if it fits.
        if i and clock() - started + per_profile > RETRY_BUDGET_S:
            break
        wait_for_ssid(prof["ssid"], iface, sleep=sleep, clock=clock, wait_s=_RETRY_SSID_WAIT_S)
        rc, out, err = _nmcli(
            "connection", "up", prof["name"], "ifname", iface, timeout=float(JOIN_TIMEOUT_S)
        )
        if rc != 0:
            last_error = (err or out or f"nmcli rc {rc}").strip()
            continue
        deadline = clock() + wait_s
        while True:
            snap = _station_ready(iface)
            if snap:
                ip = str(snap["usable"][0])
                _disarm_portal("station")
                _publish_station(
                    station=f"ok {ip}",
                    hotspot="station",
                    portal="down: station",
                    station_rssi=format_station_rssi(read_station_rssi(iface)),
                )
                logger.info("Saved network %s joined on retry at %s", prof["ssid"], ip)
                return {"ok": True, "mode": "station", "ip": ip}, ""
            if clock() >= deadline:
                last_error = "no address"
                break
            sleep(ADDRESS_POLL_S)
    return None, last_error


def saved_wifi(iface: str = DEFAULT_WIFI_IFACE) -> list[dict[str, str]]:
    """Saved Wi-Fi profiles as ``[{"name", "ssid"}]``, excluding the setup AP.
    The profile NAME and the network's SSID usually match (``nmcli device
    wifi connect`` names the profile after the SSID) but need not — a profile
    written into the golden image by hand can be called anything — so both
    are read."""
    listed = _list_saved_wifi(iface)
    return listed if listed is not None else []


def _list_saved_wifi(iface: str = DEFAULT_WIFI_IFACE) -> list[dict[str, str]] | None:
    """``saved_wifi``, but None when NetworkManager did not answer — which
    is not the same as "nothing saved"."""
    if netsim.is_virtual():
        return [{"name": s, "ssid": s} for s in netsim.saved_wifi()]
    rc, out, _ = _nmcli("-t", "-f", "NAME,TYPE", "connection", "show")
    if rc != 0:
        return None
    found: list[dict[str, str]] = []
    for line in out.splitlines():
        # nmcli -t escapes a ':' inside a field as '\:'; split on the last one.
        name, sep, ctype = line.rpartition(":")
        if not sep:
            continue
        name = name.replace("\\:", ":")
        if ctype != "802-11-wireless" or name == AP_CONNECTION_NAME:
            continue
        rc2, ssid, _ = _nmcli("-g", "802-11-wireless.ssid", "connection", "show", name)
        found.append({"name": name, "ssid": ssid if rc2 == 0 and ssid else name})
    return found


def forget_saved_wifi(keep: str | None, iface: str = DEFAULT_WIFI_IFACE) -> dict[str, Any]:
    """Delete every saved Wi-Fi profile whose SSID is not ``keep``.

    Called when setup finishes. ``keep`` is the network the unit is using now
    (the customer's), or None on an LTE or no-network site, where nothing is
    kept. Never touches the setup AP's profile — the AP fallback must still be
    able to raise it. Returns ``{"ok", "forgotten": [ssid…], "kept": ssid|None}``.
    """
    forgotten: list[str] = []
    failed: list[str] = []
    for prof in saved_wifi(iface):
        if keep and prof["ssid"] == keep:
            continue
        if netsim.is_virtual():
            ok = netsim.forget_wifi(prof["ssid"])
        else:
            rc, _, _ = _nmcli("connection", "delete", prof["name"])
            ok = rc == 0
        (forgotten if ok else failed).append(prof["ssid"])
    if forgotten:
        logger.info("Forgot saved Wi-Fi: %s (kept %s)", ", ".join(forgotten), keep or "none")
    if failed:
        logger.warning("Could not forget saved Wi-Fi: %s", ", ".join(failed))
    return {"ok": not failed, "forgotten": forgotten, "failed": failed, "kept": keep}


def _arm_portal() -> None:
    arm_portal()


def _disarm_portal(reason: str) -> None:
    disarm_portal(reason)


def _portal_after_join(result: dict[str, Any]) -> None:
    """A joined station closes port 80. A restored AP opens it again."""
    if result.get("connected"):
        _disarm_portal("station")
    elif result.get("ap_restored"):
        _arm_portal()
    else:
        _disarm_portal("hotspot down")


def _captive_rule(port: int, iface: str) -> list[str]:
    return [
        "-t",
        "nat",
        "PREROUTING",
        "-i",
        iface,
        "-s",
        AP_NETWORK,
        "-d",
        AP_ADDRESS,
        "-p",
        "tcp",
        "--dport",
        "80",
        "-j",
        "REDIRECT",
        "--to-ports",
        str(int(port)),
    ]


def remove_captive_redirect(port: int = 8080, iface: str = DEFAULT_WIFI_IFACE) -> dict[str, Any]:
    """Delete the legacy port-80 NAT redirect if it is installed.

    Idempotent. The portal listens on 192.168.4.1:80 itself; a REDIRECT to
    the Service Window port steals those packets and the phone is sent to
    ``:8080``. Missing iptables means there is no rule to delete.
    """
    if netsim.is_virtual():
        return {"ok": True, "virtual": True}
    rule = _captive_rule(port, iface)
    table, chain, match = rule[:2], rule[2], rule[3:]
    rc, _, err = _run(["iptables", *table, "-C", chain, *match])
    if rc == 127:
        return {"ok": True, "skipped": err or "iptables not found"}
    if rc != 0:
        return {"ok": True, "absent": True}
    rc, out, err = _run(["iptables", *table, "-D", chain, *match])
    if rc != 0:
        logger.warning("Captive NAT rule not removed: %s", err or out or f"rc {rc}")
        return {"ok": False, "error": err or out or f"iptables rc {rc}"}
    logger.info("Removed legacy captive NAT redirect to port %s", port)
    return {"ok": True, "removed": True}


def remove_legacy_captive_nat(port: int = 8080, iface: str = DEFAULT_WIFI_IFACE) -> dict[str, Any]:
    """Delete the NAT redirect for ``port`` and for the old default 8080."""
    ports = [port] if int(port) == 8080 else [int(port), 8080]
    results = [remove_captive_redirect(p, iface) for p in ports]
    failed = [r for r in results if not r.get("ok")]
    if failed:
        return failed[0]
    return {"ok": True, "results": results}


def ensure_captive_redirect(port: int = 8080, iface: str = DEFAULT_WIFI_IFACE) -> dict[str, Any]:
    """Used to install the NAT redirect. It now removes it.

    Callers from before the port-80 listener still invoke this at boot.
    Adding the rule back would hide the listener from the phone.
    """
    return remove_captive_redirect(port, iface)
