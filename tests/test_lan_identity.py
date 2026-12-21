"""Read-only Unit ID on the home LAN after the setup hotspot drops.

Live bench (2026-12-21): Wi-Fi join worked, then ``http://<pi-ip>:8080/``
redirected to ``/setup/`` which returned 403. The installer had no way to
read the Unit ID without reflashing. Configuration stays in BlueSignal Cloud;
this page is identity only.
"""

from pathlib import Path

from tests.remote import HOME_NETWORK, HOTSPOT, from_addr
from tests.test_service_window_setup import make_app
from utils.identity import CLOUD_CLAIM_BASE, cloud_claim_url, get_device_id, mdns_name


def _lan_client(tmp_path, mock_hardware, monkeypatch, *, setup_completed):
    from service_window import captive

    monkeypatch.setattr(captive, "from_hotspot", lambda: False)
    app = make_app(tmp_path, mock_hardware, setup_completed=setup_completed, open_window=False)
    return from_addr(app.test_client(), HOME_NETWORK), app


class TestLanIdentityRecovery:
    def test_unfinished_setup_on_lan_shows_unit_id_not_a_403(
        self, tmp_path, mock_hardware, monkeypatch
    ):
        client, app = _lan_client(tmp_path, mock_hardware, monkeypatch, setup_completed=False)
        home = client.get("/", follow_redirects=False)
        assert home.status_code == 200
        body = home.get_data(as_text=True)
        assert get_device_id() in body
        assert "Copy ID" in body
        assert cloud_claim_url(get_device_id()) in body
        assert mdns_name(get_device_id()) in body
        assert "<form" not in body.lower()
        assert client.get("/setup/").status_code == 403
        assert client.get("/setup/network").status_code == 403

    def test_commissioned_lan_still_locks_configuration(self, tmp_path, mock_hardware, monkeypatch):
        client, app = _lan_client(tmp_path, mock_hardware, monkeypatch, setup_completed=True)
        home = client.get("/")
        assert home.status_code == 200
        assert b"Copy ID" in home.data
        assert b"Dashboard" not in home.data
        before = Path(app.config["CONFIG_PATH"]).read_text()
        posted = client.post(
            "/setup/network",
            data={"action": "declare", "backhaul": "none"},
            follow_redirects=False,
        )
        assert posted.status_code == 403
        assert Path(app.config["CONFIG_PATH"]).read_text() == before
        assert client.get("/settings/").status_code == 403
        assert client.get("/relays/").status_code == 403

    def test_status_path_matches_home_on_lan(self, tmp_path, mock_hardware, monkeypatch):
        client, _app = _lan_client(tmp_path, mock_hardware, monkeypatch, setup_completed=True)
        home = client.get("/").get_data(as_text=True)
        status = client.get("/status").get_data(as_text=True)
        assert get_device_id() in home and get_device_id() in status
        assert "Register in BlueSignal Cloud" in status


class TestSetupNetworkStillClosed:
    def test_status_on_8080_is_404_from_the_hotspot(self, tmp_path, mock_hardware):
        from service_window.app import SETUP_NETWORK_CLOSED

        app = make_app(tmp_path, mock_hardware, setup_completed=False)
        client = from_addr(app.test_client(), HOTSPOT)
        for path in ("/", "/status", "/setup/"):
            r = client.get(path)
            assert r.status_code == 404, path
            assert r.get_data(as_text=True) == SETUP_NETWORK_CLOSED


class TestCloudClaimUrl:
    def test_claim_url_puts_the_unit_id_in_the_path(self):
        url = cloud_claim_url("BS-WQM1-00aabbccddee")
        assert url == f"{CLOUD_CLAIM_BASE}BS-WQM1-00aabbccddee"
        assert url.startswith("https://cloud.bluesignal.xyz/claim/")

    def test_claim_url_does_not_embed_a_token(self, tmp_path, monkeypatch):
        identity = tmp_path / "bluesignal-identity.json"
        identity.write_text(
            '{"serial": "WQM-10001", "claim_token": "secret-claim-token-do-not-leak"}'
        )
        monkeypatch.setenv("BLUESIGNAL_IDENTITY_FILE", str(identity))
        url = cloud_claim_url()
        assert url.endswith("/claim/WQM-10001")
        assert "secret-claim-token" not in url
        assert "#t=" not in url
