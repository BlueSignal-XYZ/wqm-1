"""Dashboard / status page — plain-language traffic lights first, numbers second.

``GET /`` on the bench tunnel is the full dashboard. On the home LAN it is a
read-only Unit ID page: no local sign-in, no configuration. ``GET /status``
is that identity page for every caller.
"""

import platform
import time

from flask import Blueprint, current_app, render_template

from cloud.register import registration_view
from control.irrigation_hold import status_line
from diagnostics.boot_status import read_published_status
from service_window import read_firmware_version
from service_window.auth import window_is_open
from service_window.cmd_client import send_command
from service_window.config_editor import read_config
from service_window.db_reader import DBReader
from service_window.health import (
    apply_board_fault,
    board_fault_banner,
    hardware_report,
    sensor_cards,
    smart_breaker_card,
    system_cards,
    worst_status,
)
from utils.identity import cloud_claim_url, get_device_id, mdns_name
from utils.netctl import usable_ipv4
from utils.netinfo import wifi_status

status_bp = Blueprint("status", __name__)

_START_TIME = time.monotonic()


def _station_lan_ip(wifi: dict, published_station: str) -> tuple[str, str]:
    """Live station IPv4 and a sanitized ``station:`` line for the LAN page.

    Never returns the setup AP address. Prefers the live ``wifi_status`` IP
    so ``/status`` cannot keep showing a cached ``ok 192.168.4.1``.
    """
    live = str(wifi.get("ip") or "").split("/", 1)[0].strip()
    if not usable_ipv4(live):
        live = ""
    line = (published_station or "").strip()
    cached = ""
    if line.startswith("ok "):
        cached = line[3:].strip().split()[0] if line[3:].strip() else ""
        if not usable_ipv4(cached):
            cached = ""
            line = ""
    ip = live or cached
    if ip:
        line = f"ok {ip}"
    return ip, line


def _lan_identity() -> str:
    """Read-only Unit ID, LAN address, and cloud-registration status.

    No secrets, no forms, no control. An installer on the home Wi-Fi can
    confirm the unit is up and copy its ID after the setup hotspot has
    dropped.
    """
    try:
        device_id = get_device_id()
    except Exception:  # noqa: BLE001 — the page must still render
        device_id = "BS-WQM1-unknown"
    try:
        wifi = wifi_status()
    except Exception:  # noqa: BLE001
        wifi = {}
    pending = 0
    try:
        pending = DBReader(current_app.config["DB_PATH"]).get_pending_count()
    except Exception:  # noqa: BLE001
        pending = 0
    published = read_published_status()
    wifi_ip, station = _station_lan_ip(wifi, str(published.get("station") or ""))
    online = bool(wifi_ip)
    return render_template(
        "status_lan.html",
        device_id=device_id,
        cloud_claim_url=cloud_claim_url(device_id),
        mdns_name=mdns_name(device_id),
        hostname=platform.node(),
        wifi_ssid=wifi.get("ssid") or "",
        wifi_ip=wifi_ip,
        station=station,
        online=online,
        registration=registration_view(),
        pending=pending,
        setup_completed=bool(
            (read_config(current_app.config["CONFIG_PATH"]).get("service_window") or {}).get(
                "setup_completed"
            )
        ),
        fw_version=read_firmware_version(),
    )


@status_bp.route("/status")
@status_bp.route("/status/")
def lan_status() -> str:
    """Unauthenticated identity page for a phone on the site LAN."""
    return _lan_identity()


@status_bp.route("/")
def index() -> str:
    if not window_is_open():
        return _lan_identity()
    return _dashboard()


def _dashboard() -> str:
    db = DBReader(current_app.config["DB_PATH"])
    try:
        readings = db.get_readings(limit=30)
        count = db.get_reading_count()
        pending = db.get_pending_count()
        session = db.get_lorawan_session()
    except Exception:
        readings, count, pending, session = [], 0, 0, None
    latest = readings[0] if readings else None
    config = read_config(current_app.config["CONFIG_PATH"])

    report = hardware_report(current_app.config["CMD_SOCK"])
    s_cards = apply_board_fault(
        sensor_cards(readings, orp_enabled=bool(config.get("orp_enabled")), config=config),
        report,
    )
    sys_cards = system_cards(readings, config, session, count, pending=pending)
    if config.get("smart_breaker_vendor") == "ableedge":
        # Live snapshot, not SQLite: only asked for when a breaker is bound so
        # an unbound unit never pays the socket round-trip on its home page.
        awg = send_command(current_app.config["CMD_SOCK"], "awg_status")
        card = smart_breaker_card(config, awg)
        if card is not None:
            sys_cards["smart_breaker"] = card
    overall = worst_status({**s_cards, **sys_cards})
    # The hold's settings live in the remote overlay this process cannot
    # read, so ask the firmware every time. No answer = no row, never a guess.
    irrigation_hold = status_line(
        send_command(current_app.config["CMD_SOCK"], "irrigation_hold_status")
    )

    lora_joined = bool(session and session.get("joined"))
    lora_fcnt = session.get("fcnt_up", 0) if session else 0

    return render_template(
        "status.html",
        sensor_cards=s_cards,
        system_cards=sys_cards,
        overall=overall,
        reading=latest,
        reading_count=count,
        pending=pending,
        lora_joined=lora_joined,
        lora_fcnt=lora_fcnt,
        fw_version=read_firmware_version(),
        hostname=platform.node(),
        uptime_s=int(time.monotonic() - _START_TIME),
        irrigation_hold=irrigation_hold,
        board_fault=board_fault_banner(report),
    )
