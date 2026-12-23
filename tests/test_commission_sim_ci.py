"""The commissioning simulator must run in CI and fail the job if it cannot.

AGENTS.md rule 10: a job whose purpose is to warn must fail visibly when
it cannot run. tools/sim/ is the Tier 1a pre-flash gate (issue #204).
These checks pin the workflow and the scenario list; the namespaces
themselves run in the Commissioning simulator job, not in pytest.
"""

from __future__ import annotations

import importlib.util
import os
import stat
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
CI = ROOT / ".github" / "workflows" / "ci.yml"
RUN_CI = ROOT / "tools" / "sim" / "run-ci.sh"


def _load_commission():
    spec = importlib.util.spec_from_file_location(
        "sim_commission_ci", ROOT / "tools" / "sim" / "commission.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _ci() -> dict:
    return yaml.safe_load(CI.read_text(encoding="utf-8"))


def _commission_job() -> dict:
    job = _ci()["jobs"]["commission-sim"]
    assert job["name"] == "Commissioning simulator"
    return job


def test_ci_runs_the_commissioning_simulator_on_prs_and_master():
    doc = _ci()
    on = doc.get("on", doc.get(True))
    assert "master" in on["push"]["branches"]
    assert "pull_request" in on
    job = _commission_job()
    assert "if" not in job
    assert job.get("continue-on-error") is not True
    assert job["runs-on"] == "ubuntu-latest"
    assert int(str(job["timeout-minutes"])) >= 30


def test_ci_commissioning_simulator_never_skips_green():
    job = _commission_job()
    runs = []
    for step in job["steps"]:
        assert step.get("continue-on-error") is not True
        if "upload-artifact" in step.get("uses", ""):
            assert step.get("if") == "always()"
            assert step["with"]["if-no-files-found"] == "error"
            continue
        assert "if" not in step
        runs.append(step.get("run") or "")
    text = "\n".join(runs)
    assert "tools/sim/run-ci.sh" in text
    assert "dnsmasq-base" in text
    assert "busybox-static" in text
    assert "|| true" not in text
    assert "|| echo" not in text
    assert "continue-on-error" not in text


def test_run_ci_script_fails_loudly():
    src = RUN_CI.read_text(encoding="utf-8")
    assert src.startswith("#!/usr/bin/env bash")
    assert "set -euo pipefail" in src
    assert "Never skips" in src
    assert "commission.py" in src
    assert "--ci" in src
    assert RUN_CI.stat().st_mode & 0o111
    # The only `|| true` is unloading AppArmor; preflight still has to
    # prove dnsmasq starts, so a confined binary fails the job.
    assert src.count("|| true") == 1
    assert "apparmor_parser" in src
    assert "PYPREFIX" not in src
    assert 'chmod -R a+rX "$ROOT"' in src


def test_scenarios_cover_pi4_and_zero2w_join_and_recovery():
    commission = _load_commission()
    boards = {sc.board for sc in commission.SCENARIOS}
    assert boards == {"rpi-zero-2w", "rpi-4"}
    joined = {sc.board for sc in commission.SCENARIOS if sc.expect == "joined"}
    failed = {sc.board for sc in commission.SCENARIOS if sc.expect != "joined"}
    assert "rpi-zero-2w" in joined
    assert "rpi-4" in joined
    assert "rpi-zero-2w" in failed
    assert "rpi-4" in failed
    names = {sc.name for sc in commission.SCENARIOS}
    assert "happy_path" in names
    assert "pi4_happy_path" in names
    assert "wrong_password_then_retry" in names
    assert "pi4_wrong_password_then_retry" in names
    assert "dual_band_5ghz_refuses" in names
    recovery_checks = (
        "phone rejoins the hotspot and the page answers",
        "radio is a hotspot again",
    )
    src = (ROOT / "tools" / "sim" / "commission.py").read_text(encoding="utf-8")
    for phrase in recovery_checks:
        assert phrase in src
    assert "hotspot SSID is unique per unit" in src


def test_simulator_checks_single_link_handoff_and_identity():
    """The pre-flash gate also proves the portal handoff, not only the join."""
    from utils.identity import get_derived_dev_eui, get_derived_id

    commission = _load_commission()
    assert get_derived_id(commission.SIM_PI_SERIAL) == commission.SIM_UNIT_ID
    assert get_derived_dev_eui(commission.SIM_PI_SERIAL).hex().upper() == commission.SIM_DEV_EUI
    assert commission.SIM_CLOUD_LINK == (
        "https://cloud.bluesignal.xyz/cloud/commissioning/new?register=" + commission.SIM_UNIT_ID
    )
    src = (ROOT / "tools" / "sim" / "commission.py").read_text(encoding="utf-8")
    assert "check_portal_handoff(r)" in src
    for phrase in (
        "portal identity is the Pi-serial unit",
        "portal Cloud link carries the Unit ID",
        "setup page has one Copy Cloud link and no Copy ID",
        "Copy Cloud link targets Add Device with this Unit ID",
        'id="copy-cloud"',
        'id="copy-id"',
        "data-copy=",
        "/api/identity",
    ):
        assert phrase in src, phrase


def test_simulator_pins_a_per_unit_setup_ssid():
    """The sim unit is BS-WQM1-00004b2d47fe → BlueSignal Setup 47FE."""
    from utils.identity import SETUP_SSID_MAX_LEN, ap_name, get_derived_id

    commission = _load_commission()
    assert commission.SIM_PI_SERIAL == "100000004b2d47fe"
    assert commission.SIM_SETUP_SSID == "BlueSignal Setup 47FE"
    derived = get_derived_id(commission.SIM_PI_SERIAL)
    assert derived == "BS-WQM1-00004b2d47fe"
    assert ap_name(derived) == commission.SIM_SETUP_SSID
    assert len(commission.SIM_SETUP_SSID.encode("utf-8")) <= SETUP_SSID_MAX_LEN
    src = (ROOT / "tools" / "sim" / "unit.py").read_text(encoding="utf-8")
    assert "ap_credentials()" in src
    assert "from utils.identity import SETUP_SSID" not in src


def test_board_and_radio_agree():
    commission = _load_commission()
    for sc in commission.SCENARIOS:
        if sc.board == "rpi-4":
            assert sc.radio == "dual", sc.name
        elif sc.board == "rpi-zero-2w":
            assert sc.radio == "2.4", sc.name
        else:
            raise AssertionError(f"unexpected board {sc.board} on {sc.name}")
        if sc.expect_band == "5":
            assert sc.radio == "dual", sc.name


def test_stage_unprivileged_tree_is_world_readable(tmp_path, monkeypatch):
    commission = _load_commission()
    repo = tmp_path / "repo"
    src = repo / "src" / "utils"
    here = repo / "tools" / "sim"
    src.mkdir(parents=True)
    here.mkdir(parents=True)
    (here / "unit.py").write_text("print(1)\n")
    (src / "captive_portal.py").write_text("x = 1\n")
    os.chmod(repo, 0o700)
    monkeypatch.setattr(commission, "REPO", repo)
    monkeypatch.setattr(commission, "HERE", here)
    sim = tmp_path / "sim"
    sim.mkdir()
    tree = commission.stage_unprivileged_tree(sim)
    copied = tree / "tools" / "sim" / "unit.py"
    assert copied.is_file()
    assert copied.stat().st_mode & stat.S_IROTH
    assert (tree / "src" / "utils" / "captive_portal.py").stat().st_mode & stat.S_IROTH
    assert tree.stat().st_mode & stat.S_IXOTH


def test_preflight_fails_loudly_without_root(monkeypatch):
    commission = _load_commission()
    monkeypatch.setattr(commission.os, "geteuid", lambda: 1000)
    with pytest.raises(SystemExit, match="root"):
        commission.preflight(net=False)


def test_preflight_fails_loudly_when_a_tool_is_missing(monkeypatch):
    commission = _load_commission()
    monkeypatch.setattr(commission.os, "geteuid", lambda: 0)
    monkeypatch.setattr(commission.shutil, "which", lambda _t: None)
    with pytest.raises(SystemExit, match="Missing tools"):
        commission.preflight(net=False)


def test_ci_job_does_not_run_inside_the_mocked_pytest_job():
    """The namespace sim needs root. The Test job must not skip-green it."""
    test_job = _ci()["jobs"]["test"]
    runs = " ".join(step.get("run") or "" for step in test_job["steps"])
    assert "tools/sim/commission.py" not in runs
    assert "tools/sim/run-ci.sh" not in runs
