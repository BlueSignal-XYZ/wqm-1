"""Zero-touch LoRaWAN OTAA: Cloud credentials persist and trigger join."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import yaml

from cloud.lorawan_provision import (
    LorawanCredentials,
    accept_cloud_dev_eui,
    apply_to_mac,
    extract_lorawan_credentials,
    persist_from_cloud_payload,
    restore_cloud_dev_eui,
)
from tests.test_device_onboarding_v2 import _write_seed
from tests.test_field_commissioning import FIRMWARE_REGISTER_ALWAYS


class TestExtractLorawanCredentials:
    def test_claim_shaped_body(self):
        creds = extract_lorawan_credentials(
            {
                "success": True,
                "data": {
                    "device_id": "BS-WQM1-00004b2d47fe",
                    "api_key": "issuedkey0123456789ab",
                    "app_key": "aabbccddeeff00112233445566778899",
                    "join_eui": "70b3d57ed0000001",
                    "dev_eui": "feffff00000000aa",
                },
            }
        )
        assert creds == LorawanCredentials(
            app_key="aabbccddeeff00112233445566778899",
            app_eui="70B3D57ED0000001",
            dev_eui="FEFFFF00000000AA",
            lora_sub_band=None,
        )

    def test_heartbeat_camel_case_and_sub_band(self):
        creds = extract_lorawan_credentials(
            {
                "appKey": "0123456789abcdef0123456789abcdef",
                "appEui": "70B3D57ED0000001",
                "devEui": "FEFFFF00000000BB",
                "lora_sub_band": 2,
            }
        )
        assert creds is not None
        assert creds.app_key == "0123456789abcdef0123456789abcdef"
        assert creds.app_eui == "70B3D57ED0000001"
        assert creds.dev_eui == "FEFFFF00000000BB"
        assert creds.lora_sub_band == 2

    def test_zero_app_key_is_absent(self):
        body = {"app_key": "0" * 32, "join_eui": "70B3D57ED0000001"}
        assert extract_lorawan_credentials(body) is None

    def test_missing_app_key_is_absent(self):
        assert extract_lorawan_credentials({"dev_eui": "FEFFFF0000000001"}) is None

    def test_marketplace_pending_sibling_lorawan(self):
        """GET .../commands/pending (marketplace PR #1909) nests OTAA under lorawan."""
        creds = extract_lorawan_credentials(
            {
                "success": True,
                "commands": [],
                "lorawan": {
                    "dev_eui": "0018B2004B2D47FE",
                    "join_eui": "70B3D57ED0000001",
                    "app_eui": "70B3D57ED0000001",
                    "app_key": "aabbccddeeff00112233445566778899",
                },
            }
        )
        assert creds == LorawanCredentials(
            app_key="aabbccddeeff00112233445566778899",
            app_eui="70B3D57ED0000001",
            dev_eui="0018B2004B2D47FE",
            lora_sub_band=None,
        )

    def test_marketplace_register_nested_data(self):
        """POST /v2/devices/register 200 spreads OTAA on data and nests lorawan."""
        creds = extract_lorawan_credentials(
            {
                "success": True,
                "data": {
                    "deviceId": "BS-WQM1-00004b2d47fe",
                    "status": "active",
                    "api_key": "issuedkey0123456789ab",
                    "dev_eui": "0018B2004B2D47FE",
                    "join_eui": "70B3D57ED0000001",
                    "app_eui": "70B3D57ED0000001",
                    "app_key": "aabbccddeeff00112233445566778899",
                    "lorawan": {
                        "dev_eui": "0018B2004B2D47FE",
                        "join_eui": "70B3D57ED0000001",
                        "app_eui": "70B3D57ED0000001",
                        "app_key": "aabbccddeeff00112233445566778899",
                    },
                },
            }
        )
        assert creds is not None
        assert creds.app_key == "aabbccddeeff00112233445566778899"
        assert creds.app_eui == "70B3D57ED0000001"
        assert creds.dev_eui == "0018B2004B2D47FE"

    def test_marketplace_heartbeat_spreads_and_nests(self):
        creds = extract_lorawan_credentials(
            {
                "success": True,
                "dev_eui": "0018B2004B2D47FE",
                "join_eui": "70B3D57ED0000001",
                "app_eui": "70B3D57ED0000001",
                "app_key": "aabbccddeeff00112233445566778899",
                "lorawan": {
                    "dev_eui": "0018B2004B2D47FE",
                    "join_eui": "70B3D57ED0000001",
                    "app_eui": "70B3D57ED0000001",
                    "app_key": "aabbccddeeff00112233445566778899",
                },
            }
        )
        assert creds is not None
        assert creds.app_key == "aabbccddeeff00112233445566778899"
        assert creds.app_eui == "70B3D57ED0000001"


class TestAcceptCloudDevEui:
    def test_provisioned_identity_never_replaced(self):
        assert not accept_cloud_dev_eui(
            "FEFFFF0000000001",
            current="0018B2004B2D47FE",
            joined=False,
            source="provisioned",
        )

    def test_joined_session_keeps_a_different_eui(self):
        assert not accept_cloud_dev_eui(
            "FEFFFF0000000001",
            current="0018B2004B2D47FE",
            joined=True,
            source="derived",
        )

    def test_same_value_is_always_ok(self):
        assert accept_cloud_dev_eui(
            "0018B2004B2D47FE",
            current="0018b2004b2d47fe",
            joined=True,
            source="derived",
        )

    def test_fresh_card_accepts_cloud_assigned_test_range(self):
        assert accept_cloud_dev_eui(
            "FEFFFF00000000AA",
            current="0018B2004B2D47FE",
            joined=False,
            source="derived",
        )


class TestPersistAndApply:
    def test_persist_writes_config_and_does_not_need_installer_file(self, tmp_path, monkeypatch):
        from utils.identity import IDENTITY_FILE_ENV, get_dev_eui_hex

        monkeypatch.setenv(IDENTITY_FILE_ENV, str(tmp_path / "missing.json"))
        cfg = tmp_path / "config.yaml"
        cfg.write_text("cloud_enabled: true\n")
        creds = persist_from_cloud_payload(
            {
                "app_key": "aabbccddeeff00112233445566778899",
                "join_eui": "70B3D57ED0000001",
                "dev_eui": "FEFFFF00000000AA",
                "lora_sub_band": 2,
            },
            config_path=str(cfg),
            current_dev_eui=get_dev_eui_hex(),
            joined=False,
        )
        assert creds is not None
        written = yaml.safe_load(cfg.read_text())
        assert written["app_key"] == "aabbccddeeff00112233445566778899"
        assert written["app_eui"] == "70B3D57ED0000001"
        assert written["lora_sub_band"] == 2
        assert written["lora_enabled"] is True
        restore_cloud_dev_eui()
        assert get_dev_eui_hex() == "FEFFFF00000000AA"

    def test_provisioned_file_keeps_its_dev_eui(self, tmp_path, monkeypatch):
        import json

        from utils.identity import IDENTITY_FILE_ENV, get_dev_eui_hex, set_runtime_dev_eui

        ident = tmp_path / "id.json"
        ident.write_text(json.dumps({"serial": "WQM-10001", "dev_eui": "feffff0000000001"}))
        monkeypatch.setenv(IDENTITY_FILE_ENV, str(ident))
        set_runtime_dev_eui(None)
        cfg = tmp_path / "config.yaml"
        cfg.write_text("{}\n")
        persist_from_cloud_payload(
            {
                "app_key": "aabbccddeeff00112233445566778899",
                "dev_eui": "0018B200FFFFFFFF",
            },
            config_path=str(cfg),
            current_dev_eui=get_dev_eui_hex(),
            joined=False,
        )
        assert get_dev_eui_hex() == "FEFFFF0000000001"

    def test_apply_to_mac_forgets_session_and_installs_keys(self, mock_hardware):
        from radio.lorawan import LoRaWANMAC, LoRaWANSession

        mac = LoRaWANMAC(MagicMock(), bytes(8), bytes(8), bytes(16))
        mac._session = LoRaWANSession(joined=True)
        creds = LorawanCredentials(
            app_key="aabbccddeeff00112233445566778899",
            app_eui="70B3D57ED0000001",
            dev_eui="FEFFFF00000000AA",
            lora_sub_band=2,
        )
        assert apply_to_mac(mac, creds, current_dev_eui="0018B20000000000", joined=False) is True
        assert mac.has_otaa_key()
        assert mac.session.joined is False
        assert mac._app_key == bytes.fromhex("aabbccddeeff00112233445566778899")
        assert mac._app_eui == bytes.fromhex("70B3D57ED0000001")
        assert mac._dev_eui == bytes.fromhex("FEFFFF00000000AA")
        assert mac._sub_band == 2

    def test_joined_session_does_not_swap_dev_eui(self, mock_hardware):
        from radio.lorawan import LoRaWANMAC, LoRaWANSession

        original = bytes.fromhex("0018B2004B2D47FE")
        mac = LoRaWANMAC(MagicMock(), original, bytes(8), bytes(16))
        mac._session = LoRaWANSession(joined=True)
        creds = LorawanCredentials(
            app_key="aabbccddeeff00112233445566778899",
            dev_eui="FEFFFF00000000AA",
        )
        apply_to_mac(mac, creds, current_dev_eui="0018B2004B2D47FE", joined=True)
        assert mac.dev_eui == original
        assert mac.has_otaa_key()
        assert mac.session.joined is False  # new AppKey still forces a rejoin

    def test_apply_waits_out_an_in_flight_join(self, mock_hardware):
        import threading

        from radio.lorawan import LoRaWANMAC

        started = threading.Event()
        release = threading.Event()

        class _SlowRadio:
            def send(self, *_a, **_k):
                started.set()
                release.wait(2.0)
                return False

            def receive(self, *_a, **_k):
                return None

            def set_tx_config(self, *_a, **_k):
                return None

            def set_rx_config(self, *_a, **_k):
                return None

        mac = LoRaWANMAC(_SlowRadio(), bytes(8), bytes(8), bytes(16))
        join_thread = threading.Thread(target=lambda: mac.join(timeout_s=1.0))
        join_thread.start()
        assert started.wait(1.0)
        applied = []

        def apply():
            applied.append(mac.apply_otaa_credentials(app_key=bytes.fromhex("aa" * 16)))

        apply_thread = threading.Thread(target=apply)
        apply_thread.start()
        apply_thread.join(0.2)
        assert apply_thread.is_alive()
        release.set()
        join_thread.join(2.0)
        apply_thread.join(2.0)
        assert not apply_thread.is_alive()
        assert applied == [True]
        assert mac.has_otaa_key()


class TestRegisterDeliversCredentials:
    def test_register_200_persists_lora_without_installer_typing(self, tmp_path, monkeypatch):
        from cloud.register import attempt_register

        _write_seed(tmp_path)
        cfg = tmp_path / "config.yaml"
        cfg.write_text("cloud_enabled: true\n")

        class _Resp:
            status = 200

            def read(self):
                return (
                    b'{"api_key":"issuedkey0123456789ab",'
                    b'"app_key":"aabbccddeeff00112233445566778899",'
                    b'"join_eui":"70B3D57ED0000001",'
                    b'"dev_eui":"FEFFFF00000000AA"}'
                )

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _Resp())
        state = attempt_register(api_base="https://example.test/app", config_path=str(cfg))
        assert state["status"] == "registered"
        written = yaml.safe_load(cfg.read_text())
        assert written["app_key"] == "aabbccddeeff00112233445566778899"
        assert written["app_eui"] == "70B3D57ED0000001"
        assert written["api_key"] == "issuedkey0123456789ab"

    def test_register_200_marketplace_nested_data_persists_lora(self, tmp_path, monkeypatch):
        from cloud.register import attempt_register

        _write_seed(tmp_path)
        cfg = tmp_path / "config.yaml"
        cfg.write_text("cloud_enabled: true\n")
        body = {
            "success": True,
            "data": {
                "deviceId": "BS-WQM1-00004b2d47fe",
                "status": "active",
                "api_key": "issuedkey0123456789ab",
                "dev_eui": "0018B2004B2D47FE",
                "join_eui": "70B3D57ED0000001",
                "app_eui": "70B3D57ED0000001",
                "app_key": "aabbccddeeff00112233445566778899",
                "lorawan": {
                    "dev_eui": "0018B2004B2D47FE",
                    "join_eui": "70B3D57ED0000001",
                    "app_eui": "70B3D57ED0000001",
                    "app_key": "aabbccddeeff00112233445566778899",
                },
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
        state = attempt_register(api_base="https://example.test/app", config_path=str(cfg))
        assert state["status"] == "registered"
        written = yaml.safe_load(cfg.read_text())
        assert written["app_key"] == "aabbccddeeff00112233445566778899"
        assert written["app_eui"] == "70B3D57ED0000001"

    def test_register_does_not_replace_joined_dev_eui(self, tmp_path, monkeypatch):
        from cloud.register import attempt_register
        from utils.identity import IDENTITY_FILE_ENV, get_dev_eui_hex, set_runtime_dev_eui

        monkeypatch.setenv(IDENTITY_FILE_ENV, str(tmp_path / "missing.json"))
        monkeypatch.setattr("utils.identity.get_pi_serial", lambda: "100000004b2d47fe")
        set_runtime_dev_eui(None)
        _write_seed(tmp_path)
        cfg = tmp_path / "config.yaml"
        cfg.write_text("cloud_enabled: true\n")

        class _Resp:
            status = 200

            def read(self):
                return (
                    b'{"api_key":"issuedkey0123456789ab",'
                    b'"app_key":"aabbccddeeff00112233445566778899",'
                    b'"join_eui":"70B3D57ED0000001",'
                    b'"dev_eui":"FEFFFF00000000AA"}'
                )

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _Resp())
        state = attempt_register(
            api_base="https://example.test/app",
            config_path=str(cfg),
            joined=True,
        )
        assert state["status"] == "registered"
        written = yaml.safe_load(cfg.read_text())
        assert written["app_key"] == "aabbccddeeff00112233445566778899"
        from cloud.lorawan_provision import restore_cloud_dev_eui

        restore_cloud_dev_eui()
        assert get_dev_eui_hex() == "0018B2004B2D47FE"

    def test_register_reads_joined_after_http(self, tmp_path, monkeypatch):
        """A join that finishes during POST /register must keep the radio DevEUI."""
        from cloud.register import attempt_register
        from utils.identity import IDENTITY_FILE_ENV, get_dev_eui_hex, set_runtime_dev_eui

        monkeypatch.setenv(IDENTITY_FILE_ENV, str(tmp_path / "missing.json"))
        monkeypatch.setattr("utils.identity.get_pi_serial", lambda: "100000004b2d47fe")
        set_runtime_dev_eui(None)
        _write_seed(tmp_path)
        cfg = tmp_path / "config.yaml"
        cfg.write_text("cloud_enabled: true\n")
        joined = {"value": False}

        class _Resp:
            status = 200

            def read(self):
                joined["value"] = True
                return (
                    b'{"api_key":"issuedkey0123456789ab",'
                    b'"app_key":"aabbccddeeff00112233445566778899",'
                    b'"join_eui":"70B3D57ED0000001",'
                    b'"dev_eui":"FEFFFF00000000AA"}'
                )

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _Resp())
        state = attempt_register(
            api_base="https://example.test/app",
            config_path=str(cfg),
            joined=False,
            joined_provider=lambda: joined["value"],
        )
        assert state["status"] == "registered"
        written = yaml.safe_load(cfg.read_text())
        assert written["app_key"] == "aabbccddeeff00112233445566778899"
        restore_cloud_dev_eui()
        assert get_dev_eui_hex() == "0018B2004B2D47FE"

    def test_register_worker_does_not_snapshot_joined_before_http(self, tmp_path, monkeypatch):
        from app.workers import DeviceRegisterWorker
        from utils.identity import IDENTITY_FILE_ENV, get_dev_eui_hex, set_runtime_dev_eui

        monkeypatch.setenv(IDENTITY_FILE_ENV, str(tmp_path / "missing.json"))
        monkeypatch.setattr("utils.identity.get_pi_serial", lambda: "100000004b2d47fe")
        set_runtime_dev_eui(None)
        _write_seed(tmp_path)
        cfg = tmp_path / "config.yaml"
        cfg.write_text("cloud_enabled: true\n")
        joined = {"value": False}

        class _Resp:
            status = 200

            def read(self):
                joined["value"] = True
                return (
                    b'{"api_key":"issuedkey0123456789ab",'
                    b'"app_key":"aabbccddeeff00112233445566778899",'
                    b'"join_eui":"70B3D57ED0000001",'
                    b'"dev_eui":"FEFFFF00000000AA"}'
                )

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _Resp())
        worker = DeviceRegisterWorker(
            lambda: SimpleNamespace(cloud_api_base="https://example.test/app"),
            config_path=str(cfg),
            joined_provider=lambda: joined["value"],
        )
        worker.step()
        restore_cloud_dev_eui()
        assert get_dev_eui_hex() == "0018B2004B2D47FE"


class TestPendingPollDeliversCredentials:
    def test_empty_commands_still_applies_sibling_lorawan(
        self, tmp_path, monkeypatch, mock_hardware
    ):
        from app.state import StateStore
        from app.workers import CommandWorker
        from cloud.client import CloudClient
        from radio.lorawan import LoRaWANMAC
        from utils.identity import get_dev_eui_hex

        cfg = tmp_path / "config.yaml"
        cfg.write_text("lora_enabled: true\n")
        mac = LoRaWANMAC(MagicMock(), bytes.fromhex("0018B2004B2D47FE"), bytes(8), bytes(16))
        joins: list[bool] = []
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
        written = yaml.safe_load(cfg.read_text())
        assert written["app_key"] == "aabbccddeeff00112233445566778899"
        assert written["app_eui"] == "70B3D57ED0000001"
        assert mac.has_otaa_key()
        assert mac.session.joined is False


class TestJoinWaitsForAppKey:
    def test_radio_worker_does_not_join_on_zero_key(self, mock_hardware):
        from main import _JoiningRadioWorker
        from radio.lorawan import LoRaWANMAC
        from utils.config import Settings

        mac = LoRaWANMAC(MagicMock(), bytes(8), bytes(8), bytes(16))
        assert not mac.has_otaa_key()
        worker = _JoiningRadioWorker(
            lambda: Settings(),
            mac,
            None,
            MagicMock(),
            None,
            None,
            MagicMock(),
            MagicMock(),
            lambda: None,
            lambda r: b"",
            1,
        )
        worker.step()
        assert mac.session.joined is False

    def test_notify_otaa_ready_resets_backoff_and_joins(self, mock_hardware):
        from main import _JoiningRadioWorker
        from utils.config import Settings

        lorawan = MagicMock()
        lorawan.session.joined = False
        lorawan.has_otaa_key.return_value = True
        lorawan.join.return_value = True
        worker = _JoiningRadioWorker(
            lambda: Settings(),
            lorawan,
            None,
            MagicMock(),
            None,
            None,
            MagicMock(),
            MagicMock(),
            lambda: None,
            lambda r: b"",
            1,
        )
        worker._join_attempts = 9
        worker.notify_otaa_ready()
        assert worker._join_attempts == 0
        worker.step()
        assert lorawan.join.called

    def test_notify_otaa_ready_unblocks_idle(self, mock_hardware):
        import threading

        from main import _JoiningRadioWorker
        from utils.config import Settings

        worker = _JoiningRadioWorker(
            lambda: Settings(),
            MagicMock(),
            None,
            MagicMock(),
            None,
            None,
            MagicMock(),
            MagicMock(),
            lambda: None,
            lambda r: b"",
            1,
        )
        stop = threading.Event()
        started = threading.Event()

        def idle():
            started.set()
            worker._idle(stop, 30.0)

        thread = threading.Thread(target=idle)
        thread.start()
        assert started.wait(1.0)
        worker.notify_otaa_ready()
        thread.join(2.0)
        assert not thread.is_alive()


class TestFreshCardStillReportsIds:
    """The identity half of zero-touch: first-boot register still carries both ids."""

    def test_register_body_has_device_id_and_dev_eui(self, tmp_path, monkeypatch):
        from cloud.register import build_register_body
        from utils.identity import IDENTITY_FILE_ENV, get_dev_eui_hex, get_device_id

        monkeypatch.setenv(IDENTITY_FILE_ENV, str(tmp_path / "missing.json"))
        monkeypatch.setattr("utils.identity.get_pi_serial", lambda: "100000004b2d47fe")
        _write_seed(tmp_path)
        body = build_register_body(fw="2.4.0", ts=1)
        assert body["device_id"] == get_device_id() == "BS-WQM1-00004b2d47fe"
        assert body["dev_eui"] == get_dev_eui_hex() == "0018B2004B2D47FE"
        assert set(body) == FIRMWARE_REGISTER_ALWAYS
