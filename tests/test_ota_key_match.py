"""Release signing guard: the secret must match the device's public key."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from Crypto.PublicKey import ECC

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check-ota-signing-key.py"


def _load():
    spec = importlib.util.spec_from_file_location("check_ota_signing_key", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _private_pem() -> str:
    return ECC.generate(curve="Ed25519").export_key(format="PEM")


def test_matching_signing_key_passes(tmp_path, monkeypatch):
    private = _private_pem()
    public = ECC.import_key(private).public_key().export_key(format="PEM")
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "ota_public_key.pem").write_text(public, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OTA_SIGNING_KEY", private)
    assert _load().main() == 0


def test_mismatched_signing_key_is_refused(tmp_path, monkeypatch, capsys):
    private = _private_pem()
    other_public = ECC.generate(curve="Ed25519").public_key().export_key(format="PEM")
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "ota_public_key.pem").write_text(other_public, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OTA_SIGNING_KEY", private)
    assert _load().main() == 1
    assert "does not match committed config/ota_public_key.pem" in capsys.readouterr().err


def test_missing_secret_is_refused(tmp_path, monkeypatch, capsys):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "ota_public_key.pem").write_text("", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("OTA_SIGNING_KEY", raising=False)
    assert _load().main() == 1
    assert "OTA_SIGNING_KEY is not set" in capsys.readouterr().err


def test_release_workflow_runs_the_key_match_guard():
    release = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "python3 scripts/check-ota-signing-key.py" in release
