"""The Claude seat was retired (Dec 2026).

Its workflow, branch triggers, instruction files and CODEOWNERS entry must
stay gone, and the OpenCode branch/PR access must stay without merge rights.
Mirrors the marketplace repo's src/tests/claudeRetired.test.js.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_DIR = ROOT / ".github" / "workflows"


def _workflow(path: Path) -> tuple[str, dict]:
    text = path.read_text(encoding="utf-8")
    doc = yaml.safe_load(text) or {}
    # PyYAML reads the bare key `on:` as the boolean True.
    triggers = doc.get("on", doc.get(True)) or {}
    return text, triggers if isinstance(triggers, dict) else {}


def test_retired_claude_workflows_are_gone():
    for name in ("auto-open-pr-claude.yml", "claude.yml", "claude-handoff.yml"):
        assert not (WORKFLOW_DIR / name).exists(), name
    claude_named = sorted(
        p.name
        for p in WORKFLOW_DIR.iterdir()
        if p.is_file() and p.suffix in (".yml", ".yaml") and "claude" in p.name.lower()
    )
    assert claude_named == []


def test_no_claude_branch_triggers_or_oauth_wiring_in_workflows():
    for path in sorted(WORKFLOW_DIR.iterdir()):
        if not path.is_file() or path.suffix not in (".yml", ".yaml"):
            continue
        text, triggers = _workflow(path)
        for event, cfg in triggers.items():
            if not isinstance(cfg, dict):
                continue
            branches = cfg.get("branches")
            if branches is None:
                continue
            values = [branches] if isinstance(branches, str) else branches
            for branch in values:
                assert not str(branch).lower().startswith("claude/"), f"{path.name} {event}"
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in text, path.name
        assert "claude-code-action" not in text, path.name


def test_no_claude_instruction_files_anywhere():
    root = ROOT
    found = sorted(
        str(path.relative_to(root))
        for path in root.rglob("*")
        if ".git" not in path.parts and path.is_file() and path.name.lower() == "claude.md"
    )
    assert found == []
    assert not (ROOT / ".claude").exists()


def test_codeowners_has_no_claude_md_entry():
    codeowners = (ROOT / ".github" / "CODEOWNERS").read_text(encoding="utf-8")
    assert "CLAUDE.md" not in codeowners


def test_agents_md_codifies_opencode_access_without_merge_rights():
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "OpenCode" in agents
    assert "`jacquesdjean`" in agents
    assert re.search(r"never merge|Never merge", agents)
    assert "CLAUDE.md" not in agents


def test_ci_and_release_guards_stay_intact():
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert re.search(r"^\s*pull_request:", ci, re.MULTILINE)
    assert re.search(r"branches:\s*\[[^\]]*\bmaster\b", ci)
    assert "ruff check ." in ci
    assert "pytest tests/" in ci
    release = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert re.search(r"tags:\s*\[\s*'v\*'\s*\]", release)
