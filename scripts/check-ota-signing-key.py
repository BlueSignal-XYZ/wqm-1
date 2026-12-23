#!/usr/bin/env python3
"""Refuse to sign a release when OTA_SIGNING_KEY does not match the device key.

The release workflow's round-trip check verifies a signature with the public
key derived from the same secret. That proves the secret signs, not that it
matches the public key devices trust. Compare against
``config/ota_public_key.pem`` before any manifest is signed or published.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from Crypto.PublicKey import ECC

PUBLIC_KEY_PATH = Path("config/ota_public_key.pem")


def _load_public_key(text: str) -> ECC.EccKey:
    marker = text.find("-----BEGIN")
    if marker >= 0:
        text = text[marker:]
    return ECC.import_key(text)


def main() -> int:
    raw_private = os.environ.get("OTA_SIGNING_KEY", "")
    if not raw_private.strip():
        print("::error::OTA_SIGNING_KEY is not set", file=sys.stderr)
        return 1
    if not PUBLIC_KEY_PATH.is_file():
        print(f"::error::{PUBLIC_KEY_PATH} is missing", file=sys.stderr)
        return 1
    try:
        private = ECC.import_key(raw_private)
        derived = private.public_key().export_key(format="PEM")
        committed = _load_public_key(PUBLIC_KEY_PATH.read_text(encoding="utf-8"))
        expected = committed.export_key(format="PEM")
    except (ValueError, IndexError, TypeError) as exc:
        print(f"::error::could not read OTA signing key pair: {exc}", file=sys.stderr)
        return 1
    if derived.strip() != expected.strip():
        print(
            "::error::OTA_SIGNING_KEY does not match committed "
            "config/ota_public_key.pem — refusing to sign a release devices "
            "would reject.",
            file=sys.stderr,
        )
        return 1
    print("OTA signing key matches config/ota_public_key.pem")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
