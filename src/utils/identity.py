"""
Device Identity

Three sources, one precedence, applied identically to the device id and the
LoRaWAN DevEUI:

1. **Provisioned** — ``bluesignal-identity.json`` on the FAT boot partition,
   written at the bench by the factory script (marketplace
   ``scripts/commission-device.cjs --label``). This is the printed label,
   ``WQM-10001``, and it is the DURABLE identity: a warranty Pi swap moves the
   card, and the unit keeps its id, its history and its credit evidence. The
   DevEUI lives here too, because the SX1262 is on the WQM-1 HAT, not on the
   Pi — deriving it from the Pi CPU serial tied the radio's identity to the one
   component a swap replaces.
2. **SD-card override** — ``wqm1-unit-id.txt`` on the card (persistent state
   directory, else the FAT boot partition). A valid ``BS-WQM1-`` + 12 hex id
   lets one bench Pi host several cards as distinct Cloud units at once.
   Field units never carry this file, so they stay tied to the Pi serial.
3. **Derived** — the Raspberry Pi hardware serial, exactly as every unit in the
   field before the label existed. No file means no change: ``BS-WQM1-`` + the
   last 12 hex of ``/proc/cpuinfo`` Serial, DevEUI = OUI prefix + last 8 hex.

Where the derived serial comes from, in order:

- ``Serial`` in ``/proc/cpuinfo`` — the Raspberry Pi. Every unit in the field
  reads this line, so it stays first and its result is unchanged.
- ``/proc/device-tree/serial-number`` — set by U-Boot from the SoC's fused ID
  on Allwinner boards (the Orange Pi Zero 3W), whose arm64 kernel prints no
  ``Serial`` line in cpuinfo.
- The Allwinner SID eFuse exported by the nvmem driver.

A malformed file is logged and IGNORED, never partially applied — a unit with
a bad card boots as the Pi it is rather than as half a label.

The Pi serial is still read and reported (``hardware_identity()`` → heartbeat
``piSerial``/``derivedId``) so support can find a unit by either name.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import secrets
from pathlib import Path
from typing import Any

logger = logging.getLogger("wqm1.identity")

_PROC_CPUINFO = "/proc/cpuinfo"
_DT_SERIAL_NUMBER = "/proc/device-tree/serial-number"
_SUNXI_SID = "/sys/bus/nvmem/devices/sunxi-sid0/nvmem"

# BlueSignal OUI prefix for the DERIVED LoRaWAN DevEUI. Only used when no
# provisioned DevEUI exists. New units get theirs assigned at the bench from
# the namespace chosen in the commissioning plan (PR 0); this prefix is kept
# for the units already registered under it.
_OUI_PREFIX = "0018B200"

# TTN application EUI — replace with your own allocation
APP_EUI = bytes.fromhex("0000000000000000")  # Replace with your TTN AppEUI

# Where the factory script's file lands. /boot/firmware is the Bookworm mount
# point, /boot the Bullseye one — the same dual path setup.sh uses for
# config.txt. The FAT partition is the point: writable from any laptop with a
# card reader, so ten cards can be provisioned without ten booted Pis.
PROVISIONED_IDENTITY_PATHS: tuple[str, ...] = (
    "/boot/firmware/bluesignal-identity.json",
    "/boot/bluesignal-identity.json",
)

# Bench Unit ID override. Persistent state on the card wins; a boot-partition
# file is for dropping an id onto a freshly flashed card before first boot.
# Bookworm mounts the FAT partition at /boot/firmware, Bullseye at /boot.
UNIT_ID_OVERRIDE_NAME = "wqm1-unit-id.txt"
DEFAULT_BOOT_UNIT_ID_OVERRIDE_PATHS: tuple[str, ...] = (
    "/boot/firmware/wqm1-unit-id.txt",
    "/boot/wqm1-unit-id.txt",
)
BOOT_UNIT_ID_OVERRIDE_PATHS: tuple[str, ...] = DEFAULT_BOOT_UNIT_ID_OVERRIDE_PATHS
DERIVED_ID_RE = re.compile(r"^BS-WQM1-([0-9a-f]{12})$")

# A process may point at a different file (the fleet simulator runs N units
# on one host, each with its own identity). This is a PATH, not an override
# of the precedence: whatever file it names is validated like the real one.
IDENTITY_FILE_ENV = "BLUESIGNAL_IDENTITY_FILE"

# The printed label: WQM- plus exactly five digits, uppercase. This regex is
# mirrored byte for byte by WQM1_LABEL_RE in marketplace
# functions/v2/deviceSerial.js — change both or neither.
LABEL_RE = re.compile(r"^WQM-\d{5}$")

# Reserved for virtual units only. It is neither ``WQM-`` nor ``BS-WQM1-`` so
# a simulated record can never be mistaken for a real one, the marketplace's
# canonicaliser passes it through untouched, and a stray one is greppable.
SIM_SERIAL_PREFIX = "SIM-WQM1-"
SIM_SERIAL_RE = re.compile(r"^SIM-WQM1-\d{5}$")

_DEV_EUI_RE = re.compile(r"^[0-9a-fA-F]{16}$")
_PI_SERIAL_RE = re.compile(r"^[0-9a-f]{16}$")

# The non-Pi fallback serial. Every non-Pi host reports it, which is why a
# fleet of virtual units MUST carry provisioned identities — without them
# they would all be BS-WQM1-000000000000.
FALLBACK_PI_SERIAL = "0000000000000000"


def _normalise(serial: str) -> str:
    """Lower-case hex, last 16 digits, zero-padded on the left."""
    hexdigits = "".join(c for c in serial.strip().lower() if c in "0123456789abcdef")
    if not hexdigits:
        return ""
    return hexdigits[-16:].zfill(16)


def _serial_from_cpuinfo() -> str:
    with open(_PROC_CPUINFO) as f:
        for line in f:
            if line.startswith("Serial"):
                return _normalise(line.split(":")[-1])
    return ""


def _serial_from_device_tree() -> str:
    with open(_DT_SERIAL_NUMBER, "rb") as f:
        raw = f.read(64)
    return _normalise(raw.replace(b"\x00", b"").decode("ascii", errors="ignore"))


def _serial_from_sunxi_sid() -> str:
    with open(_SUNXI_SID, "rb") as f:
        raw = f.read(16)
    # The SID is a 128-bit fused chip id; its first 8 bytes are unique per
    # die, which is what the 16-hex-digit identity needs.
    return _normalise(raw[:8].hex()) if len(raw) >= 8 else ""


def get_pi_serial() -> str:
    """
    Read the host board's hardware serial.

    Returns:
        16-character hex string (e.g. "10000000abcdef01"), or
        ``FALLBACK_PI_SERIAL`` on a host with no readable serial.
    """
    for source, reader in (
        ("/proc/cpuinfo", _serial_from_cpuinfo),
        ("device-tree serial-number", _serial_from_device_tree),
        ("sunxi SID", _serial_from_sunxi_sid),
    ):
        try:
            serial = reader()
        except Exception as e:  # noqa: BLE001 — try the next source
            logger.debug("No serial from %s: %s", source, e)
            continue
        if serial and set(serial) != {"0"}:
            if source != "/proc/cpuinfo":
                logger.info("Host serial read from %s", source)
            return serial

    logger.warning("Could not read a hardware serial from any source")
    # Fallback for hosts with no readable serial (development/testing)
    return FALLBACK_PI_SERIAL


#: The honest name for what this reads on a non-Pi host.
get_host_serial = get_pi_serial


def is_label_serial(serial: str) -> bool:
    """True for a printed-label id (WQM-NNNNN)."""
    return bool(LABEL_RE.match(serial))


def is_simulated_serial(serial: str) -> bool:
    """True for a virtual unit's id (SIM-WQM1-NNNNN)."""
    return bool(SIM_SERIAL_RE.match(serial))


def _identity_paths() -> tuple[str, ...]:
    override = os.environ.get(IDENTITY_FILE_ENV)
    if override:
        return (override,)
    return PROVISIONED_IDENTITY_PATHS


def read_provisioned_identity(paths: tuple[str, ...] | None = None) -> dict[str, Any] | None:
    """Read and validate the factory-written identity file.

    Returns the validated dict (``serial`` uppercased, ``dev_eui`` uppercased
    when present, every other key passed through) or ``None`` when no file
    exists or the file is malformed. Malformed is logged at WARNING once per
    call and the caller falls back to the derived identity — it never gets a
    half-applied label.
    """
    for raw_path in paths or _identity_paths():
        path = Path(raw_path)
        try:
            if not path.is_file():
                continue
            data = json.loads(path.read_text())
        except (OSError, ValueError) as e:
            logger.warning("Provisioned identity at %s unreadable — ignoring: %s", path, e)
            return None

        if not isinstance(data, dict):
            logger.warning("Provisioned identity at %s is not an object — ignoring", path)
            return None
        serial = data.get("serial")
        if not isinstance(serial, str):
            logger.warning("Provisioned identity at %s has no serial — ignoring", path)
            return None
        serial = serial.strip().upper()
        if not (is_label_serial(serial) or is_simulated_serial(serial)):
            logger.warning(
                "Provisioned identity at %s carries serial %r, which is neither a "
                "WQM-NNNNN label nor a SIM-WQM1-NNNNN virtual id — ignoring",
                path,
                serial,
            )
            return None
        dev_eui = data.get("dev_eui")
        if dev_eui is not None:
            if not isinstance(dev_eui, str) or not _DEV_EUI_RE.match(dev_eui.strip()):
                logger.warning(
                    "Provisioned identity at %s has a malformed dev_eui — ignoring the file "
                    "so the id and the DevEUI never disagree about which source they came from",
                    path,
                )
                return None
            dev_eui = dev_eui.strip().upper()

        out = dict(data)
        out["serial"] = serial
        if dev_eui is not None:
            out["dev_eui"] = dev_eui
        out["_path"] = str(path)
        return out
    return None


def get_derived_id(serial: str | None = None) -> str:
    """
    The Pi-derived BlueSignal device ID, regardless of any provisioned file.

    Format: BS-WQM1-{last 12 hex chars of Pi serial}
    """
    if serial is None:
        serial = get_pi_serial()
    suffix = serial[-12:].lower()
    return f"BS-WQM1-{suffix}"


def get_derived_dev_eui(serial: str | None = None) -> bytes:
    """The Pi-derived DevEUI: 0018B200{last 8 hex chars of Pi serial}."""
    if serial is None:
        serial = get_pi_serial()
    suffix = serial[-8:].lower()
    return bytes.fromhex(f"{_OUI_PREFIX}{suffix}")


def parse_unit_id(text: str | None) -> str | None:
    """Normalize a Unit ID override to ``BS-WQM1-[0-9a-f]{12}``, or None."""
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if not stripped:
        return None
    line = stripped.splitlines()[0].split("#", 1)[0].strip()
    match = re.fullmatch(r"BS-WQM1-([0-9a-f]{12})", line, flags=re.IGNORECASE)
    if not match:
        return None
    return f"BS-WQM1-{match.group(1).lower()}"


def persistent_unit_id_override_path() -> Path:
    """``wqm1-unit-id.txt`` in the card's persistent state directory.

    ``utils.device_keys`` imports this module, so the state-dir helper is
    imported here only when a caller needs the path.
    """
    from utils.device_keys import state_dir

    return state_dir() / UNIT_ID_OVERRIDE_NAME


def _read_override_file(path: Path) -> str | None:
    try:
        if not path.is_file():
            return None
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        logger.warning("Unit ID override at %s unreadable — ignoring: %s", path, e)
        return None
    parsed = parse_unit_id(text)
    if parsed is None:
        logger.warning(
            "Unit ID override at %s is not BS-WQM1- plus 12 hex digits — ignoring",
            path,
        )
    return parsed


def read_unit_id_override() -> str | None:
    """Valid SD-card override, or None. Persistent file beats a boot file."""
    found = _read_override_file(persistent_unit_id_override_path())
    if found:
        return found
    for raw in BOOT_UNIT_ID_OVERRIDE_PATHS:
        found = _read_override_file(Path(raw))
        if found:
            return found
    return None


def write_unit_id_override(device_id: str) -> str:
    """Persist a validated override on the SD card. Returns the normalized id."""
    parsed = parse_unit_id(device_id)
    if parsed is None:
        raise ValueError("unit id override must be BS-WQM1- plus 12 hex digits")
    from utils.atomic import atomic_write_text

    atomic_write_text(persistent_unit_id_override_path(), parsed + "\n", mode=0o644)
    return parsed


def clear_unit_id_override() -> None:
    """Remove persistent and boot-partition override files when present."""
    path = persistent_unit_id_override_path()
    with contextlib.suppress(OSError):
        path.unlink()
    with contextlib.suppress(OSError):
        path.with_name(path.name + ".tmp").unlink()
    for raw in BOOT_UNIT_ID_OVERRIDE_PATHS:
        boot = Path(raw)
        with contextlib.suppress(OSError):
            boot.unlink()
        with contextlib.suppress(OSError):
            boot.with_name(boot.name + ".tmp").unlink()


def generate_bench_unit_id() -> str:
    """A fresh ``BS-WQM1-<12-hex>`` that is not this Pi's derived id."""
    hardware = get_derived_id()
    for _ in range(8):
        candidate = f"BS-WQM1-{secrets.token_hex(6)}"
        if candidate != hardware:
            return candidate
    raise RuntimeError("could not generate a bench Unit ID")


def unit_id_override_is_active() -> bool:
    """True when the effective Unit ID is the SD-card override."""
    return read_provisioned_identity() is None and read_unit_id_override() is not None


def _dev_eui_from_derived_id(device_id: str) -> bytes:
    match = DERIVED_ID_RE.match(device_id)
    if not match:
        return get_derived_dev_eui()
    return bytes.fromhex(f"{_OUI_PREFIX}{match.group(1)[-8:]}")


def _clear_cloud_dev_eui_file() -> None:
    """Drop a Cloud-assigned DevEUI sidecar so a new bench id starts clean."""
    try:
        from cloud.lorawan_provision import clear_cloud_dev_eui

        clear_cloud_dev_eui()
        return
    except Exception:  # noqa: BLE001 — tests and early import may lack cloud
        set_runtime_dev_eui(None)
    try:
        from cloud.lorawan_provision import CLOUD_DEV_EUI_NAME as eui_name
    except Exception:  # noqa: BLE001
        eui_name = "lorawan-dev-eui"
    from utils.device_keys import state_dir

    path = state_dir() / eui_name
    with contextlib.suppress(OSError):
        path.unlink()
    with contextlib.suppress(OSError):
        path.with_name(path.name + ".tmp").unlink()


def apply_new_bench_unit_id() -> dict[str, Any]:
    """Generate, persist, and rotate identity for a new bench Unit ID."""
    if read_provisioned_identity() is not None:
        view = identity_view()
        view["ok"] = False
        view["error"] = "provisioned"
        return view
    write_unit_id_override(generate_bench_unit_id())
    from utils.device_keys import rotate_identity_key

    rotate_identity_key()
    _clear_cloud_dev_eui_file()
    return identity_view()


def reset_unit_id_to_hardware() -> dict[str, Any]:
    """Clear the SD-card override and restore the Pi hardware serial identity."""
    if read_provisioned_identity() is not None:
        view = identity_view()
        view["ok"] = False
        view["error"] = "provisioned"
        return view
    had = read_unit_id_override() is not None
    clear_unit_id_override()
    if had:
        from utils.device_keys import rotate_identity_key

        rotate_identity_key()
        _clear_cloud_dev_eui_file()
    return identity_view()


def identity_view() -> dict[str, Any]:
    """Unit ID, DevEUI, setup SSID, and Cloud link from the effective identity."""
    device_id = get_device_id()
    return {
        "ok": True,
        "device_id": device_id,
        "dev_eui": get_dev_eui_hex(),
        "ap_ssid": ap_name(device_id),
        "cloud_claim_url": cloud_claim_url(device_id),
        "hostname": host_name(device_id),
        "override": unit_id_override_is_active(),
        "identity_source": identity_source(),
        "hardware_id": get_derived_id(),
    }


def get_device_id(serial: str | None = None) -> str:
    """
    The device's identity: provisioned label if a valid file exists, else
    an SD-card override, else the Pi-derived id.

    Args:
        serial: an explicit Pi serial. When given, the derived form of THAT
            serial is returned and no file is consulted (the callers that pass
            one are computing a derived id on purpose).
    """
    if serial is not None:
        return get_derived_id(serial)
    provisioned = read_provisioned_identity()
    if provisioned is not None:
        return str(provisioned["serial"])
    override = read_unit_id_override()
    if override is not None:
        return override
    return get_derived_id()


# Cloud-assigned DevEUI after claim (IEEE FE-FF-FF for new units, or the
# derived 0018B200 value the unit already reported). Never overrides a
# provisioned identity file. Cleared between tests via set_runtime_dev_eui.
_runtime_dev_eui: str | None = None


def set_runtime_dev_eui(dev_eui: str | None) -> None:
    """Install or clear a Cloud-assigned DevEUI for this process."""
    global _runtime_dev_eui
    if dev_eui is None or not str(dev_eui).strip():
        _runtime_dev_eui = None
        return
    text = str(dev_eui).strip().upper()
    _runtime_dev_eui = text if _DEV_EUI_RE.match(text) else None


def get_dev_eui(serial: str | None = None) -> bytes:
    """
    LoRaWAN DevEUI (8 bytes), same precedence as ``get_device_id``:
    provisioned ``dev_eui`` if the file carries one, else the SD-card
    override (OUI + last 8 hex of that Unit ID), else a Cloud-assigned
    runtime value, else Pi-derived.

    A provisioned file with a serial but no ``dev_eui`` falls back to the
    derived DevEUI for the radio only — the id is still the label.
    """
    if serial is not None:
        return get_derived_dev_eui(serial)
    provisioned = read_provisioned_identity()
    if provisioned is not None and provisioned.get("dev_eui"):
        return bytes.fromhex(str(provisioned["dev_eui"]))
    override = read_unit_id_override()
    if override is not None and provisioned is None:
        return _dev_eui_from_derived_id(override)
    if _runtime_dev_eui:
        return bytes.fromhex(_runtime_dev_eui)
    return get_derived_dev_eui()


def get_dev_eui_hex(serial: str | None = None) -> str:
    """16-character uppercase hex DevEUI for Cloud register, heartbeat, and QR.

    Always derived on a fresh card (no identity file, no installer typing):
    OUI prefix ``0018B200`` plus the last 8 hex digits of the host serial.
    """
    return get_dev_eui(serial).hex().upper()


def identity_source() -> str:
    """``"provisioned"``, ``"override"``, or ``"derived"``."""
    if read_provisioned_identity() is not None:
        return "provisioned"
    if read_unit_id_override() is not None:
        return "override"
    return "derived"


def hardware_identity() -> dict[str, str]:
    """What the heartbeat reports so support can find a unit by either name.

    Always includes ``device_id`` and ``dev_eui`` so a freshly flashed card
    can be added in Cloud with no installer typing and no factory file.
    ``piSerial`` is omitted on a host with no Pi serial (the fallback zeros
    are not an identity), so the cloud never stores sixteen zeros as a fact.
    """
    out: dict[str, str] = {
        "identitySource": identity_source(),
        "device_id": get_device_id(),
        "dev_eui": get_dev_eui_hex(),
    }
    pi = get_pi_serial()
    if _PI_SERIAL_RE.match(pi) and pi != FALLBACK_PI_SERIAL:
        out["piSerial"] = pi
        out["derivedId"] = get_derived_id(pi)
    return out


def get_ble_name(device_id: str | None = None) -> str:
    """
    Generate BLE advertisement name for commissioning.

    Format: BlueSignal-{last 4 hex chars of device ID}
    """
    if device_id is None:
        device_id = get_device_id()
    suffix = device_id[-4:]
    return f"BlueSignal-{suffix}"


SETUP_SSID = "BlueSignal Setup"
# IEEE 802.11 SSID is at most 32 octets. ``BlueSignal Setup 47FE`` is 21.
SETUP_SSID_MAX_LEN = 32

# Add Device in BlueSignal Cloud. Firmware pages (LAN ``/status``, the
# post-Connect handoff) open this form with the Unit ID already filled.
# The printed box label still uses ``/claim/<device_id>``; that route is
# not what a phone on the home LAN should open. Never put a claim token
# in this URL: the setup network is open, and the token lives on the box.
CLOUD_CLAIM_BASE = "https://cloud.bluesignal.xyz/cloud/commissioning/new?register="


def _hex_tail(text: str, n: int = 4) -> str:
    """Last ``n`` uppercase hex digits of ``text``, or ``""`` if fewer exist."""
    hexdigits = "".join(c for c in text if c in "0123456789abcdefABCDEF")
    if len(hexdigits) < n:
        return ""
    return hexdigits[-n:].upper()


def _usable_host_serial(serial: str | None) -> bool:
    """True when ``serial`` is a real board id, not the all-zero fallback."""
    if not serial:
        return False
    return serial != FALLBACK_PI_SERIAL and set(serial) != {"0"}


def _ssid_tag_from_device_id(device_id: str) -> str:
    """Last 4 hex of the effective Unit ID, or ``""`` for the all-zero fallback."""
    if not device_id:
        return ""
    match = DERIVED_ID_RE.match(device_id)
    if match and set(match.group(1)) == {"0"}:
        return ""
    return _hex_tail(device_id)


def ap_name(device_id: str | None = None) -> str:
    """The setup hotspot SSID: ``BlueSignal Setup XXXX`` per unit.

    ``XXXX`` is the last 4 uppercase hex characters of the effective Unit ID
    (SD-card override if present, else Pi hardware serial;
    ``BS-WQM1-00004b2d47fe`` → ``BlueSignal Setup 47FE``). That is how two
    unconfigured units at the same site stay distinct in a phone's Wi-Fi
    list. Falls back to ``BlueSignal Setup`` only when no serial is
    available. Stays within the 32-octet IEEE 802.11 SSID limit.

    When ``device_id`` is passed (a derived id, a hex serial, or a label),
    the suffix comes from that string so a bench label printed from a serial
    matches the network that unit will raise.
    """
    tag = _ssid_tag_from_device_id(device_id or "")
    if not tag:
        try:
            tag = _ssid_tag_from_device_id(get_device_id())
        except Exception:  # noqa: BLE001 — still need an SSID to raise
            tag = ""
    if not tag:
        serial = get_pi_serial()
        if _usable_host_serial(serial):
            tag = _hex_tail(get_derived_id(serial))
    if not tag:
        return SETUP_SSID
    name = f"{SETUP_SSID} {tag}"
    if len(name.encode("utf-8")) > SETUP_SSID_MAX_LEN:
        return SETUP_SSID
    return name


def host_name(device_id: str | None = None) -> str:
    """The unit's hostname: ``wqm1-0001`` for label ``WQM-10001``.

    The last four characters of the device id, lowercase; the same rule for
    a derived id and a virtual unit. ``wqm1-firstboot`` writes this.
    """
    if device_id is None:
        device_id = get_device_id()
    return f"wqm1-{device_id[-4:].lower()}"


def mdns_name(device_id: str | None = None) -> str:
    """mDNS name the installer can type on the site LAN: ``wqm1-0001.local``."""
    return f"{host_name(device_id)}.local"


def cloud_claim_url(device_id: str | None = None) -> str:
    """Deep link that opens Cloud's Add Device form with this Unit ID filled in.

    Cloud's installer route is ``/cloud/commissioning/new?register=<id>``.
    The claim token is not included: the setup hotspot is open, and the
    token is printed on the box.
    """
    if device_id is None:
        device_id = get_device_id()
    return f"{CLOUD_CLAIM_BASE}{device_id}"
