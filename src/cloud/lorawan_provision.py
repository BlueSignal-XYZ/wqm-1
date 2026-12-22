"""Apply Cloud-issued LoRaWAN OTAA credentials with no installer typing.

Claim in Cloud mints ``app_key`` / JoinEUI and registers the unit on TTN.
Those fields arrive on the device over register HTTP 200 or a later
heartbeat — never through remote config (``app_key`` stays ``remote=False``).
This module validates, persists them in ``config.yaml``, and hot-applies them
to the radio so OTAA join starts without a visit to ``/lora``.

A provisioned ``bluesignal-identity.json`` DevEUI is never overwritten. The
live ``0018B200`` field unit keeps its radio identity if it is already joined
or if Cloud echoes the same DevEUI the firmware already derived.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from service_window.config_editor import update_config
from utils.atomic import atomic_write_text
from utils.device_keys import state_dir
from utils.identity import identity_source, set_runtime_dev_eui

logger = logging.getLogger("wqm1.lorawan_provision")

ZERO_APP_KEY = "0" * 32
ZERO_APP_EUI = "0" * 16
_HEX32 = re.compile(r"^[0-9a-fA-F]{32}$")
_HEX16 = re.compile(r"^[0-9a-fA-F]{16}$")
CLOUD_DEV_EUI_FILE_ENV = "BLUESIGNAL_CLOUD_DEV_EUI_FILE"
CLOUD_DEV_EUI_NAME = "lorawan-dev-eui"


@dataclass(frozen=True)
class LorawanCredentials:
    """Validated OTAA fields from a Cloud JSON body."""

    app_key: str
    app_eui: str | None = None
    dev_eui: str | None = None
    lora_sub_band: int | None = None


def cloud_dev_eui_path() -> Path:
    override = os.environ.get(CLOUD_DEV_EUI_FILE_ENV)
    if override:
        return Path(override)
    return state_dir() / CLOUD_DEV_EUI_NAME


def _as_hex(value: Any, pattern: re.Pattern[str]) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not pattern.match(text):
        return None
    return text.upper()


def _first(mapping: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in mapping and mapping[key] not in (None, ""):
            return mapping[key]
    return None


def _candidate_maps(payload: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    out: list[dict[str, Any]] = [payload]
    data = payload.get("data")
    if isinstance(data, dict):
        out.append(data)
        nested = data.get("lorawan")
        if isinstance(nested, dict):
            out.append(nested)
    lorawan = payload.get("lorawan")
    if isinstance(lorawan, dict):
        out.append(lorawan)
    return out


def extract_lorawan_credentials(payload: dict[str, Any] | None) -> LorawanCredentials | None:
    """Read ``app_key`` (required) plus optional JoinEUI, DevEUI, sub-band.

    Accepts snake_case and camelCase, and ``join_eui`` as an alias for
    ``app_eui``. A zero AppKey is treated as absent — that unit cannot join.
    """
    app_key: str | None = None
    app_eui: str | None = None
    dev_eui: str | None = None
    sub_band: int | None = None
    for mapping in _candidate_maps(payload):
        if app_key is None:
            raw_key = _first(mapping, "app_key", "appKey")
            parsed = _as_hex(raw_key, _HEX32)
            if parsed and parsed != ZERO_APP_KEY.upper():
                app_key = parsed.lower()
        if app_eui is None:
            raw_eui = _first(mapping, "app_eui", "appEui", "join_eui", "joinEui")
            parsed_eui = _as_hex(raw_eui, _HEX16)
            if parsed_eui and parsed_eui != ZERO_APP_EUI:
                app_eui = parsed_eui
        if dev_eui is None:
            raw_dev = _first(mapping, "dev_eui", "devEui", "devEUI")
            parsed_dev = _as_hex(raw_dev, _HEX16)
            if parsed_dev:
                dev_eui = parsed_dev
        if sub_band is None:
            raw_band = _first(mapping, "lora_sub_band", "sub_band", "subBand")
            if isinstance(raw_band, int) and not isinstance(raw_band, bool) and 1 <= raw_band <= 8:
                sub_band = raw_band
    if app_key is None:
        return None
    return LorawanCredentials(
        app_key=app_key,
        app_eui=app_eui,
        dev_eui=dev_eui,
        lora_sub_band=sub_band,
    )


def accept_cloud_dev_eui(
    proposed: str,
    *,
    current: str,
    joined: bool,
    source: str,
) -> bool:
    """Whether Cloud may replace the radio DevEUI.

    Factory identity files win. An already-joined session keeps the EUI it
    joined with (the live ``0018B200`` units). A matching value is always
    accepted so a fresh card can persist the EUI it already reported.
    """
    want = proposed.strip().upper()
    have = current.strip().upper()
    if source == "provisioned":
        return False
    if want == have:
        return True
    return not joined


def persist_cloud_dev_eui(dev_eui: str) -> None:
    hex_eui = dev_eui.strip().upper()
    atomic_write_text(cloud_dev_eui_path(), hex_eui + "\n", mode=0o600)
    set_runtime_dev_eui(hex_eui)


def load_cloud_dev_eui() -> str | None:
    path = cloud_dev_eui_path()
    try:
        text = path.read_text(encoding="ascii").strip()
    except OSError:
        return None
    parsed = _as_hex(text, _HEX16)
    return parsed


def restore_cloud_dev_eui() -> str | None:
    """Re-apply a Cloud-assigned DevEUI after reboot. Identity file still wins."""
    stored = load_cloud_dev_eui()
    if stored and identity_source() != "provisioned":
        set_runtime_dev_eui(stored)
        return stored
    set_runtime_dev_eui(None)
    return None


def clear_cloud_dev_eui() -> None:
    """Drop a persisted Cloud DevEUI so a new bench Unit ID does not reuse it."""
    path = cloud_dev_eui_path()
    with contextlib.suppress(OSError):
        path.unlink()
    with contextlib.suppress(OSError):
        path.with_name(path.name + ".tmp").unlink()
    set_runtime_dev_eui(None)


def persist_from_cloud_payload(
    payload: dict[str, Any] | None,
    *,
    config_path: str,
    current_dev_eui: str = "",
    joined: bool = False,
) -> LorawanCredentials | None:
    """Write Cloud OTAA fields into config.yaml (and the DevEUI sidecar)."""
    creds = extract_lorawan_credentials(payload)
    if creds is None:
        return None
    updates: dict[str, Any] = {"app_key": creds.app_key, "lora_enabled": True}
    if creds.app_eui:
        updates["app_eui"] = creds.app_eui
    if creds.lora_sub_band is not None:
        updates["lora_sub_band"] = creds.lora_sub_band
    try:
        update_config(config_path, updates)
    except Exception as e:  # noqa: BLE001 — HTTP key persist must not fail because of LoRa
        logger.warning("LoRaWAN credentials from Cloud were not written to config: %s", e)
        return None
    if creds.dev_eui and accept_cloud_dev_eui(
        creds.dev_eui,
        current=current_dev_eui or "",
        joined=joined,
        source=identity_source(),
    ):
        try:
            persist_cloud_dev_eui(creds.dev_eui)
        except OSError as e:
            logger.warning("Cloud DevEUI was not persisted: %s", e)
    logger.info("Persisted Cloud LoRaWAN OTAA credentials (join will start)")
    return creds


def apply_to_mac(
    lorawan: Any,
    creds: LorawanCredentials,
    *,
    current_dev_eui: str = "",
    joined: bool = False,
) -> bool:
    """Hot-apply credentials to ``LoRaWANMAC`` and drop the session so OTAA runs.

    Returns True when the radio should join (credentials changed).
    """
    apply = getattr(lorawan, "apply_otaa_credentials", None)
    if not callable(apply):
        return False
    source = identity_source()
    dev_eui = None
    if creds.dev_eui and accept_cloud_dev_eui(
        creds.dev_eui, current=current_dev_eui or "", joined=joined, source=source
    ):
        dev_eui = bytes.fromhex(creds.dev_eui)
    app_eui = bytes.fromhex(creds.app_eui) if creds.app_eui else None
    changed = bool(
        apply(
            app_key=bytes.fromhex(creds.app_key),
            app_eui=app_eui,
            dev_eui=dev_eui,
            sub_band=creds.lora_sub_band,
        )
    )
    return changed
