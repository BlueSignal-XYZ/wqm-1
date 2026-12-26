"""
WQM-1 OTA Update Agent

Device-side over-the-air firmware updates:

1. Poll ``GET {cloud_api_base}/v2/devices/{id}/firmware`` (jittered, plus an
   on-demand flag file) — 204 means nothing assigned.
2. Download the signed bundle with size + free-disk guards.
3. Verify, in order, aborting on the first failure: Ed25519 signature over the
   verbatim manifest bytes -> manifest/product/version pin -> bundle sha256 ->
   tar packaging sanity (no absolute paths, no ``..``, no escaping links) ->
   ``minFromVersion`` downgrade guard -> ``requiresDeps`` refusal.
4. Apply atomically: extract to ``releases/<version>.staging``, rename to
   ``releases/<version>``, compile ``src`` with this unit's Python (CI-built
   ``.pyc`` uses the builder's cache tag and is ignored on Trixie 3.13),
   flip the ``current`` symlink in one ``os.replace``, restart the firmware
   services. Compile is niced, bounded, and must not fail the apply or run
   during rollback — the running Service Window stays on the previous
   ``current`` until the flip.
5. Self-test: main service active, the existing saved Wi-Fi connection is
   still up, AND a fresh sensor reading lands in SQLite (or the supervisor has
   beaten its liveness file) within ``ota_self_test_timeout_s`` — otherwise
   flip the symlink back to the previous release and report ``rolled_back``.
   Normal package updates never reboot the host.
6. ``requiresReboot`` in the signed manifest (default false) is only for a
   release that genuinely needs a host reboot: drive relays fail-safe, persist
   an awaiting-reboot state (so boot does not treat it as an interrupted
   apply), reboot, reconnect the existing saved Wi-Fi profile, and run the
   same post-boot health/network check before reporting ``success`` (or roll
   back on failure).

Every phase transition is reported to
``POST {cloud_api_base}/v2/devices/{id}/firmware/status``.

All side effects are dependency-injected (HTTP opener, subprocess runner,
clock, sleep, filesystem roots) so the full cycle is testable without
hardware, network, or systemd. Design:
``docs/architecture/ota-firmware-updates.md`` in the marketplace repo.
"""

import base64
import contextlib
import hashlib
import json
import logging
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from Crypto.PublicKey import ECC
from Crypto.Signature import eddsa

from app.reboot import relays_failsafe
from utils import netctl, netinfo
from utils.atomic import atomic_write_text
from utils.config import FIRMWARE_VERSION, Settings

logger = logging.getLogger("wqm1.ota")

DEFAULT_ROOT = Path("/opt/bluesignal")
DEFAULT_STATE_DIR = Path("/var/lib/bluesignal")

CHECK_NOW_FLAG = "ota-check-now"
STATE_FILE = "ota-state.json"
DOWNLOAD_DIR = "ota-download"
# Persisted between reboot and post-boot verification. Deliberately NOT in
# _INCOMPLETE_PHASES: a boot that finds this state is a planned reboot, not
# an interrupted apply, so recover_incomplete_apply() resumes it instead of
# rolling back blindly.
PENDING_REBOOT_PHASE = "awaiting_reboot"
# Retry cadence for a terminal report that could not reach Cloud because the
# network was still down after boot.
REPORT_RETRY_S = 30
RECONNECT_RETRY_S = 60

# Written by the firmware on a Service Window reboot request (see
# app.reboot.REBOOT_REQUEST_FLAG — same file). Rebooting the host needs root,
# which on this unit only the OTA agent has; it is deliberately not granted to
# the firmware or the Service Window via sudo.
REBOOT_FLAG = "reboot-request"
REBOOT_POLL_S = 1
# Touched by the firmware supervisor while every worker is alive
# (app.supervisor.LIVENESS_FILE — same file, same state dir).
LIVENESS_FILE = "alive"
# A request older than this is ignored. The flag sits on persistent storage, so
# one that outlived a power cut (or an agent that was down) must not turn into a
# surprise reboot hours later — the operator can simply press the button again.
REBOOT_REQUEST_MAX_AGE_S = 300

REQUEST_TIMEOUT_S = 30
DOWNLOAD_TIMEOUT_S = 120
SELF_TEST_POLL_S = 10
DOWNLOAD_CHUNK = 64 * 1024
# Free disk must be >= this multiple of the bundle size before downloading
# (bundle + extracted staging tree + the retained previous release).
FREE_DISK_FACTOR = 3

MAIN_SERVICE = "bluesignal-wqm.service"
RESTART_SERVICES = [MAIN_SERVICE, "bluesignal-service-window.service"]

# Device-side bytecode after extract. Actions builds on CPython 3.11; Trixie
# on the Pi is 3.13, so the tarball's ``.pyc`` has the wrong PEP 3147 tag.
# Bounded and niced so a wedged compile cannot stall the setup page or the
# rollback path (rollback only flips ``current``).
COMPILE_NICE = 15
COMPILE_TIMEOUT_S = 90

# Phases mid-apply: if the agent dies while the state file records one of
# these, the boot-time safety net treats the update as failed and rolls back.
_INCOMPLETE_PHASES = ("applying", "self_test")


class OTAError(Exception):
    """Non-verification OTA failure (download, apply, ...)."""


class VerifyError(OTAError):
    """Bundle failed verification — reported as ``verify_failed``."""


# ---------------------------------------------------------------------------
# Pure helpers (also used by CI's bundle round-trip job)
# ---------------------------------------------------------------------------


def verify_manifest_signature(manifest_bytes: bytes, signature: bytes, pubkey_pem: str) -> None:
    """Verify an Ed25519 signature over the verbatim manifest bytes.

    Raises ValueError (from pycryptodome) when the signature does not match.
    """
    key = ECC.import_key(pubkey_pem)
    verifier = eddsa.new(key, "rfc8032")
    verifier.verify(manifest_bytes, signature)


def sha256_file(path: Path) -> str:
    """Hex sha256 of a file, streamed."""
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(DOWNLOAD_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def validate_tar_members(bundle: Path) -> str | None:
    """Packaging sanity for an OTA bundle (tar-slip guard).

    Returns an error string on the first offending member, or None when every
    member is a relative path with no ``..`` components and no link that
    points outside the archive.
    """
    with tarfile.open(bundle, "r:gz") as tar:
        for member in tar:
            name = member.name
            if name.startswith(("/", "\\")) or (len(name) > 1 and name[1] == ":"):
                return f"absolute path in archive: {name}"
            if ".." in Path(name).parts:
                return f"path traversal in archive: {name}"
            if member.issym() or member.islnk():
                link = member.linkname
                if link.startswith(("/", "\\")):
                    return f"absolute link target: {name} -> {link}"
                # Symlink targets are relative to the member's directory;
                # hardlink targets are relative to the archive root.
                base = os.path.dirname(name) if member.issym() else ""
                resolved = os.path.normpath(os.path.join(base, link))
                if resolved == ".." or resolved.startswith(("../", "..\\")):
                    return f"link escapes archive: {name} -> {link}"
    return None


def version_tuple(version: str) -> tuple[int, ...] | None:
    """``"2.1.0"`` -> ``(2, 1, 0)``; None when unparseable."""
    try:
        return tuple(int(p) for p in str(version).strip().split("."))
    except (ValueError, AttributeError):
        return None


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def compile_release_bytecode(
    release_dir: Path,
    run_cmd: Any = subprocess.run,
    timeout_s: float = COMPILE_TIMEOUT_S,
) -> bool:
    """Compile ``release_dir/src`` with this unit's Python.

    Returns True when compileall exited 0. False on timeout, a missing tree,
    or any other failure — the caller must still flip ``current``. Runs
    before the symlink flip so the Service Window process serving :8080 is
    not the tree being compiled, and rollback never calls this.
    """
    src = Path(release_dir) / "src"
    if not src.is_dir():
        return False
    python = sys.executable or "python3"
    argv = [
        "nice",
        "-n",
        str(COMPILE_NICE),
        python,
        "-m",
        "compileall",
        "-q",
        "-f",
        "--invalidation-mode=checked-hash",
        str(src),
    ]
    try:
        result = run_cmd(argv, timeout=timeout_s, check=False, capture_output=True)
    except subprocess.TimeoutExpired:
        logger.warning("compileall timed out after %.0fs — first import will compile", timeout_s)
        return False
    except Exception as e:  # noqa: BLE001 — apply must proceed without bytecode
        logger.warning("compileall failed: %s", e)
        return False
    code = getattr(result, "returncode", 1)
    if code != 0:
        logger.warning("compileall exited %s", code)
        return False
    return True


# ---------------------------------------------------------------------------
# Agent
# ---------------------------------------------------------------------------


class OTAAgent:
    """One device's OTA state machine. See module docstring for the cycle."""

    def __init__(
        self,
        settings: Settings,
        device_id: str,
        opener: Any = urllib.request.urlopen,
        run_cmd: Any = subprocess.run,
        clock: Any = time.monotonic,
        sleep: Any = time.sleep,
        root: Path = DEFAULT_ROOT,
        state_dir: Path = DEFAULT_STATE_DIR,
        pubkey_path: Path | None = None,
        wall_clock: Any = time.time,
        relays: Any = None,
        wifi_status: Callable[[], dict[str, Any]] | None = None,
        saved_wifi: Callable[[], list[dict[str, str]]] | None = None,
        reconnect_wifi: Callable[[], bool] | None = None,
    ) -> None:
        self._settings = settings
        self._device_id = device_id
        self._opener = opener
        self._run_cmd = run_cmd
        self._clock = clock
        self._sleep = sleep
        # Separate from `clock` (monotonic): the only wall-clock comparison is
        # against a flag file's mtime, which monotonic time cannot be compared to.
        self._wall_clock = wall_clock
        self._root = Path(root)
        self._state_dir = Path(state_dir)
        self._pubkey_path = Path(pubkey_path) if pubkey_path else None
        self._apply_time_iso: str | None = None
        # Relay object for the requiresReboot fail-safe. Production leaves this
        # None and opens the HAT GPIO only when a reboot is actually required.
        self._relays = relays
        # Read-only Wi-Fi facts + an existing-saved-profile reconnect helper.
        # Injected by tests; defaults are the real NetworkManager helpers.
        self._wifi_status = wifi_status or netinfo.wifi_status
        self._saved_wifi = saved_wifi or netctl.saved_wifi
        self._reconnect_wifi = reconnect_wifi or self._default_reconnect_wifi
        self._expected_wifi: dict[str, Any] | None = None

    # -- paths --------------------------------------------------------------

    @property
    def _releases_dir(self) -> Path:
        return self._root / "releases"

    @property
    def _current_link(self) -> Path:
        return self._root / "current"

    @property
    def _state_file(self) -> Path:
        return self._state_dir / STATE_FILE

    @property
    def _check_now_flag(self) -> Path:
        return self._state_dir / CHECK_NOW_FLAG

    @property
    def _reboot_flag(self) -> Path:
        return self._state_dir / REBOOT_FLAG

    # -- Wi-Fi / network verification ----------------------------------------

    def _snapshot_wifi(self) -> dict[str, Any]:
        """Record the saved profiles and connected SSID before an update.

        Names/SSIDs only — never a passphrase. Used to prove the update left
        the existing NetworkManager configuration and connection alone.
        """
        try:
            profiles = self._saved_wifi() or []
        except Exception as e:  # noqa: BLE001 — a network read cannot abort OTA
            logger.warning("Could not read saved Wi-Fi profiles: %s", e)
            profiles = []
        clean = sorted(
            [
                {"name": str(p.get("name") or ""), "ssid": str(p.get("ssid") or "")}
                for p in profiles
                if isinstance(p, dict)
            ],
            key=lambda p: (p["ssid"], p["name"]),
        )
        try:
            status = self._wifi_status()
        except Exception as e:  # noqa: BLE001
            logger.warning("Could not read Wi-Fi status: %s", e)
            status = {}
        ssid = status.get("ssid") if isinstance(status, dict) else None
        return {"profiles": clean, "ssid": ssid or None}

    def _network_ready(self) -> bool:
        """True when NetworkManager still has the saved Wi-Fi connection up.

        Read-only: this checks the status/profile facts and never changes the
        SSID, password, or setup hotspot state.
        """
        try:
            status = self._wifi_status()
        except Exception as e:  # noqa: BLE001
            logger.warning("Could not read Wi-Fi status: %s", e)
            return False
        if not isinstance(status, dict) or status.get("state") == "down":
            return False
        ip = status.get("ip")
        if not isinstance(ip, str) or not ip.strip():
            return False
        try:
            profiles = self._saved_wifi() or []
        except Exception as e:  # noqa: BLE001
            logger.warning("Could not read saved Wi-Fi profiles: %s", e)
            return False
        clean = sorted(
            [
                {"name": str(p.get("name") or ""), "ssid": str(p.get("ssid") or "")}
                for p in profiles
                if isinstance(p, dict)
            ],
            key=lambda p: (p["ssid"], p["name"]),
        )
        expected = self._expected_wifi
        if expected is not None:
            if clean != expected.get("profiles", []):
                return False
            expected_ssid = expected.get("ssid")
            if expected_ssid and status.get("ssid") != expected_ssid:
                return False
        if clean:
            ssid = status.get("ssid")
            if not isinstance(ssid, str) or ssid not in {p["ssid"] for p in clean}:
                return False
        return True

    def _default_reconnect_wifi(self) -> bool:
        """Bring an existing saved profile up. Never creates/edits a profile,
        never reads a password, and never raises the setup hotspot."""
        try:
            profiles = netctl._list_saved_wifi()
        except Exception:
            logger.exception("Could not list saved Wi-Fi profiles")
            return False
        if not profiles:
            return False
        expected_ssid = (self._expected_wifi or {}).get("ssid")
        if expected_ssid:
            profiles = sorted(
                profiles,
                key=lambda p: 0 if p.get("ssid") == expected_ssid else 1,
            )
        try:
            joined, _last_error = netctl._retry_profiles(
                profiles,
                netctl.DEFAULT_WIFI_IFACE,
                self._sleep,
                self._clock,
                netctl.RETRY_STATION_WAIT_S,
            )
        except Exception:
            logger.exception("Reconnect to saved Wi-Fi failed")
            return False
        return joined is not None

    # -- relay fail-safe -----------------------------------------------------

    def _fail_safe_relays(self) -> bool:
        """Drive every relay coil off before a host reboot.

        The root agent can drive the HAT GPIO directly. If the running firmware
        already owns the lgpio lines, stop the firmware service instead: its
        shutdown hook calls ``all_off`` and releases the lines. A failure is
        logged but never blocks the reboot — GPIO reverts to inputs across a
        host reboot anyway (the same rule as app.reboot.request_host_reboot).
        """
        relays = self._relays
        if relays is None:
            try:
                from control.relay import RelayController

                relays = RelayController()
                self._relays = relays
            except Exception as e:  # noqa: BLE001 — GPIO may be owned by firmware
                logger.warning("Could not open relay GPIO directly for OTA reboot: %s", e)
        if relays is not None and relays_failsafe(relays):
            return True
        try:
            result = self._run_cmd(["systemctl", "stop", MAIN_SERVICE])
            ok = getattr(result, "returncode", 1) == 0
        except Exception as e:  # noqa: BLE001
            logger.error("Could not stop %s for relay fail-safe: %s", MAIN_SERVICE, e)
            ok = False
        if not ok:
            logger.error("Relays could not be driven fail-safe before OTA reboot")
        return ok

    # -- host reboot ---------------------------------------------------------

    def _claim_reboot_request(self) -> bool:
        """Consume a pending reboot request, if there is a fresh one.

        The flag is removed *before* the caller reboots, so a reboot that is
        ordered but never completes cannot put the unit in a reboot loop.
        """
        flag = self._reboot_flag
        try:
            age = self._wall_clock() - flag.stat().st_mtime
        except OSError:
            return False
        try:
            flag.unlink()
        except OSError as e:
            logger.warning("Could not consume reboot request %s: %s", flag, e)
            return False
        if age > REBOOT_REQUEST_MAX_AGE_S:
            logger.warning("Ignoring reboot request written %.0fs ago (stale)", age)
            return False
        return True

    def reboot_host(self) -> None:
        """Reboot the host. Root-only — this is the second reason the agent
        runs as root, alongside the release symlink flip."""
        logger.warning("Rebooting host on request from the Service Window")
        self._run_cmd(["systemctl", "reboot"])

    def poll_reboot_request(self) -> bool:
        """Execute a pending host-reboot request. True when one was ordered."""
        if not self._claim_reboot_request():
            return False
        try:
            self.reboot_host()
        except Exception as e:  # noqa: BLE001 — never let this kill the agent
            logger.error("Host reboot failed: %s", e)
            return False
        return True

    def watch_reboot_requests(self, stop_event: Any, duration_s: float) -> bool:
        """Watch only for host-reboot requests, for at most ``duration_s``.

        Used when OTA polling is off — disabled by config, or the unit is not
        commissioned yet. The agent used to just exit in that case, which
        silently took the reboot button with it: nothing else on the unit can
        reboot the host. Bounded rather than endless so the caller can exit and
        let systemd's ``Restart=always`` re-read the settings, keeping the
        "commissioned after boot starts polling within a minute" behaviour.
        """
        deadline = self._clock() + duration_s
        while not stop_event.is_set() and self._clock() < deadline:
            if self.poll_reboot_request():
                return True
            self._sleep(REBOOT_POLL_S)
        return False

    # -- identity / versions -------------------------------------------------

    def installed_version(self) -> str:
        """Version of the currently-running release (``current/VERSION``),
        falling back to the version this module was imported from."""
        try:
            return (self._current_link / "VERSION").read_text().strip()
        except OSError:
            return FIRMWARE_VERSION

    def _load_public_key(self) -> str:
        """Resolve the OTA verification public key: explicit constructor path,
        then the running release's embedded key, then the repo checkout."""
        candidates = [
            self._pubkey_path,
            self._current_link / "config" / "ota_public_key.pem",
            Path(__file__).resolve().parent.parent.parent / "config" / "ota_public_key.pem",
        ]
        for candidate in candidates:
            if candidate is None:
                continue
            try:
                text = candidate.read_text()
            except OSError:
                continue
            # Tolerate comment headers above the PEM block.
            marker = text.find("-----BEGIN")
            if marker >= 0:
                return text[marker:]
        raise VerifyError("no OTA public key installed")

    # -- HTTP ----------------------------------------------------------------

    def _request(self, method: str, url: str, body: dict | None = None) -> dict | None:
        """One JSON request via the injected opener. 204 -> None."""
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "X-API-Key": self._settings.api_key,
                "Content-Type": "application/json",
            },
        )
        resp = self._opener(req, timeout=REQUEST_TIMEOUT_S)
        try:
            if getattr(resp, "status", 200) == 204:
                return None
            raw = resp.read()
        finally:
            with contextlib.suppress(Exception):
                resp.close()
        if not raw:
            return None
        return json.loads(raw)

    def _poll(self) -> dict | None:
        """Fetch the assigned OTA target; None when nothing is assigned."""
        url = f"{self._settings.cloud_api_base}/v2/devices/{self._device_id}/firmware"
        payload = self._request("GET", url)
        if not payload:
            return None
        return payload.get("data")

    def _report(self, phase: str, version: str, error: str | None = None) -> bool:
        """POST a status transition. Never raises — reporting must not be able
        to break the update itself. True when Cloud accepted the report."""
        url = f"{self._settings.cloud_api_base}/v2/devices/{self._device_id}/firmware/status"
        body: dict[str, Any] = {"phase": phase, "version": version}
        if error:
            body["error"] = error[:300]
        try:
            self._request("POST", url, body)
            return True
        except Exception as e:
            logger.warning("OTA status report (%s %s) failed: %s", phase, version, e)
            return False

    # -- download ------------------------------------------------------------

    def _download(self, data: dict) -> Path:
        """Stream the bundle to the state dir with size + free-disk guards."""
        version = data["version"]
        url = data.get("url")
        if not url:
            raise OTAError("no download URL in target")

        size_hint = int(data.get("sizeBytes") or 0)
        limit = self._settings.ota_max_bundle_bytes
        if size_hint > 0:
            limit = min(limit, int(size_hint * 1.05))

        download_dir = self._state_dir / DOWNLOAD_DIR
        download_dir.mkdir(parents=True, exist_ok=True)
        dest = download_dir / f"{version}.tar.gz"

        resp = self._opener(urllib.request.Request(url), timeout=DOWNLOAD_TIMEOUT_S)
        try:
            declared = int(resp.headers.get("Content-Length") or 0)
            if declared > limit:
                raise OTAError(f"Content-Length {declared} exceeds limit {limit}")

            expected = max(declared, size_hint, 1)
            free = shutil.disk_usage(download_dir).free
            if free < FREE_DISK_FACTOR * expected:
                raise OTAError(
                    f"insufficient free disk: {free} bytes free, need {FREE_DISK_FACTOR * expected}"
                )

            written = 0
            with dest.open("wb") as f:
                while chunk := resp.read(DOWNLOAD_CHUNK):
                    written += len(chunk)
                    if written > limit:
                        raise OTAError(f"bundle exceeds size limit {limit} while streaming")
                    f.write(chunk)
        except Exception:
            with contextlib.suppress(OSError):
                dest.unlink()
            raise
        finally:
            with contextlib.suppress(Exception):
                resp.close()

        logger.info("Downloaded %s (%d bytes)", dest, dest.stat().st_size)
        return dest

    def _cleanup_download(self, bundle: Path) -> None:
        with contextlib.suppress(OSError):
            bundle.unlink()

    # -- verify --------------------------------------------------------------

    def _verify(self, data: dict, bundle: Path) -> dict:
        """Full verification chain; raises VerifyError with a reason on the
        first failure. Returns the parsed manifest on success."""
        # (1) Ed25519 signature over the verbatim manifest bytes.
        manifest_str = data.get("manifest")
        if not isinstance(manifest_str, str) or not manifest_str:
            raise VerifyError("target has no manifest")
        try:
            signature = base64.b64decode(data.get("signature") or "", validate=True)
        except (ValueError, TypeError) as e:
            raise VerifyError(f"malformed signature: {e}") from e
        pubkey_pem = self._load_public_key()
        try:
            verify_manifest_signature(manifest_str.encode("utf-8"), signature, pubkey_pem)
        except (ValueError, TypeError, IndexError) as e:
            raise VerifyError(f"manifest signature invalid: {e}") from e

        # (2) Manifest pins product + the exact version we were offered.
        try:
            manifest = json.loads(manifest_str)
        except json.JSONDecodeError as e:
            raise VerifyError(f"manifest is not valid JSON: {e}") from e
        if manifest.get("product") != "wqm1":
            raise VerifyError(f"manifest product {manifest.get('product')!r} != 'wqm1'")
        if manifest.get("version") != data.get("version"):
            raise VerifyError(
                f"manifest version {manifest.get('version')!r} "
                f"!= target version {data.get('version')!r}"
            )
        if not isinstance(manifest.get("requiresReboot", False), bool):
            raise VerifyError("manifest requiresReboot must be a boolean")

        # (3) Bundle hash pinned by the (signed) manifest.
        digest = sha256_file(bundle)
        if digest != str(manifest.get("sha256", "")).lower():
            raise VerifyError("bundle sha256 does not match manifest")

        # (4) Packaging sanity (tar-slip guard).
        tar_error = validate_tar_members(bundle)
        if tar_error:
            raise VerifyError(tar_error)

        # (5) Downgrade-to-vulnerable guard.
        min_from = manifest.get("minFromVersion")
        if min_from:
            installed = version_tuple(self.installed_version())
            required = version_tuple(min_from)
            if installed is None or required is None or installed < required:
                raise VerifyError(
                    f"installed version {self.installed_version()} < minFromVersion {min_from}"
                )

        return manifest

    # -- apply / rollback ----------------------------------------------------

    def _flip_current(self, target: Path) -> None:
        """Atomically point ``current`` at ``target`` (symlink + os.replace)."""
        tmp = self._root / "current.tmp"
        if tmp.is_symlink() or tmp.exists():
            tmp.unlink()
        os.symlink(str(target), str(tmp))
        os.replace(str(tmp), str(self._current_link))

    def _restart_services(self) -> None:
        self._run_cmd(["systemctl", "restart", *RESTART_SERVICES])

    def _write_state(self, state: dict) -> None:
        try:
            atomic_write_text(self._state_file, json.dumps(state, indent=2))
        except OSError as e:
            logger.warning("Could not write OTA state file: %s", e)

    def _read_state(self) -> dict | None:
        try:
            return json.loads(self._state_file.read_text())
        except (OSError, json.JSONDecodeError):
            return None

    def _apply(self, version: str, bundle: Path) -> str | None:
        """Extract, compile on this Python, flip the symlink, restart services.

        Returns the previous ``current`` target path (for rollback), or None
        when there was no previous release. Compile failure does not abort.
        """
        staging = self._releases_dir / f"{version}.staging"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)
        with tarfile.open(bundle, "r:gz") as tar:
            try:
                # Python >= 3.11.4: the 'data' filter re-rejects unsafe members.
                tar.extractall(staging, filter="data")
            except TypeError:
                # Older 3.11 — members were already vetted by
                # validate_tar_members() during verification.
                tar.extractall(staging)  # noqa: S202  # nosec B202 — members vetted by
                # validate_tar_members() during verification, and the bundle's
                # Ed25519 signature was checked before extraction was reachable.

        final = self._releases_dir / version
        if final.exists():
            shutil.rmtree(final)
        staging.rename(final)
        # Compile the new tree while ``current`` still points at the previous
        # release so :8080 is not blocked and rollback never has to undo this.
        compile_release_bytecode(final, run_cmd=self._run_cmd)

        previous: str | None = None
        if self._current_link.is_symlink() or self._current_link.exists():
            previous = os.path.realpath(self._current_link)

        self._apply_time_iso = _utc_now_iso()
        self._write_state(
            {
                "phase": "applying",
                "version": version,
                "previous": previous,
                "startedAt": self._apply_time_iso,
            }
        )
        self._flip_current(final)
        self._restart_services()
        return previous

    def _rollback(self, previous: str, version: str, reason: str) -> None:
        """Flip ``current`` back to the previous release and restart. The bad
        release directory is kept for post-mortem."""
        logger.error("OTA %s failed self-test, rolling back: %s", version, reason)
        self._flip_current(Path(previous))
        self._restart_services()
        state: dict[str, Any] = {
            "phase": "rolled_back",
            "version": version,
            "previous": previous,
            "reason": reason,
            "at": _utc_now_iso(),
        }
        self._write_state(state)
        if not self._report("rolled_back", version, reason):
            state["pendingReport"] = {
                "phase": "rolled_back",
                "version": version,
                "error": reason,
            }
            self._write_state(state)

    def _fail_without_previous(self, version: str, message: str) -> None:
        logger.critical("OTA %s: %s", version, message)
        state: dict[str, Any] = {
            "phase": "failed",
            "version": version,
            "reason": message,
            "at": _utc_now_iso(),
        }
        self._write_state(state)
        if not self._report("failed", version, message):
            state["pendingReport"] = {
                "phase": "failed",
                "version": version,
                "error": message,
            }
            self._write_state(state)

    def _flush_pending_report(self) -> bool:
        """Retry a terminal report that failed when the network was down."""
        state = self._read_state()
        if not isinstance(state, dict):
            return True
        pending = state.get("pendingReport")
        if not isinstance(pending, dict):
            return True
        phase = str(pending.get("phase") or "")
        version = str(pending.get("version") or "")
        if not phase or not version:
            return True
        error = pending.get("error")
        if not self._report(phase, version, str(error) if error else None):
            return False
        state.pop("pendingReport", None)
        self._write_state(state)
        return True

    # -- self-test -----------------------------------------------------------

    def _service_active(self) -> bool:
        try:
            result = self._run_cmd(
                ["systemctl", "is-active", MAIN_SERVICE], capture_output=True, text=True
            )
        except Exception as e:
            logger.warning("systemctl is-active failed: %s", e)
            return False
        stdout = (getattr(result, "stdout", "") or "").strip()
        return getattr(result, "returncode", 1) == 0 and stdout == "active"

    def _has_fresh_reading(self, since_iso: str) -> bool:
        """True when SQLite has a readings row newer than the apply time.
        Opens read-only so the agent can never corrupt the firmware's DB."""
        try:
            conn = sqlite3.connect(f"file:{self._settings.db_path}?mode=ro", uri=True)
        except sqlite3.Error:
            return False
        try:
            row = conn.execute(
                "SELECT 1 FROM readings WHERE timestamp > ? LIMIT 1", (since_iso,)
            ).fetchone()
            return row is not None
        except sqlite3.Error:
            return False
        finally:
            conn.close()

    def _has_fresh_liveness(self, since_iso: str) -> bool:
        """True when the supervisor has touched its liveness file since the
        apply — i.e. the new firmware booted and every worker is beating.
        This is what lets a unit with no probes declared (or a probe outage
        during the update window) still pass; a fresh reading alone would
        roll every release back on such a unit."""
        path = self._state_dir / LIVENESS_FILE
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return False
        try:
            since = datetime.strptime(since_iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        except ValueError:
            return False
        return mtime > since.timestamp()

    def _self_test(self) -> tuple[bool, str | None]:
        """Within the timeout: main service active AND (one fresh reading OR a
        fresh supervisor liveness beat) AND the saved Wi-Fi connection still
        up. Read-only on the network; no reconnect and no hotspot change."""
        since = self._apply_time_iso or _utc_now_iso()
        deadline = self._clock() + self._settings.ota_self_test_timeout_s
        reason = "self-test timed out"
        while True:
            if not self._service_active():
                reason = f"{MAIN_SERVICE} not active"
            elif not (self._has_fresh_reading(since) or self._has_fresh_liveness(since)):
                reason = "no fresh sensor reading or liveness beat since apply"
            elif not self._network_ready():
                reason = "saved Wi-Fi connection was not preserved"
            else:
                return True, None
            if self._clock() >= deadline:
                return False, reason
            self._sleep(SELF_TEST_POLL_S)

    def _post_boot_test(self) -> tuple[bool, str | None]:
        """After a requiresReboot update: reconnect the existing saved Wi-Fi
        profile (never a new one, never the setup hotspot) and verify main
        service + liveness/fresh reading + network within the self-test window."""
        since = self._apply_time_iso or _utc_now_iso()
        deadline = self._clock() + self._settings.ota_self_test_timeout_s
        reason = "post-reboot self-test timed out"
        next_reconnect = self._clock()
        while True:
            if not self._service_active():
                reason = f"{MAIN_SERVICE} not active"
            elif not (self._has_fresh_reading(since) or self._has_fresh_liveness(since)):
                reason = "no fresh sensor reading or liveness beat since apply"
            elif not self._network_ready():
                reason = "saved Wi-Fi connection did not return after reboot"
                if self._clock() >= next_reconnect:
                    next_reconnect = self._clock() + RECONNECT_RETRY_S
                    try:
                        if self._reconnect_wifi() and self._network_ready():
                            return True, None
                    except Exception:  # noqa: BLE001
                        logger.exception("Reconnect to saved Wi-Fi failed")
            else:
                return True, None
            if self._clock() >= deadline:
                return False, reason
            self._sleep(SELF_TEST_POLL_S)

    # -- pruning -------------------------------------------------------------

    def _prune_releases(self, protect: set[str]) -> None:
        """Delete release dirs beyond ``ota_keep_releases`` (newest kept),
        never touching the protected (current/previous) ones."""
        if not self._releases_dir.is_dir():
            return
        entries = [p for p in self._releases_dir.iterdir() if p.is_dir()]
        entries.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        keep = entries[: max(self._settings.ota_keep_releases, 1)]
        for entry in entries:
            if entry in keep or entry.name in protect:
                continue
            logger.info("Pruning old release %s", entry)
            shutil.rmtree(entry, ignore_errors=True)

    # -- success / reboot lifecycle -------------------------------------------

    def _finish_success(self, version: str, previous: str | None) -> None:
        logger.info("OTA %s applied and self-tested OK", version)
        self._report("success", version)
        self._write_state({"phase": "success", "version": version, "appliedAt": _utc_now_iso()})
        protect = {version}
        if previous:
            protect.add(Path(previous).name)
        self._prune_releases(protect)

    def _begin_reboot_update(self, version: str, previous: str | None) -> str:
        """Persist awaiting_reboot, drive relays safe, and reboot the host."""
        state = {
            "phase": PENDING_REBOOT_PHASE,
            "version": version,
            "previous": previous,
            "startedAt": self._apply_time_iso or _utc_now_iso(),
            "requiresReboot": True,
            "wifi": self._expected_wifi,
        }
        self._write_state(state)
        safe = self._fail_safe_relays()
        logger.warning(
            "OTA %s requires a host reboot (relays safe: %s); keeping current -> %s",
            version,
            safe,
            version,
        )
        try:
            self.reboot_host()
        except Exception as e:  # noqa: BLE001 — reboot failure must roll back
            reason = f"reboot failed: {e}"
            logger.error("OTA %s %s", version, reason)
            if previous:
                self._rollback(previous, version, reason)
                return "rolled_back"
            self._fail_without_previous(version, reason)
            return "failed"
        return PENDING_REBOOT_PHASE

    def _finish_rebooted_update(self, state: dict[str, Any]) -> str:
        """Resume a requiresReboot update on the first boot after the reboot."""
        version = str(state.get("version") or "")
        previous = state.get("previous")
        current_name = None
        if self._current_link.is_symlink() or self._current_link.exists():
            current_name = Path(os.path.realpath(self._current_link)).name
        if not version or current_name != version:
            mismatch = (
                f"current release {current_name or 'missing'} does not match "
                f"{version or 'unknown'} after reboot"
            )
            if previous:
                self._rollback(str(previous), version or "0.0.0", mismatch)
                return "rolled_back"
            self._fail_without_previous(version or "0.0.0", mismatch)
            return "failed"
        self._apply_time_iso = str(state.get("startedAt") or _utc_now_iso())
        wifi = state.get("wifi")
        self._expected_wifi = wifi if isinstance(wifi, dict) else self._snapshot_wifi()
        self._write_state(
            {
                "phase": "self_test",
                "version": version,
                "previous": previous,
                "startedAt": self._apply_time_iso,
            }
        )
        self._report("self_test", version)
        ok, reason = self._post_boot_test()
        if ok:
            self._finish_success(version, str(previous) if previous else None)
            return "success"
        message = reason or "post-reboot self-test failed"
        if not previous:
            self._fail_without_previous(
                version,
                f"post-reboot self-test failed and no previous release to roll back to: {message}",
            )
            return "failed"
        self._rollback(str(previous), version, message)
        return "rolled_back"

    # -- boot-time safety net --------------------------------------------------

    def recover_incomplete_apply(self) -> str | None:
        """Recover after an agent restart.

        A planned ``awaiting_reboot`` state resumes the post-boot verification
        instead of being mistaken for an interrupted apply. A state stuck in
        applying/self_test is treated as interrupted: roll back when
        ``current`` still points at the recorded new version.
        """
        state = self._read_state()
        if not state:
            return None
        if state.get("pendingReport"):
            self._flush_pending_report()
            state = self._read_state() or state
            if not state:
                return None
        if state.get("phase") == PENDING_REBOOT_PHASE:
            return self._finish_rebooted_update(state)
        if state.get("phase") not in _INCOMPLETE_PHASES:
            return None

        version = state.get("version") or "0.0.0"
        previous = state.get("previous")
        reason = "apply interrupted (agent restarted mid-update)"
        logger.warning("Incomplete OTA apply detected for %s — recovering", version)

        current_target = None
        if self._current_link.is_symlink() or self._current_link.exists():
            current_target = os.path.realpath(self._current_link)

        if previous and current_target and Path(current_target).name == version:
            self._rollback(previous, version, reason)
            return "rolled_back"

        self._fail_without_previous(version, reason)
        return "failed"

    # -- main cycle ------------------------------------------------------------

    def check_and_apply(self) -> str:
        """One full poll->verify->apply->self-test cycle. Returns the terminal
        phase string for logging/tests. Never raises."""
        state = self._read_state()
        if isinstance(state, dict):
            if state.get("pendingReport"):
                self._flush_pending_report()
                state = self._read_state() or state
            if state.get("phase") == PENDING_REBOOT_PHASE:
                return self._finish_rebooted_update(state)
        try:
            data = self._poll()
        except Exception as e:
            logger.warning("OTA poll failed: %s", e)
            return "error"
        if not data:
            return "idle"

        version = str(data.get("version") or "")
        installed = self.installed_version()
        if not version or version == installed:
            return "idle"
        logger.info("OTA target %s assigned (installed %s)", version, installed)

        try:
            self._report("downloading", version)
            bundle = self._download(data)
        except Exception as e:
            logger.error("OTA download failed: %s", e)
            self._report("failed", version, f"download failed: {e}")
            return "failed"

        try:
            self._report("verifying", version)
            manifest = self._verify(data, bundle)
        except VerifyError as e:
            logger.error("OTA verification failed: %s", e)
            self._report("verify_failed", version, str(e))
            self._cleanup_download(bundle)
            return "verify_failed"
        except Exception as e:
            logger.error("OTA verification errored: %s", e)
            self._report("verify_failed", version, f"verification error: {e}")
            self._cleanup_download(bundle)
            return "verify_failed"

        if manifest.get("requiresDeps"):
            logger.error("OTA %s requires manual dependency update — refusing", version)
            self._report("failed", version, "requires manual dependency update")
            self._cleanup_download(bundle)
            return "failed"

        # Snapshot the existing saved Wi-Fi connection BEFORE restarting any
        # service so the self-test can prove it was preserved untouched.
        self._expected_wifi = self._snapshot_wifi()
        try:
            self._report("applying", version)
            previous = self._apply(version, bundle)
        except Exception as e:
            logger.error("OTA apply failed: %s", e)
            self._report("failed", version, f"apply failed: {e}")
            self._cleanup_download(bundle)
            return "failed"
        finally:
            self._cleanup_download(bundle)

        if manifest.get("requiresReboot") is True:
            return self._begin_reboot_update(version, previous)

        self._write_state(
            {
                "phase": "self_test",
                "version": version,
                "previous": previous,
                "startedAt": self._apply_time_iso,
            }
        )
        self._report("self_test", version)
        ok, reason = self._self_test()

        if ok:
            self._finish_success(version, previous)
            return "success"

        if not previous:
            self._fail_without_previous(
                version,
                f"self-test failed and no previous release to roll back to: {reason}",
            )
            return "failed"

        self._rollback(previous, version, reason or "self-test failed")
        return "rolled_back"

    # -- long-running loop -------------------------------------------------------

    def run_forever(self, stop_event: Any) -> None:
        """Poll on ``ota_poll_s`` with +/-20% jitter until ``stop_event`` is
        set. A ``{state_dir}/ota-check-now`` flag file (touched by the main
        firmware on an ota_check command / otaPending) triggers an immediate
        poll — checked every wait tick, as is the reboot request flag.

        Both flags are only read between cycles, never during one: a reboot
        must not land in the middle of an apply."""
        recovered: str | None = None
        with contextlib.suppress(Exception):
            recovered = self.recover_incomplete_apply()
        with contextlib.suppress(Exception):
            self._flush_pending_report()
        next_report_retry = self._clock() + REPORT_RETRY_S
        # A recovered post-boot update (success or rollback) waits one normal
        # poll interval before checking for another target, so a failed reboot
        # update cannot immediately re-apply the same bad release before the
        # Cloud rollout/report catches up.
        skip_first_poll = recovered in ("success", "rolled_back", "failed")

        while not stop_event.is_set():
            result = ""
            if skip_first_poll:
                skip_first_poll = False
            else:
                try:
                    result = self.check_and_apply()
                    logger.debug("OTA cycle: %s", result)
                except Exception:  # pragma: no cover — check_and_apply never raises
                    logger.exception("OTA cycle crashed")
            if result == PENDING_REBOOT_PHASE:
                return  # host is going down for the OTA reboot

            if self._clock() >= next_report_retry:
                with contextlib.suppress(Exception):
                    self._flush_pending_report()
                next_report_retry = self._clock() + REPORT_RETRY_S

            # nosec B311 — poll-interval jitter to de-synchronise fleet check-ins;
            # nothing security-relevant derives from this randomness.
            wait_s = self._settings.ota_poll_s * random.uniform(0.8, 1.2)  # nosec B311
            deadline = self._clock() + wait_s
            while not stop_event.is_set() and self._clock() < deadline:
                if self.poll_reboot_request():
                    return  # host is going down; don't order a second one
                if self._clock() >= next_report_retry:
                    with contextlib.suppress(Exception):
                        self._flush_pending_report()
                    next_report_retry = self._clock() + REPORT_RETRY_S
                if self._check_now_flag.exists():
                    with contextlib.suppress(OSError):
                        self._check_now_flag.unlink()
                    logger.info("ota-check-now flag seen — polling immediately")
                    break
                self._sleep(1)
