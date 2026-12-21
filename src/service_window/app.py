"""
Service Window — Flask application factory.

Lightweight local web UI for WQM-1 commissioning, calibration, and diagnostics.
"""

import ipaddress
import logging
import mimetypes
import os
import secrets

from flask import Flask, flash, redirect, request
from werkzeug.wrappers.response import Response

from service_window.auth import auth_bp
from service_window.config_editor import ConfigWriteError
from utils.brand import BRAND_MARK_SVG, BRAND_NAME

mimetypes.add_type("font/woff2", ".woff2")

# Canonical (lowercase) setting names, keyed by the Flask-style uppercase
# spelling a caller naturally reaches for.
#
# The YAML `service_window:` section uses lowercase keys, so that is what this
# factory reads. But an override dict passed to create_app() is destined for
# app.config, where the convention is uppercase — so every caller wrote
# {"CONFIG_PATH": ...}, which the lowercase reads below never saw. The override
# was silently dropped and the production default won.
#
# In production that was invisible (__main__ calls create_app() with no args),
# but under test it meant CONFIG_PATH, DB_PATH, CAL_PATH and CMD_SOCK all
# pointed at the real /etc/bluesignal and /var/lib/bluesignal paths instead of
# tmp_path — so running the suite on an actual device would have written to
# live config. Accept both spellings rather than picking a winner.
_SETTING_ALIASES = {
    "SERVICE_PORT": "port",
    # nosec B105 - a setting-name mapping, not a credential. The value is the
    # YAML key to read; the secret itself comes from SW_SECRET_KEY or a fresh
    # token_hex(32) below.
    "SECRET_KEY": "secret_key",  # nosec B105
    "DB_PATH": "db_path",
    "CONFIG_PATH": "config_path",
    "CAL_PATH": "cal_path",
    "CMD_SOCK": "cmd_sock",
    # Where the AWG page looks for Eaton credentials installed as files
    # (integrations.smart_breaker.secrets). Tests point it at tmp_path.
    "SECRETS_DIR": "secrets_dir",
}


# Install plan §3 (I1). The Service Window binds 0.0.0.0:8080 until §10 binds
# loopback, so without this a phone on the setup network could open
# http://192.168.4.1:8080 directly. A direct connection carries the phone's
# real address. The port-80 relay connects from 127.0.0.1, so it is not
# stopped here; §4 removes it.
SETUP_NETWORK_CLOSED = "This page isn't available on the setup network."


def _closed_to_setup_network() -> Response | None:
    """404 for every Service Window path asked from the setup network."""
    from utils.netctl import AP_NETWORK

    try:
        addr = ipaddress.ip_address(request.remote_addr or "")
    except ValueError:
        return None
    if addr in ipaddress.ip_network(AP_NETWORK):
        return Response(SETUP_NETWORK_CLOSED, status=404, mimetype="text/plain")
    return None


def create_app(config: dict | None = None, config_path: str | None = None) -> Flask:
    """Create and configure the Flask app.

    `config` may use either the canonical lowercase setting names or their
    Flask-style uppercase equivalents. Any key this factory does not recognise
    (e.g. ``TESTING``) is passed through to ``app.config`` untouched.

    `config_path` names the firmware config whose ``service_window:`` block
    is read (default /etc/bluesignal/config.yaml); when given it is also the
    default CONFIG_PATH, so one argument points a whole Service Window at a
    virtual unit's files.
    """
    app = Flask(__name__)

    # Load service window config from YAML or environment
    sw_config = _load_sw_config(config_path)
    if config_path:
        sw_config.setdefault("config_path", config_path)
    passthrough: dict = {}
    for key, value in (config or {}).items():
        canonical = _SETTING_ALIASES.get(key)
        if canonical is not None:
            sw_config[canonical] = value
        elif key in _SETTING_ALIASES.values():
            sw_config[key] = value
        else:
            passthrough[key] = value

    app.config["SERVICE_PORT"] = sw_config.get("port", 8080)
    app.config["SECRET_KEY"] = sw_config.get(
        "secret_key", os.environ.get("SW_SECRET_KEY", secrets.token_hex(32))
    )
    # Every state-changing route (relays, AWG circuit, reboot, keys) is
    # a plain form/JSON POST with no CSRF token, so the session cookie must
    # never be sent on a cross-site request: a page on any other origin the
    # installer's phone visits could otherwise POST /relays/set. SameSite=Lax
    # stops that for the same-origin UI without any template changes.
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_HTTPONLY"] = True

    # Database path
    app.config["DB_PATH"] = sw_config.get("db_path", "/var/lib/bluesignal/wqm1.db")
    app.config["CONFIG_PATH"] = sw_config.get("config_path", "/etc/bluesignal/config.yaml")
    app.config["CAL_PATH"] = sw_config.get("cal_path", "/etc/bluesignal/calibration.yaml")
    app.config["CMD_SOCK"] = sw_config.get("cmd_sock", "/var/run/bluesignal/cmd.sock")
    app.config["SECRETS_DIR"] = sw_config.get("secrets_dir", "/etc/bluesignal/secrets/ableedge")

    # Flask-native keys the caller set that this factory has no opinion on —
    # TESTING being the one the suite relies on.
    #
    # Merge note (v2 <- master): the v2 branch carried its own fix for the
    # dropped-override bug — `app.config.update({k: v ... if k.isupper()})` —
    # written before master's alias-table version landed. Master's preamble
    # (the _SETTING_ALIASES loop above) already consumed every recognised key
    # into sw_config and routed the rest into `passthrough`, so the isupper()
    # variant would re-apply keys the loop already handled. One mechanism, not
    # two: passthrough wins.
    app.config.update(passthrough)

    # First of every request hook: nothing on 8080 answers the setup network.
    app.before_request(_closed_to_setup_network)

    @app.after_request
    def _outfit_font_headers(resp: Response) -> Response:
        if request.path.endswith(".woff2"):
            resp.headers["Content-Type"] = "font/woff2"
            resp.headers["Cache-Control"] = "public, max-age=86400"
            resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        return resp

    # Register blueprints
    app.register_blueprint(auth_bp)

    # Captive portal first (site flow v2): a phone joining the setup hotspot
    # lands on the setup page by itself. Inert unless the hotspot is up.
    from service_window.captive import PROBE_PATHS, captive_bp, foreign_host_redirect

    app.register_blueprint(captive_bp)
    app.before_request(foreign_host_redirect)

    from service_window.routes.apple_home import apple_home_bp
    from service_window.routes.awg import awg_bp
    from service_window.routes.calibration import calibration_bp
    from service_window.routes.diagnostics import diagnostics_bp
    from service_window.routes.home_assistant import home_assistant_bp
    from service_window.routes.lora import lora_bp
    from service_window.routes.provision import provision_bp
    from service_window.routes.relays import relays_bp
    from service_window.routes.rs485 import rs485_bp
    from service_window.routes.sensors import sensors_bp
    from service_window.routes.settings import settings_bp
    from service_window.routes.setup import needs_setup, setup_bp
    from service_window.routes.status import status_bp

    app.register_blueprint(status_bp)
    app.register_blueprint(sensors_bp)
    app.register_blueprint(calibration_bp)
    app.register_blueprint(rs485_bp)
    app.register_blueprint(lora_bp)
    app.register_blueprint(relays_bp)
    app.register_blueprint(diagnostics_bp)
    app.register_blueprint(provision_bp)
    app.register_blueprint(setup_bp)
    app.register_blueprint(settings_bp)
    app.register_blueprint(awg_bp)
    app.register_blueprint(apple_home_bp)
    app.register_blueprint(home_assistant_bp)

    # The sidebar is already long, so the AWG page only earns a nav entry once
    # a smart breaker (or relay-only load) is actually bound. Before that it
    # is reached from Settings, where an installer goes to set it up anyway.
    @app.context_processor
    def _awg_nav() -> dict:  # type: ignore[reportUnusedFunction]
        from service_window.config_editor import read_config

        vendor = read_config(app.config["CONFIG_PATH"]).get("smart_breaker_vendor")
        return {"awg_bound": bool(vendor) and vendor != "none"}

    @app.context_processor
    def _brand() -> dict:  # type: ignore[reportUnusedFunction]
        return {"brand_mark_svg": BRAND_MARK_SVG, "brand_name": BRAND_NAME}

    # Until the setup wizard finished, every page funnels into /setup — a
    # unit can't be left half-commissioned by accident. There is no PIN to
    # replace; unfinished setup is the only gate.
    @app.before_request
    def _force_setup():  # type: ignore[reportUnusedFunction]
        from flask import redirect, request

        from service_window.auth import window_is_open

        allowed = (
            "/setup",
            "/login",
            "/logout",
            "/static",
            "/status",
            "/provision/qr.svg",
            *PROBE_PATHS,
        )
        if request.path.startswith(allowed):
            return None
        if needs_setup(app.config):
            # LAN recovery: / is the read-only Unit ID page, not the wizard
            # (the wizard is 403 on the home network).
            if request.path == "/" and not window_is_open():
                return None
            return redirect("/setup/")
        return None

    # One handler rather than a try/except at each of the six update_config
    # call sites. A failed config write used to surface as a bare Flask 500,
    # which from the browser is indistinguishable from "the device rejected my
    # key" — the operator has no way to know it was a filesystem permission.
    # Now the real reason, and the fix, is flashed onto the page they are on.
    @app.errorhandler(ConfigWriteError)
    def _config_write_failed(exc: ConfigWriteError) -> Response:
        logging.getLogger("wqm1.service_window").error("Config write failed: %s", exc)
        flash(str(exc), "error")
        return redirect(request.referrer or "/")

    return app


def _load_sw_config(config_path: str | None = None) -> dict:
    """Load the service_window section from the firmware config (default
    /etc/bluesignal/config.yaml)."""
    try:
        from pathlib import Path

        import yaml

        path = Path(config_path or "/etc/bluesignal/config.yaml")
        if path.exists():
            with path.open() as f:
                raw = yaml.safe_load(f) or {}
            return raw.get("service_window", {})
    except Exception as e:
        logging.getLogger("wqm1.service_window").debug("Could not load SW config: %s", e)
    return {}
