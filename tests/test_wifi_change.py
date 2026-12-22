"""Post-commissioning Change Wi-Fi: BlueSignal Setup on a Cloud command."""

from __future__ import annotations

import threading
import time

import pytest

from tests.test_netctl import FakeNm, _clock
from utils import join_service, netctl, wifi_change
from utils.identity import SETUP_SSID, ap_name
from utils.wifi_change import WIFI_SETUP_HOLD_S


@pytest.fixture(autouse=True)
def _reset_watch():
    wifi_change._WATCH_STARTED = False
    wifi_change._RESUME_STARTED = False
    yield
    wifi_change._WATCH_STARTED = False
    wifi_change._RESUME_STARTED = False


@pytest.fixture
def nm(monkeypatch):
    fake = FakeNm()
    monkeypatch.setattr(netctl, "_run", fake.run)
    monkeypatch.setattr(netctl, "reach_gateway_or_dns", lambda *a, **k: fake.reach)
    return fake


def _services(monkeypatch) -> None:
    monkeypatch.setattr(wifi_change, "ensure_portal_service", lambda: {"ok": True})
    monkeypatch.setattr(join_service, "ensure_join_service", lambda: {"ok": True})


def test_hold_window_is_ten_minutes() -> None:
    assert WIFI_SETUP_HOLD_S == 600


def test_request_does_not_drop_the_station(nm: FakeNm) -> None:
    nm.saved = ["PondHouse"]
    nm.station = True
    before = list(nm.calls)
    planned = wifi_change.request_wifi_setup()
    assert planned["openSetup"] is True
    assert planned["ssid"] == ap_name()
    assert planned["holdS"] == WIFI_SETUP_HOLD_S
    extra = nm.calls[len(before) :]
    assert not any(c[:2] == ["device", "disconnect"] for c in extra)
    assert not any(c[:3] == ["systemctl", "start", "wqm1-setup-hostapd.service"] for c in extra)
    assert not any(c[:3] == ["systemctl", "stop", "wqm1-setup-hostapd.service"] for c in extra)
    assert wifi_change.read_session()["status"] == "pending"
    assert wifi_change.session_holds_ap() is False


def test_begin_scans_before_the_hotspot(monkeypatch, nm: FakeNm) -> None:
    _services(monkeypatch)
    nm.saved = ["PondHouse"]
    nm.station = True
    wifi_change.request_wifi_setup()
    opened = wifi_change.begin_wifi_setup(watch=False)
    assert opened["ok"] is True
    assert nm.ap is True
    cached = netctl.read_scan_cache()
    visible = [n["ssid"] for n in cached["networks"] if not n.get("hidden")]
    assert "PondHouse" in visible
    listed = next(i for i, c in enumerate(nm.calls) if c[1:3] == ["-t", "-f"] and "list" in c)
    unmanaged = next(
        i for i, c in enumerate(nm.calls) if c[1:6] == ["device", "set", "wlan0", "managed", "no"]
    )
    assert listed < unmanaged
    assert wifi_change.session_holds_ap() is True


def test_retry_skips_while_the_window_is_open(monkeypatch, nm: FakeNm) -> None:
    _services(monkeypatch)
    nm.saved = ["PondHouse"]
    nm.station_up_rc = 0
    wifi_change.request_wifi_setup()
    wifi_change.begin_wifi_setup(watch=False)
    out = netctl.retry_saved_station(SETUP_SSID, None, sleep=lambda _s: None)
    assert out == {"skipped": "wifi_setup session"}
    assert nm.ap is True


def test_restore_reconnects_to_the_previous_network(monkeypatch, nm: FakeNm) -> None:
    _services(monkeypatch)
    nm.saved = ["PondHouse"]
    nm.station_up_rc = 0
    wifi_change.request_wifi_setup()
    wifi_change.begin_wifi_setup(watch=False)
    assert nm.ap is True
    t, clock, sleep = _clock()
    restored = wifi_change.restore_previous_wifi(sleep=sleep, clock=clock)
    assert restored.get("ok") is True
    assert restored.get("mode") == "station"
    assert nm.ap is False
    assert nm.station is True
    assert wifi_change.read_session()["status"] == "joined"


def test_begin_failure_rejoins_the_saved_network(monkeypatch, nm: FakeNm) -> None:
    _services(monkeypatch)
    nm.saved = ["PondHouse"]
    nm.station = True
    nm.station_up_rc = 0
    nm.hotspot_rc = 1
    wifi_change.request_wifi_setup()
    opened = wifi_change.begin_wifi_setup(watch=False)
    assert opened.get("ok") is False
    assert nm.ap is False
    assert nm.station is True
    assert wifi_change.read_session()["status"] == "joined"


def test_expired_open_command_does_not_raise_setup_again(monkeypatch, nm: FakeNm) -> None:
    _services(monkeypatch)
    nm.saved = ["PondHouse"]
    wifi_change.request_wifi_setup()
    wifi_change.begin_wifi_setup(watch=False)
    starts_before = sum(
        1 for c in nm.calls if c[:3] == ["systemctl", "start", "wqm1-setup-hostapd.service"]
    )
    row = wifi_change.read_session()
    row["deadline"] = 0
    wifi_change._write_session(row)
    again = wifi_change.request_wifi_setup()
    assert again.get("already") is True
    assert wifi_change.read_session()["status"] == "open"
    opened = wifi_change.begin_wifi_setup(watch=False)
    assert opened.get("expired") is True
    assert wifi_change.read_session()["deadline"] == 0
    assert wifi_change.read_session()["status"] == "open"
    starts_after = sum(
        1 for c in nm.calls if c[:3] == ["systemctl", "start", "wqm1-setup-hostapd.service"]
    )
    assert starts_after == starts_before


def test_second_request_keeps_an_open_window(monkeypatch, nm: FakeNm) -> None:
    _services(monkeypatch)
    nm.saved = ["PondHouse"]
    wifi_change.request_wifi_setup()
    wifi_change.begin_wifi_setup(watch=False)
    deadline = wifi_change.read_session()["deadline"]
    again = wifi_change.request_wifi_setup()
    assert again.get("already") is True
    row = wifi_change.read_session()
    assert row["status"] == "open"
    assert row["deadline"] == deadline
    assert wifi_change.session_holds_ap() is True


def test_watch_retries_when_restore_is_skipped(monkeypatch, nm: FakeNm) -> None:
    _services(monkeypatch)
    nm.saved = ["PondHouse"]
    nm.station_up_rc = 0
    wifi_change.request_wifi_setup()
    wifi_change.begin_wifi_setup(watch=False)
    row = wifi_change.read_session()
    row["deadline"] = 0
    wifi_change._write_session(row)
    calls = {"n": 0}

    def flaky_restore(*_a, **_k):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"skipped": "wlan0 in use"}
        return wifi_change._restore_previous_wifi_locked(lambda _s: None, lambda: 0.0)

    monkeypatch.setattr(wifi_change, "restore_previous_wifi", flaky_restore)
    status = wifi_change.watch_wifi_setup(sleep=lambda _s: None, clock=lambda: 1.0, poll_s=0)
    assert calls["n"] >= 2
    assert status == "joined"


def test_kick_resume_does_not_wait_on_the_radio(monkeypatch, nm: FakeNm) -> None:
    wifi_change.request_wifi_setup()
    wifi_change.mark_acked()
    started = threading.Event()
    release = threading.Event()

    def slow_resume(**_kw):
        started.set()
        assert release.wait(timeout=5)
        return {"ok": True}

    monkeypatch.setattr(wifi_change, "resume_wifi_setup", slow_resume)
    began = time.monotonic()
    wifi_change.kick_resume_wifi_setup()
    assert time.monotonic() - began < 0.5
    assert started.wait(timeout=2)
    release.set()


def test_resume_raises_hotspot_after_ack(monkeypatch, nm: FakeNm) -> None:
    _services(monkeypatch)
    nm.saved = ["PondHouse"]
    wifi_change.request_wifi_setup()
    wifi_change.mark_acked()
    assert wifi_change.read_session()["status"] == "acked"
    resumed = wifi_change.resume_wifi_setup(radio=True)
    assert resumed is not None
    assert resumed.get("ok") is True
    assert nm.ap is True
    assert wifi_change.read_session()["status"] == "open"


def test_resume_does_not_drop_wifi_while_pending(monkeypatch, nm: FakeNm) -> None:
    _services(monkeypatch)
    nm.saved = ["PondHouse"]
    nm.station = True
    wifi_change.request_wifi_setup()
    before = list(nm.calls)
    assert wifi_change.resume_wifi_setup(radio=True) is None
    extra = nm.calls[len(before) :]
    assert extra == []
    assert nm.station is True
    assert wifi_change.read_session()["status"] == "pending"


def test_resume_restores_when_the_open_window_has_elapsed(monkeypatch, nm: FakeNm) -> None:
    _services(monkeypatch)
    nm.saved = ["PondHouse"]
    nm.station_up_rc = 0
    wifi_change.request_wifi_setup()
    wifi_change.begin_wifi_setup(watch=False)
    row = wifi_change.read_session()
    row["deadline"] = 0
    wifi_change._write_session(row)
    resumed = wifi_change.resume_wifi_setup(radio=True)
    assert resumed is not None
    assert resumed.get("mode") == "station"
    assert nm.ap is False
    assert nm.station is True
    assert wifi_change.read_session()["status"] == "joined"


def test_resume_restarts_watch_for_an_open_window(monkeypatch, nm: FakeNm) -> None:
    _services(monkeypatch)
    nm.saved = ["PondHouse"]
    wifi_change.request_wifi_setup()
    wifi_change.begin_wifi_setup(watch=False)
    started: list[bool] = []
    monkeypatch.setattr(wifi_change, "_ensure_watch", lambda: started.append(True))
    resumed = wifi_change.resume_wifi_setup(radio=True)
    assert resumed == {"ok": True, "resumed": True, "ssid": ap_name()}
    assert started == [True]


def test_begin_uses_the_root_join_helper(monkeypatch, nm: FakeNm) -> None:
    from utils import join_service

    opened: list[dict] = []
    monkeypatch.setattr(join_service, "_use_socket", lambda: True)
    monkeypatch.setattr(
        join_service,
        "request_open_setup",
        lambda: opened.append({"ok": True}) or {"ok": True, "ssid": ap_name()},
    )
    wifi_change.request_wifi_setup()
    wifi_change.mark_acked()
    result = wifi_change.begin_wifi_setup(watch=False)
    assert result.get("ok") is True
    assert opened == [{"ok": True}]
    assert nm.ap is False


def test_restore_raises_setup_again_when_previous_is_gone(monkeypatch, nm: FakeNm) -> None:
    _services(monkeypatch)
    nm.saved = []
    wifi_change.request_wifi_setup()
    nm.hotspot_rc = 0
    opened = wifi_change.begin_wifi_setup(watch=False)
    assert opened.get("ok") is True
    wifi_change._write_session({**wifi_change.read_session(), "previous": []})
    restored = wifi_change.restore_previous_wifi(sleep=lambda _s: None)
    assert restored.get("mode") == "ap"
    assert nm.ap is True
    assert wifi_change.read_session()["status"] == "expired"


def test_watch_expires_and_falls_back(monkeypatch, nm: FakeNm) -> None:
    _services(monkeypatch)
    nm.saved = ["PondHouse"]
    nm.station_up_rc = 0
    wifi_change.request_wifi_setup()
    wifi_change.begin_wifi_setup(watch=False)
    row = wifi_change.read_session()
    row["deadline"] = 0
    wifi_change._write_session(row)
    status = wifi_change.watch_wifi_setup(sleep=lambda _s: None, clock=lambda: 1.0, poll_s=0)
    assert status == "joined"
    assert nm.station is True
    assert nm.ap is False
