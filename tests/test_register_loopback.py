"""Loopback signed registration: the real HTTP POST and Ed25519 body.

The rest of the registration tests inject ``urllib.request.urlopen``. This
one runs a real local HTTP server so the pre-flash gate exercises the actual
wire body, signature, key persistence, and Cloud-delivered LoRa credentials.
"""

from __future__ import annotations

import json
import threading
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from Crypto.PublicKey import ECC
from Crypto.Signature import eddsa

from cloud import register
from utils import device_keys, identity

PI_SERIAL = "100000004b2d47fe"
DEFAULT_ID = "BS-WQM1-00004b2d47fe"


class _Cloud(BaseHTTPRequestHandler):
    captured: dict = {}

    def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler API
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        type(self).captured = {
            "path": self.path,
            "body": json.loads(raw.decode("utf-8")),
        }
        payload = json.dumps(
            {
                "success": True,
                "data": {
                    "api_key": "local-test-http-key",
                    "lorawan": {
                        "dev_eui": "FEFFFF0000000047",
                        "join_eui": "70B3D57ED0000001",
                        "app_key": "aabbccddeeff00112233445566778899",
                    },
                },
            }
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_args):
        return


def _server():
    server = HTTPServer(("127.0.0.1", 0), _Cloud)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _verify_register_signature(body: dict) -> None:
    seed = Path(device_keys.private_key_path()).read_bytes()
    public_key = ECC.construct(curve="Ed25519", seed=seed).public_key()
    message = register.register_message(body["device_id"], body["ts"]).encode("utf-8")
    signature = device_keys.b64url_decode(body["sig"])
    eddsa.new(public_key, "rfc8032").verify(message, signature)


def test_bench_override_registers_over_real_http_with_ed25519_signature(tmp_path, monkeypatch):
    monkeypatch.setattr(identity, "get_pi_serial", lambda: PI_SERIAL)
    monkeypatch.setenv(identity.IDENTITY_FILE_ENV, str(tmp_path / "missing.json"))
    monkeypatch.setenv("BLUESIGNAL_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(
        identity,
        "BOOT_UNIT_ID_OVERRIDE_PATHS",
        (
            str(tmp_path / "boot-firmware-wqm1-unit-id.txt"),
            str(tmp_path / "boot-wqm1-unit-id.txt"),
        ),
    )
    identity.set_runtime_dev_eui(None)
    # The shared fixture blocks urlopen for every test; this test explicitly
    # opens a loopback-only opener instead so the real HTTP POST still runs.
    loopback = urllib.request.build_opener()

    def local_urlopen(request, timeout=None):
        host = urllib.parse.urlparse(request.full_url).hostname
        assert host in ("127.0.0.1", "localhost", "::1"), f"non-loopback URL: {host}"
        return loopback.open(request, timeout=timeout)

    monkeypatch.setattr(urllib.request, "urlopen", local_urlopen)

    before = identity.identity_view()
    assert before["device_id"] == DEFAULT_ID
    assert before["ap_ssid"] == "BlueSignal Setup 47FE"

    bench = identity.apply_new_bench_unit_id()
    assert bench["ok"] is True
    assert bench["override"] is True
    assert bench["device_id"] != DEFAULT_ID
    assert bench["ap_ssid"] == identity.ap_name(bench["device_id"])

    server, thread = _server()
    try:
        cfg = tmp_path / "config.yaml"
        cfg.write_text("cloud_enabled: false\n", encoding="utf-8")
        state = register.attempt_register(
            api_base=f"http://127.0.0.1:{server.server_port}/app",
            config_path=str(cfg),
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert state["status"] == "registered"
    assert _Cloud.captured["path"] == "/app/v2/devices/register"
    body = _Cloud.captured["body"]
    assert body["device_id"] == bench["device_id"]
    assert body["dev_eui"] == bench["dev_eui"]
    assert body["pk"] == device_keys.public_key_b64url()
    _verify_register_signature(body)

    assert device_keys.load_http_key() == "local-test-http-key"
    written = cfg.read_text(encoding="utf-8")
    assert "aabbccddeeff00112233445566778899" in written
    assert "local-test-http-key" in written
