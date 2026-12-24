"""Field installer scenarios for Saturday flash → join → Cloud claim.

Pins current behaviour of the flash/boot/setup/Wi-Fi/claim/heartbeat/poller
and OTA paths so a bench run is not the first time a gap shows up. Nothing
here talks to the live unit ``BS-WQM1-0000a92e4e7d`` or to production Cloud.
OTA hold is unchanged: tests never target a release.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.error import HTTPError

from app.state import StateStore
from app.workers import (
    CloudSyncWorker,
    DeviceRegisterWorker,
    HeartbeatWorker,
    SamplingWorker,
)
from cloud.client import CloudClient
from cloud.device_commands import (
    ANALOG_BUFFERS,
    COMMAND_TYPES,
    PH_PROBES,
    PH_STEPS,
    RS485_BUFFER_LABELS,
    RS485_OPS,
    WIRE_SENSORS,
)
from cloud.register import (
    REGISTER_PATH,
    attempt_register,
    build_register_body,
    kick_register,
)
from tests.test_app_workers import FakeDB, FakeSensor, make_settings
from tests.test_device_onboarding_v2 import VECTOR_DEVICE_ID, _write_seed
from tests.test_netctl import FakeNm
from tests.test_ota_agent import DOWNLOAD_URL, Env, FakeOpener, make_bundle, make_target
from utils import join, join_service, netctl, wifi_change
from utils.atomic import atomic_write_text
from utils.device_keys import (
    ensure_keypair,
    identity_qr_payload,
    load_http_key,
    load_register_state,
    private_key_path,
    public_key_b64url,
    store_http_key,
    store_register_state,
)
from utils.identity import SETUP_SSID, ap_name
from utils.wifi_setup import WEAK_RSSI_DBM, block_code, is_weak_rssi

# Live POST /v2/devices/register {} on 2026-11-02 returned:
# {"code":"invalid_body","error":"device_id, pk, fw, ts and sig are required."}
CLOUD_REGISTER_REQUIRED = frozenset({"device_id", "pk", "fw", "ts", "sig"})
# Live Add on a freshly flashed card (2026-12-22, BS-WQM1-00004b2d47fe)
# returned "Missing device_id or dev_eui". Firmware always derives both.
FIRMWARE_REGISTER_ALWAYS = CLOUD_REGISTER_REQUIRED | {"dev_eui"}
_DEV_EUI_HEX = re.compile(r"^[0-9A-F]{16}$")
# Cloud dashboard DeviceDetailPage chunk (Last-Modified Tue 27 Oct 2026).
CLOUD_PH_PROBES = frozenset({"analog", "rs485_multi"})
CLOUD_ANALOG_BUFFERS = frozenset({4.0, 7.0})
CLOUD_RS485_BUFFERS = frozenset({4.01, 6.86, 9.18})
CLOUD_RS485_SENSORS = frozenset({"residual_chlorine", "RD-ORP-WE-01", "RD-PETSTS-01"})
CLOUD_RS485_OPS = frozenset({"add", "set_address", "enable", "disable"})
CLOUD_COMMAND_TYPES = frozenset({"ph_calibrate", "rs485_config", "wifi_setup"})
CLOUD_PH_STEPS = frozenset({"start", "point", "finish"})


def _clock():
    t = [0.0]

    def clock():
        return t[0]

    def sleep(seconds):
        t[0] += float(seconds)

    return t, clock, sleep


def _patch_register_http(monkeypatch, status: int, body: dict | None):
    class _Resp:
        def __init__(self):
            self.status = status

        def read(self):
            return json.dumps(body or {}).encode()

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    def urlopen(req, timeout=None):
        if status >= 400:
            url = getattr(req, "full_url", "https://example.test")
            err = HTTPError(url, status, "err", {}, None)

            def _read():
                return json.dumps(body or {}).encode()

            err.read = _read  # type: ignore[method-assign]
            raise err
        return _Resp()

    monkeypatch.setattr("urllib.request.urlopen", urlopen)


class TestCloudCommissioningContract:
    def test_register_body_fields_match_live_cloud_required_list(self, tmp_path):
        _write_seed(tmp_path)
        body = build_register_body(device_id=VECTOR_DEVICE_ID, fw="2.4.0", ts=1)
        assert set(body) >= CLOUD_REGISTER_REQUIRED
        assert set(body) == FIRMWARE_REGISTER_ALWAYS
        assert _DEV_EUI_HEX.match(body["dev_eui"])
        assert REGISTER_PATH == "/v2/devices/register"

    def test_firmware_self_registers_and_does_not_claim(self):
        blob = "".join(path.read_text() for path in Path("src/cloud").glob("*.py"))
        assert REGISTER_PATH in blob
        assert "/v2/devices/claim" not in blob

    def test_identity_qr_has_no_claim_token(self, tmp_path):
        _write_seed(tmp_path)
        payload = identity_qr_payload()
        assert payload["v"] == 2
        assert "device_id" in payload
        assert "dev_eui" in payload
        assert _DEV_EUI_HEX.match(payload["dev_eui"])
        assert "pk" in payload
        assert "claim_token" not in payload
        assert "claimToken" not in payload

    def test_cloud_dashboard_command_names_match_firmware(self):
        assert COMMAND_TYPES == CLOUD_COMMAND_TYPES
        assert PH_PROBES == CLOUD_PH_PROBES
        assert PH_STEPS == CLOUD_PH_STEPS
        assert ANALOG_BUFFERS == CLOUD_ANALOG_BUFFERS
        assert set(RS485_BUFFER_LABELS) == CLOUD_RS485_BUFFERS
        assert set(WIRE_SENSORS) == CLOUD_RS485_SENSORS
        assert RS485_OPS == CLOUD_RS485_OPS

    def test_heartbeat_posts_and_pending_gets_with_x_api_key(self, monkeypatch):
        captured: list[dict] = []

        def fake_urlopen(req, timeout=None):
            captured.append(
                {
                    "url": req.full_url,
                    "method": req.get_method(),
                    "api_key": req.headers.get("X-api-key") or req.headers.get("X-API-Key"),
                }
            )
            raise urllib.error.URLError("blocked")

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        client = CloudClient(
            device_id="BS-WQM1-00aabbccddee",
            ingest_url="https://example.test/ingestReading",
            command_url="https://example.test/deviceCommands",
            api_base="https://example.test/app",
            api_key="bench-device-key",
            fw_version="2.4.0",
            max_retries=1,
        )
        client._sleep = lambda *_: None
        client.send_heartbeat({"uptimeS": 1})
        client.fetch_pending_commands()
        by = {c["url"].rstrip("/").rsplit("/", 1)[-1]: c for c in captured}
        assert "heartbeat" in by
        assert "pending" in by
        assert by["heartbeat"]["method"] == "POST"
        assert by["pending"]["method"] == "GET"
        assert all(c["api_key"] == "bench-device-key" for c in captured)


class TestFreshCardCheckInIdentity:
    """A freshly flashed card has no bluesignal-identity.json. Cloud Add
    still needs device_id and dev_eui (live miss 2026-12-22 on
    BS-WQM1-00004b2d47fe). Both are derived from the host serial; the
    installer never types them.
    """

    PI_SERIAL = "100000004b2d47fe"

    def _fresh_card(self, tmp_path, monkeypatch):
        from utils import identity

        monkeypatch.setenv(identity.IDENTITY_FILE_ENV, str(tmp_path / "missing.json"))
        monkeypatch.setattr(identity, "get_pi_serial", lambda: self.PI_SERIAL)

    def test_derived_ids_need_no_installer_and_no_factory_file(self, tmp_path, monkeypatch):
        from utils.identity import (
            get_derived_dev_eui,
            get_derived_id,
            get_dev_eui_hex,
            get_device_id,
        )

        self._fresh_card(tmp_path, monkeypatch)
        assert get_device_id() == get_derived_id(self.PI_SERIAL)
        assert get_device_id() == "BS-WQM1-00004b2d47fe"
        assert get_dev_eui_hex() == get_derived_dev_eui(self.PI_SERIAL).hex().upper()
        assert get_dev_eui_hex() == "0018B2004B2D47FE"
        assert not (tmp_path / "missing.json").exists()

    def test_register_body_includes_derived_device_id_and_dev_eui(self, tmp_path, monkeypatch):
        from cloud.register import register_message

        _write_seed(tmp_path)
        self._fresh_card(tmp_path, monkeypatch)
        body = build_register_body(fw="2.4.0", ts=1)
        assert body["device_id"] == "BS-WQM1-00004b2d47fe"
        assert body["dev_eui"] == "0018B2004B2D47FE"
        assert _DEV_EUI_HEX.match(body["dev_eui"])
        assert set(body) == FIRMWARE_REGISTER_ALWAYS
        assert set(body) >= CLOUD_REGISTER_REQUIRED
        # Cloud's signature check is register|{device_id}|{ts}. Extra identity
        # fields ride along unsigned so a Cloud allowlist can drop them
        # without breaking the sig.
        assert register_message(body["device_id"], body["ts"]) == (
            "register|BS-WQM1-00004b2d47fe|1"
        )
        assert "dev_eui" not in register_message(body["device_id"], body["ts"])

    def test_first_boot_register_post_sends_derived_ids(self, tmp_path, monkeypatch):
        """The live miss was Cloud Add after a 202 pending_identity check-in.
        The POST itself must already carry both identifiers.
        """
        captured: dict = {}

        class _Resp:
            def __init__(self):
                self.status = 202

            def read(self):
                return json.dumps({"code": "pending_identity"}).encode()

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        def urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["body"] = json.loads(req.data.decode())
            return _Resp()

        _write_seed(tmp_path)
        self._fresh_card(tmp_path, monkeypatch)
        monkeypatch.setattr("urllib.request.urlopen", urlopen)
        state = attempt_register(api_base="https://example.test/app")
        assert state["status"] == "pending"
        assert captured["url"].endswith("/v2/devices/register")
        body = captured["body"]
        assert body["device_id"] == "BS-WQM1-00004b2d47fe"
        assert body["dev_eui"] == "0018B2004B2D47FE"
        assert set(body) == FIRMWARE_REGISTER_ALWAYS

    def test_heartbeat_includes_derived_device_id_and_dev_eui(
        self, tmp_path, monkeypatch, mock_hardware
    ):
        from utils.health import HealthReporter

        self._fresh_card(tmp_path, monkeypatch)
        hb = HealthReporter("2.4.0").build_heartbeat()
        assert hb["device_id"] == "BS-WQM1-00004b2d47fe"
        assert hb["dev_eui"] == "0018B2004B2D47FE"
        assert _DEV_EUI_HEX.match(hb["dev_eui"])
        assert hb["identitySource"] == "derived"

    def test_heartbeat_response_applies_lora_and_triggers_join(
        self, tmp_path, monkeypatch, mock_hardware
    ):
        from app.state import StateStore
        from app.workers import HeartbeatWorker
        from cloud.client import CloudClient
        from cloud.lorawan_provision import restore_cloud_dev_eui
        from radio.lorawan import LoRaWANMAC
        from utils.health import HealthReporter
        from utils.identity import get_dev_eui_hex

        self._fresh_card(tmp_path, monkeypatch)
        cfg = tmp_path / "config.yaml"
        cfg.write_text("lora_enabled: true\n")
        mac = LoRaWANMAC(MagicMock(), bytes.fromhex("0018B2004B2D47FE"), bytes(8), bytes(16))
        joins = []

        class _Resp:
            status = 200

            def read(self):
                return (
                    b'{"app_key":"aabbccddeeff00112233445566778899",'
                    b'"join_eui":"70B3D57ED0000001",'
                    b'"dev_eui":"FEFFFF00000000AA","lora_sub_band":2}'
                )

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _Resp())
        client = CloudClient(
            "BS-WQM1-00004b2d47fe",
            ingest_url="https://example.test/ingest",
            command_url="https://example.test/cmd",
            api_key="k",
            fw_version="2.4.0",
            api_base="https://example.test/app",
        )

        def on_resp(payload):
            from cloud.lorawan_provision import apply_to_mac, persist_from_cloud_payload

            creds = persist_from_cloud_payload(
                payload,
                config_path=str(cfg),
                current_dev_eui=get_dev_eui_hex(),
                joined=False,
            )
            if creds:
                apply_to_mac(mac, creds, current_dev_eui="0018B2004B2D47FE", joined=False)
                joins.append(True)

        worker = HeartbeatWorker(
            lambda: SimpleNamespace(heartbeat_s=600, db_path=str(tmp_path / "x.db")),
            client,
            FakeDB(),
            HealthReporter("2.4.0"),
            StateStore(),
            config_version_provider=lambda: None,
            on_heartbeat_response=on_resp,
        )
        assert worker.send_now() is True
        assert joins == [True]
        restore_cloud_dev_eui()
        assert get_dev_eui_hex() == "FEFFFF00000000AA"
        assert mac.has_otaa_key()
        assert mac.session.joined is False

    def test_pending_poll_applies_lora_without_stored_command(
        self, tmp_path, monkeypatch, mock_hardware
    ):
        from app.state import StateStore
        from app.workers import CommandWorker
        from cloud.client import CloudClient
        from cloud.lorawan_provision import (
            apply_to_mac,
            persist_from_cloud_payload,
            restore_cloud_dev_eui,
        )
        from radio.lorawan import LoRaWANMAC
        from utils.identity import get_dev_eui_hex

        self._fresh_card(tmp_path, monkeypatch)
        cfg = tmp_path / "config.yaml"
        cfg.write_text("lora_enabled: true\n")
        mac = LoRaWANMAC(MagicMock(), bytes.fromhex("0018B2004B2D47FE"), bytes(8), bytes(16))
        joins = []
        body = {
            "success": True,
            "commands": [],
            "lorawan": {
                "dev_eui": "0018B2004B2D47FE",
                "join_eui": "70B3D57ED0000001",
                "app_eui": "70B3D57ED0000001",
                "app_key": "aabbccddeeff00112233445566778899",
            },
        }

        class _Resp:
            status = 200

            def read(self):
                return json.dumps(body).encode()

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _Resp())
        client = CloudClient(
            "BS-WQM1-00004b2d47fe",
            ingest_url="https://example.test/ingest",
            command_url="https://example.test/cmd",
            api_key="k",
            fw_version="2.4.0",
            api_base="https://example.test/app",
        )

        def on_resp(payload):
            creds = persist_from_cloud_payload(
                payload,
                config_path=str(cfg),
                current_dev_eui=get_dev_eui_hex(),
                joined=False,
            )
            if creds:
                apply_to_mac(mac, creds, current_dev_eui="0018B2004B2D47FE", joined=False)
                joins.append(True)

        worker = CommandWorker(
            lambda: SimpleNamespace(command_poll_s=5, cloud_enabled=True),
            client,
            StateStore(),
            apply_command=lambda *_a: None,
            on_pending_response=on_resp,
        )
        worker.step()
        assert joins == [True]
        restore_cloud_dev_eui()
        assert get_dev_eui_hex() == "0018B2004B2D47FE"
        assert mac.has_otaa_key()
        assert mac.session.joined is False


class TestPowerPulledMidJoin:
    def test_joining_state_without_the_lock_is_interrupted(self):
        join.ensure_state_dir()
        join.state_path().write_text(
            json.dumps({"state": "joining", "ssid": "PondHouse", "boot_id": "this-boot"})
        )
        state = join.read_state()
        assert state["state"] == "failed"
        assert state["reason"] == "interrupted"

    def test_phone_leaving_does_not_cancel_a_running_join(self, monkeypatch):
        release = threading.Event()
        started: list[str] = []

        def slow_join(ssid, *a, **k):
            started.append(ssid)
            release.wait(5)
            return {
                "ok": True,
                "connected": True,
                "ip": "192.168.1.8",
                "ap_restored": False,
            }

        monkeypatch.setattr(netctl, "join_network", slow_join)
        monkeypatch.setattr(netctl, "usable_ipv4", lambda ip: True)
        monkeypatch.setattr(
            netctl, "forget_saved_wifi", lambda keep, iface="wlan0": {"forgotten": []}
        )
        first = join.start_join("PondHouse", "hunter2222", ap_ssid=SETUP_SSID)
        assert first == {"state": "joining", "ssid": "PondHouse"}
        deadline = time.monotonic() + 2
        while not started and time.monotonic() < deadline:
            time.sleep(0.01)
        assert started == ["PondHouse"]
        # The phone dropped BlueSignal Setup. The join worker is still running.
        assert join.read_state()["state"] == "joining"
        release.set()
        assert join.wait_for_follow_up(timeout_s=2)

    def test_firstboot_resumes_the_interrupted_step(self):
        text = Path("tools/golden/overlay/usr/local/sbin/wqm1-firstboot").read_text()
        assert "resuming ${step} after power loss" in text
        assert "mark_step" in text


class TestWrongPasswordAndNoInternet:
    def test_wrong_password_restores_the_open_setup_network(self, monkeypatch, tmp_path):
        fake = FakeNm()
        fake.ap = True
        fake.join_rc = 4
        monkeypatch.setattr(netctl, "_run", fake.run)
        monkeypatch.setattr(netctl, "reach_gateway_or_dns", lambda *a, **k: fake.reach)
        monkeypatch.setenv("WQM1_PORTAL_MODE_FILE", str(tmp_path / "portal-mode"))
        monkeypatch.setenv("WQM1_STATUS_FILE", str(tmp_path / "wqm1-status.txt"))
        result = netctl.join_network(
            "PondHouse",
            "wrong-pass",
            ap_ssid=SETUP_SSID,
            sleep=lambda _s: None,
        )
        assert result["ok"] is False
        assert result["reason"] == "wrong_password"
        assert result["ap_restored"] is True
        assert fake.ap is True

    def test_address_without_bluesignal_is_no_bluesignal(self, monkeypatch, tmp_path):
        fake = FakeNm()
        fake.ap = True
        monkeypatch.setattr(netctl, "_run", fake.run)
        monkeypatch.setattr(netctl, "reach_gateway_or_dns", lambda *a, **k: True)
        monkeypatch.setattr(netctl, "reach_bluesignal", lambda *a, **k: {"ok": False})
        monkeypatch.setenv("WQM1_PORTAL_MODE_FILE", str(tmp_path / "portal-mode"))
        monkeypatch.setenv("WQM1_STATUS_FILE", str(tmp_path / "wqm1-status.txt"))
        result = netctl.join_network(
            "PondHouse",
            "hunter22",
            ap_ssid=SETUP_SSID,
            api_base="https://example.test/app",
            sleep=lambda _s: None,
        )
        assert result["ok"] is False
        assert result["reason"] == "no_bluesignal"
        assert result["ap_restored"] is True

    def test_address_without_a_gateway_is_no_internet(self, monkeypatch, tmp_path):
        fake = FakeNm()
        fake.ap = True
        _t, clock, sleep = _clock()
        monkeypatch.setattr(netctl, "_run", fake.run)
        monkeypatch.setattr(netctl, "reach_gateway_or_dns", lambda *a, **k: False)
        monkeypatch.setenv("WQM1_PORTAL_MODE_FILE", str(tmp_path / "portal-mode"))
        monkeypatch.setenv("WQM1_STATUS_FILE", str(tmp_path / "wqm1-status.txt"))
        result = netctl.join_network(
            "PondHouse",
            "hunter22",
            ap_ssid=SETUP_SSID,
            sleep=sleep,
            clock=clock,
        )
        assert result["ok"] is False
        assert result["reason"] == "no_internet"
        assert result["ap_restored"] is True
        assert fake.ap is True


class TestCaptivePortalAndRadioLimits:
    def test_sign_in_page_is_captive_and_restores_the_setup_network(self, monkeypatch, tmp_path):
        fake = FakeNm()
        fake.ap = True
        monkeypatch.setattr(netctl, "_run", fake.run)
        monkeypatch.setattr(netctl, "reach_gateway_or_dns", lambda *a, **k: True)
        monkeypatch.setattr(netctl, "probe_sign_in_page", lambda *a, **k: "captive")
        monkeypatch.setenv("WQM1_PORTAL_MODE_FILE", str(tmp_path / "portal-mode"))
        monkeypatch.setenv("WQM1_STATUS_FILE", str(tmp_path / "wqm1-status.txt"))
        result = netctl.join_network(
            "PondHouse",
            "hunter22",
            ap_ssid=SETUP_SSID,
            sleep=lambda _s: None,
        )
        assert result["ok"] is False
        assert result["reason"] == "captive_sign_in"
        assert result["ap_restored"] is True

    def test_5ghz_only_is_not_a_hard_block(self):
        assert block_code({"band": "5", "security": "wpa2"}) is None
        assert block_code({"band": "2.4", "security": "wpa2"}) is None
        assert block_code({"band": "5", "security": "enterprise"}) == "refused_enterprise"

    def test_weak_signal_is_below_minus_70(self):
        assert WEAK_RSSI_DBM == -70
        assert is_weak_rssi(-70) is False
        assert is_weak_rssi(-71) is True


class TestRouterAndPasswordChangeAfterInstall:
    def test_retry_does_nothing_when_the_hotspot_is_down(self, monkeypatch, tmp_path):
        """A commissioned unit on a dead station does not raise the AP until reboot."""
        fake = FakeNm()
        fake.ap = False
        fake.saved = ["PondHouse"]
        monkeypatch.setattr(netctl, "_run", fake.run)
        monkeypatch.setenv("WQM1_PORTAL_MODE_FILE", str(tmp_path / "portal-mode"))
        monkeypatch.setenv("WQM1_STATUS_FILE", str(tmp_path / "wqm1-status.txt"))
        result = netctl.retry_saved_station(SETUP_SSID, None, sleep=lambda _s: None)
        assert result == {"skipped": "hotspot not up"}
        assert not any(c[1:3] == ["connection", "up"] for c in fake.calls)

    def test_power_cycle_raises_the_setup_network_when_the_saved_station_is_dead(
        self, monkeypatch, tmp_path
    ):
        fake = FakeNm()
        fake.ap = False
        fake.saved = ["PondHouse"]
        fake.station_up_rc = 4
        _t, clock, sleep = _clock()
        monkeypatch.setattr(netctl, "_run", fake.run)
        monkeypatch.setenv("WQM1_PORTAL_MODE_FILE", str(tmp_path / "portal-mode"))
        monkeypatch.setenv("WQM1_STATUS_FILE", str(tmp_path / "wqm1-status.txt"))
        result = netctl.ensure_reachable(SETUP_SSID, None, grace_s=5, sleep=sleep, clock=clock)
        assert result["mode"] == "ap"
        assert result["ap"] is True
        assert fake.ap is True

    def test_wifi_retry_timer_is_five_minutes(self):
        text = Path("systemd/bluesignal-wifi-retry.timer").read_text()
        assert "OnUnitInactiveSec=5min" in text
        assert "OnBootSec=6min" in text


class TestReadOnlyFilesystem:
    def test_atomic_write_survives_directory_fsync_failure(self, tmp_path, monkeypatch):
        dest = tmp_path / "config.yaml"
        real_open = os.open

        def open_dir(path, flags, *args):
            if Path(path) == dest.parent:
                raise OSError("Invalid argument")
            return real_open(path, flags, *args)

        monkeypatch.setattr(os, "open", open_dir)
        atomic_write_text(dest, "cloud_enabled: true\n")
        assert dest.read_text() == "cloud_enabled: true\n"

    def test_join_state_write_failure_does_not_raise(self, monkeypatch, tmp_path):
        monkeypatch.setattr(
            join,
            "atomic_write_text",
            lambda *a, **k: (_ for _ in ()).throw(OSError("Read-only file system")),
        )
        join.ensure_state_dir()
        join._write_state({"state": "joining", "ssid": "PondHouse"})


class TestClockNotSet:
    def test_unsynced_clock_is_stamped_on_the_reading_not_dropped(self, mock_hardware):
        worker = SamplingWorker(
            make_settings(),
            sensors={
                "temperature": FakeSensor(21.5),
                "ph": FakeSensor(7.2),
                "tds": FakeSensor(340.0),
                "turbidity": FakeSensor(3.0),
            },
            db=FakeDB(),
            rules=None,
            relays=SimpleNamespace(get_state_bitmask=lambda: 0),
            leds=None,
            health=SimpleNamespace(update_last_seen=lambda: None),
            state=StateStore(),
        )
        worker.step()
        assert worker._db.readings[0]["clock_source"] == "unsynced"

    def test_register_200_without_api_key_stays_retryable(self, tmp_path, monkeypatch):
        _write_seed(tmp_path)
        _patch_register_http(monkeypatch, 200, {"ok": True})
        state = attempt_register(
            api_base="https://example.test/app", config_path=str(tmp_path / "c.yaml")
        )
        assert state["status"] == "error"
        assert state["last_code"] == "missing_api_key"
        assert load_http_key() == ""


class TestCloudUnreachable:
    def test_register_5xx_stays_pending(self, tmp_path, monkeypatch):
        _write_seed(tmp_path)
        _patch_register_http(monkeypatch, 503, {"error": "unavailable"})
        state = attempt_register(api_base="https://example.test/app")
        assert state["status"] == "pending"
        assert state["last_http"] == 503

    def test_kick_register_swallows_exceptions(self, monkeypatch):
        monkeypatch.setattr(
            "cloud.register.attempt_register",
            lambda **_k: (_ for _ in ()).throw(RuntimeError("dns")),
        )
        state = kick_register(api_base="https://example.test/app")
        assert state["status"] == "pending"

    def test_heartbeat_and_sync_idle_without_a_device_key(self, mock_hardware):
        synced: list[int] = []
        cloud = SimpleNamespace(
            _api_key="",
            sync_readings=lambda db: synced.append(1) or 1,
            send_heartbeat=lambda p: True,
        )
        settings = make_settings(cloud_enabled=True)
        CloudSyncWorker(settings, cloud, FakeDB()).step()
        assert synced == []
        hb = HeartbeatWorker(
            settings,
            cloud,
            FakeDB(),
            SimpleNamespace(build_heartbeat=lambda **k: {"uptimeS": 1}),
            StateStore(),
            config_version_provider=lambda: None,
        )
        assert hb.send_now() is False

    def test_heartbeat_401_clears_the_device_key(self, tmp_path, monkeypatch):
        _write_seed(tmp_path)
        store_http_key("issuedkey0123456789ab")

        def urlopen(req, timeout=None):
            raise HTTPError(req.full_url, 401, "Unauthorized", {}, None)

        monkeypatch.setattr("urllib.request.urlopen", urlopen)
        client = CloudClient(
            device_id="BS-WQM1-00aabbccddee",
            ingest_url="https://example.test/ingestReading",
            command_url="https://example.test/deviceCommands",
            api_base="https://example.test/app",
            api_key="issuedkey0123456789ab",
            fw_version="2.4.0",
            max_retries=1,
        )
        client._sleep = lambda *_: None
        assert client.send_heartbeat({"uptimeS": 1}) is False
        assert client._api_key == ""
        assert load_http_key() == ""
        assert load_register_state().get("last_code") == "key_revoked"


class TestDuplicateClaimAndReflash:
    def test_reflash_new_identity_key_stops_on_pk_conflict(self, tmp_path, monkeypatch):
        _write_seed(tmp_path)
        first_pk = public_key_b64url()
        private_key_path().unlink()
        ensure_keypair()
        second_pk = public_key_b64url()
        assert first_pk != second_pk
        seed_after = private_key_path().read_bytes()
        _patch_register_http(monkeypatch, 409, {"code": "pk_conflict"})
        state = attempt_register(api_base="https://example.test/app")
        assert state["status"] == "conflict"
        assert state["last_code"] == "pk_conflict"
        assert load_http_key() == ""
        assert private_key_path().read_bytes() == seed_after
        again = attempt_register(api_base="https://example.test/app")
        assert again["status"] == "conflict"

    def test_register_worker_does_not_retry_a_conflict(self, tmp_path, monkeypatch):
        store_register_state({"status": "conflict", "last_code": "pk_conflict"})
        calls: list[int] = []
        monkeypatch.setattr(
            "app.workers.attempt_register",
            lambda **_k: calls.append(1) or {"status": "conflict"},
        )
        worker = DeviceRegisterWorker(lambda: object(), config_path=str(tmp_path / "c.yaml"))
        worker.step()
        assert calls == []
        assert worker.interval_s() == 3600.0

    def test_register_worker_hands_the_http_key_to_cloud(self, tmp_path, monkeypatch):
        _write_seed(tmp_path)
        store_register_state({"status": "pending", "next_attempt_unix": 0})
        keys: list[str] = []
        monkeypatch.setattr(
            "app.workers.attempt_register",
            lambda **_k: store_http_key("issuedkey0123456789ab") or {"status": "registered"},
        )
        worker = DeviceRegisterWorker(
            lambda: SimpleNamespace(cloud_api_base="https://example.test/app"),
            config_path=str(tmp_path / "c.yaml"),
            on_api_key=keys.append,
        )
        worker.step()
        assert keys == ["issuedkey0123456789ab"]

    def test_register_worker_attaches_key_registered_by_setup_page(self, tmp_path, monkeypatch):
        # The setup page kicks registration in another process. When that wins,
        # this worker must still hand the persisted key to CloudClient (once),
        # or heartbeat/ingest/commands idle while OTA keeps polling.
        store_http_key("issuedkey0123456789ab")
        store_register_state({"status": "registered"})
        keys: list[str] = []
        calls: list[int] = []
        monkeypatch.setattr(
            "app.workers.attempt_register",
            lambda **_k: calls.append(1) or {"status": "registered"},
        )
        worker = DeviceRegisterWorker(
            lambda: SimpleNamespace(cloud_api_base="https://example.test/app"),
            config_path=str(tmp_path / "c.yaml"),
            on_api_key=keys.append,
        )
        worker.step()
        worker.step()
        assert keys == ["issuedkey0123456789ab"]
        assert calls == []


class TestFactoryResetPath:
    def test_production_firmware_has_no_factory_reset_route(self):
        setup = Path("src/service_window/routes/setup.py").read_text()
        app = Path("src/service_window/app.py").read_text()
        assert "factory_reset" not in setup
        assert "factory_reset" not in app
        demo = Path("scripts/demo-unit.py").read_text()
        assert "--reset" in demo


class TestMissingProbes:
    def test_undeclared_probes_do_not_store_a_row(self, mock_hardware):
        db = FakeDB()
        worker = SamplingWorker(
            make_settings(),
            sensors={},
            db=db,
            rules=None,
            relays=SimpleNamespace(get_state_bitmask=lambda: 0),
            leds=None,
            health=SimpleNamespace(update_last_seen=lambda: None),
            state=StateStore(),
        )
        worker.step()
        worker.step()
        assert db.readings == []

    def test_hardware_note_is_the_reason_not_no_probes_declared(self, mock_hardware, caplog):
        db = FakeDB()
        worker = SamplingWorker(
            make_settings(),
            sensors={},
            db=db,
            rules=None,
            relays=SimpleNamespace(get_state_bitmask=lambda: 0),
            leds=None,
            health=SimpleNamespace(update_last_seen=lambda: None),
            state=StateStore(),
        )
        worker.hardware_note = "ADC missing at 0x48"
        caplog.set_level(logging.ERROR)
        worker.step()
        assert db.readings == []
        assert "ADC missing at 0x48" in caplog.text
        assert "No probes declared fitted" not in caplog.text


class TestOtaHoldAndMidApply:
    def test_download_failure_reports_failed_and_keeps_current(self, tmp_path):
        env = Env(tmp_path)
        bundle = make_bundle(tmp_path)

        class BoomDownload(FakeOpener):
            def __call__(self, req, timeout=None):
                if req.full_url == DOWNLOAD_URL:
                    raise OSError("connection reset")
                return super().__call__(req, timeout)

        opener = BoomDownload(poll_data=make_target(bundle), bundle_path=bundle)
        assert env.agent(opener).check_and_apply() == "failed"
        assert env.current_release() == "2.0.0"
        assert opener.reports[-1]["phase"] == "failed"
        assert "download failed" in opener.reports[-1]["error"]

    def test_power_loss_mid_apply_rolls_back_to_the_previous_release(self, tmp_path):
        env = Env(tmp_path)
        new_release = env.releases / "2.1.0"
        (new_release / "src").mkdir(parents=True)
        (new_release / "VERSION").write_text("2.1.0\n")
        tmp = env.root / "current.tmp"
        os.symlink(str(new_release), str(tmp))
        os.replace(str(tmp), str(env.root / "current"))
        (env.state_dir / "ota-state.json").write_text(
            json.dumps(
                {
                    "phase": "applying",
                    "version": "2.1.0",
                    "previous": os.path.realpath(env.releases / "2.0.0"),
                    "startedAt": "2026-07-08T00:00:00Z",
                }
            )
        )
        opener = FakeOpener(poll_data=None)
        assert env.agent(opener).recover_incomplete_apply() == "rolled_back"
        assert env.current_release() == "2.0.0"
        assert "interrupted" in opener.reports[-1]["error"]

    def test_ota_enabled_false_is_the_hold(self):
        text = Path("docs/ota-hold.md").read_text()
        assert "ota_enabled: false" in text
        assert "no over-the-air release reaches a field unit" in text.lower()


class TestWifiSetupKeepsCommissioning:
    def test_keys_site_calibration_and_readings_are_untouched(self, tmp_path, monkeypatch):
        ensure_keypair()
        store_http_key("bench-device-key-32chars-long!!")
        store_register_state({"status": "registered", "device_id": VECTOR_DEVICE_ID})
        config = tmp_path / "config.yaml"
        config.write_text(
            "site_id: pond-house\nservice_window:\n  setup_completed: true\n",
            encoding="utf-8",
        )
        cal = tmp_path / "calibration.yaml"
        cal.write_text("ph_v_at_4: 1.04\nph_v_at_7: 1.50\n", encoding="utf-8")
        db = tmp_path / "wqm1.db"
        db.write_bytes(b"SQLite format 3\x00readings-stay")

        key_before = private_key_path().read_bytes()
        http_before = load_http_key()
        register_before = load_register_state()
        config_before = config.read_text(encoding="utf-8")
        cal_before = cal.read_text(encoding="utf-8")
        db_before = db.read_bytes()

        monkeypatch.setattr(
            netctl,
            "saved_wifi",
            lambda iface="wlan0": [{"name": "PondHouse", "ssid": "PondHouse"}],
        )
        monkeypatch.setattr(netctl, "start_ap", lambda *a, **k: {"ok": True, "ssid": SETUP_SSID})
        monkeypatch.setattr(netctl, "stop_ap", lambda *a, **k: {"ok": True})
        monkeypatch.setattr(netctl, "station_connected", lambda iface="wlan0": False)
        monkeypatch.setattr(netctl, "ap_active", lambda iface="wlan0": True)
        monkeypatch.setattr(
            netctl,
            "_retry_profiles",
            lambda *a, **k: ({"ok": True, "mode": "station"}, ""),
        )
        monkeypatch.setattr(wifi_change, "ensure_portal_service", lambda: {"ok": True})
        monkeypatch.setattr(join_service, "ensure_join_service", lambda: {"ok": True})

        planned = wifi_change.request_wifi_setup()
        assert planned["ssid"] == ap_name()
        assert "password" not in planned
        session = wifi_change.session_path().read_text(encoding="utf-8")
        assert "password" not in session
        assert "hunter" not in session

        opened = wifi_change.begin_wifi_setup(watch=False)
        assert opened.get("ok") is True
        restored = wifi_change.restore_previous_wifi(sleep=lambda _s: None)
        assert restored.get("ok") is True

        assert private_key_path().read_bytes() == key_before
        assert load_http_key() == http_before
        assert load_register_state() == register_before
        assert config.read_text(encoding="utf-8") == config_before
        assert cal.read_text(encoding="utf-8") == cal_before
        assert db.read_bytes() == db_before
        assert "setup_completed: true" in config_before

    def test_timeout_reconnects_to_the_saved_network(self, monkeypatch, tmp_path):
        fake = FakeNm()
        fake.saved = ["PondHouse"]
        fake.station_up_rc = 0
        monkeypatch.setattr(netctl, "_run", fake.run)
        monkeypatch.setattr(wifi_change, "ensure_portal_service", lambda: {"ok": True})
        monkeypatch.setattr(join_service, "ensure_join_service", lambda: {"ok": True})
        wifi_change.request_wifi_setup()
        opened = wifi_change.begin_wifi_setup(watch=False)
        assert opened.get("ok") is True
        assert fake.ap is True
        assert wifi_change.session_holds_ap() is True
        skipped = netctl.retry_saved_station(SETUP_SSID, None, sleep=lambda _s: None)
        assert skipped == {"skipped": "wifi_setup session"}
        assert fake.ap is True

        row = wifi_change.read_session()
        row["deadline"] = 0
        wifi_change._write_session(row)
        assert wifi_change.session_holds_ap() is False
        ended = wifi_change.watch_wifi_setup(sleep=lambda _s: None, clock=lambda: 1.0, poll_s=0)
        assert ended in {"joined", "expired"}
        assert fake.ap is False
        assert fake.station is True
