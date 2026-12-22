"""SD-card Unit ID override: one bench Pi, many cards, no unlink on swap."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from utils import device_keys, identity

LIVE_PI_SERIAL = "10000000a92e4e7d"
LIVE_UNIT_ID = "BS-WQM1-0000a92e4e7d"
LIVE_DEV_EUI = "0018B200A92E4E7D"
LIVE_SSID = "BlueSignal Setup 4E7D"
PI_SERIAL = "10000000abcdef01"


@pytest.fixture
def card(tmp_path, monkeypatch):
    """A fresh SD card on a known Pi. No factory identity file."""
    monkeypatch.setattr(identity, "get_pi_serial", lambda: PI_SERIAL)
    monkeypatch.setenv(identity.IDENTITY_FILE_ENV, str(tmp_path / "missing.json"))
    monkeypatch.setenv("BLUESIGNAL_STATE_DIR", str(tmp_path / "state"))
    return tmp_path


def _write_boot_override(text: str) -> Path:
    path = Path(identity.BOOT_UNIT_ID_OVERRIDE_PATHS[0])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


class TestDefaultPiSerial:
    def test_live_field_unit_stays_tied_to_hardware(self, card, monkeypatch):
        monkeypatch.setattr(identity, "get_pi_serial", lambda: LIVE_PI_SERIAL)
        assert identity.get_device_id() == LIVE_UNIT_ID
        assert identity.get_device_id() == identity.get_derived_id(LIVE_PI_SERIAL)
        assert identity.get_dev_eui_hex() == LIVE_DEV_EUI
        assert identity.ap_name() == LIVE_SSID
        assert identity.cloud_claim_url().endswith(LIVE_UNIT_ID)
        assert identity.host_name() == "wqm1-4e7d"
        assert identity.identity_source() == "derived"
        assert identity.read_unit_id_override() is None

    def test_derived_id_format_is_unchanged(self, card):
        assert identity.get_device_id() == "BS-WQM1-0000abcdef01"
        assert identity.get_dev_eui_hex() == "0018B200ABCDEF01"
        assert identity.ap_name() == "BlueSignal Setup EF01"


class TestOverrideFiles:
    def test_boot_file_override_beats_pi_serial(self, card):
        _write_boot_override("BS-WQM1-AABBCCDDEEFF\n")
        assert identity.get_device_id() == "BS-WQM1-aabbccddeeff"
        assert identity.get_dev_eui_hex() == "0018B200CCDDEEFF"
        assert identity.ap_name() == "BlueSignal Setup EEFF"
        assert identity.identity_source() == "override"
        assert identity.cloud_claim_url().endswith("BS-WQM1-aabbccddeeff")

    def test_persistent_override_beats_boot_file(self, card):
        _write_boot_override("BS-WQM1-111111111111\n")
        identity.write_unit_id_override("BS-WQM1-222222222222")
        assert identity.get_device_id() == "BS-WQM1-222222222222"
        assert identity.get_dev_eui_hex() == "0018B20022222222"
        assert identity.ap_name() == "BlueSignal Setup 2222"

    def test_invalid_override_is_ignored(self, card, caplog):
        import logging

        _write_boot_override("WQM-10001\n")
        identity.persistent_unit_id_override_path().parent.mkdir(parents=True, exist_ok=True)
        identity.persistent_unit_id_override_path().write_text("not-a-unit-id\n")
        with caplog.at_level(logging.WARNING, logger="wqm1.identity"):
            assert identity.read_unit_id_override() is None
        assert identity.get_device_id() == "BS-WQM1-0000abcdef01"
        assert any("ignoring" in r.getMessage().lower() for r in caplog.records)

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "BS-WQM1-abc",
            "BS-WQM1-0000abcdef01 extra",
            "0018B200abcdef01",
            "bs-wqm1-gggggggggggg",
        ],
    )
    def test_parse_unit_id_rejects_malformed(self, text):
        assert identity.parse_unit_id(text) is None

    def test_parse_unit_id_normalizes_case_and_comment(self):
        assert identity.parse_unit_id("  BS-WQM1-AABBCCDDEEFF  # bench\n") == (
            "BS-WQM1-aabbccddeeff"
        )

    def test_write_rejects_invalid(self, card):
        with pytest.raises(ValueError):
            identity.write_unit_id_override("WQM-10001")

    def test_boot_paths_are_bookworm_then_bullseye(self):
        assert identity.DEFAULT_BOOT_UNIT_ID_OVERRIDE_PATHS == (
            "/boot/firmware/wqm1-unit-id.txt",
            "/boot/wqm1-unit-id.txt",
        )

    def test_provisioned_label_still_beats_override(self, card, monkeypatch):
        factory = card / "bluesignal-identity.json"
        factory.write_text(json.dumps({"serial": "WQM-10001", "dev_eui": "feffff0000000001"}))
        monkeypatch.setenv(identity.IDENTITY_FILE_ENV, str(factory))
        identity.write_unit_id_override("BS-WQM1-aabbccddeeff")
        assert identity.get_device_id() == "WQM-10001"
        assert identity.get_dev_eui_hex() == "FEFFFF0000000001"
        assert identity.identity_source() == "provisioned"
        view = identity.apply_new_bench_unit_id()
        assert view["ok"] is False
        assert view["error"] == "provisioned"
        reset = identity.reset_unit_id_to_hardware()
        assert reset["ok"] is False
        assert reset["error"] == "provisioned"
        assert identity.get_device_id() == "WQM-10001"


class TestTwoCardsOnOnePi:
    def test_two_cards_are_distinct_units_and_swap_back(self, tmp_path, monkeypatch):
        monkeypatch.setattr(identity, "get_pi_serial", lambda: PI_SERIAL)
        monkeypatch.setenv(identity.IDENTITY_FILE_ENV, str(tmp_path / "missing.json"))

        def snapshot(card_dir: Path) -> dict:
            monkeypatch.setenv("BLUESIGNAL_STATE_DIR", str(card_dir))
            view = identity.apply_new_bench_unit_id()
            view["pk"] = device_keys.public_key_b64url()
            return view

        a = snapshot(tmp_path / "card-a")
        b = snapshot(tmp_path / "card-b")

        assert a["ok"] and b["ok"]
        assert a["device_id"] != b["device_id"]
        assert a["dev_eui"] != b["dev_eui"]
        assert a["pk"] != b["pk"]
        assert a["ap_ssid"] == identity.ap_name(a["device_id"])
        assert b["ap_ssid"] == identity.ap_name(b["device_id"])
        assert a["cloud_claim_url"].endswith(a["device_id"])
        assert b["cloud_claim_url"].endswith(b["device_id"])
        assert identity.DERIVED_ID_RE.match(a["device_id"])
        assert identity.DERIVED_ID_RE.match(b["device_id"])

        monkeypatch.setenv("BLUESIGNAL_STATE_DIR", str(tmp_path / "card-a"))
        assert identity.get_device_id() == a["device_id"]
        assert identity.get_dev_eui_hex() == a["dev_eui"]
        assert identity.ap_name() == a["ap_ssid"]
        assert device_keys.public_key_b64url() == a["pk"]

        monkeypatch.setenv("BLUESIGNAL_STATE_DIR", str(tmp_path / "card-b"))
        assert identity.get_device_id() == b["device_id"]
        assert device_keys.public_key_b64url() == b["pk"]

    def test_reset_restores_pi_serial(self, card):
        first = identity.apply_new_bench_unit_id()
        assert first["override"] is True
        assert first["device_id"] != "BS-WQM1-0000abcdef01"
        pk_bench = device_keys.public_key_b64url()

        reset = identity.reset_unit_id_to_hardware()
        assert reset["ok"] is True
        assert reset["override"] is False
        assert reset["device_id"] == "BS-WQM1-0000abcdef01"
        assert reset["dev_eui"] == "0018B200ABCDEF01"
        assert reset["ap_ssid"] == "BlueSignal Setup EF01"
        assert reset["cloud_claim_url"].endswith("BS-WQM1-0000abcdef01")
        assert identity.read_unit_id_override() is None
        assert device_keys.public_key_b64url() != pk_bench
