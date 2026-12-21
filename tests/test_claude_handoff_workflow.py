"""The Grok -> Claude handoff (AGENTS.md, "AI staff").

Claude in this workflow may read the repo and write comments and labels.
It may never push, approve or merge, and only the `needs-plan` and
`needs-review` labels start it. Same file and same rules as the
marketplace repo's src/tests/claudeHandoff.test.js.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
FILE = ROOT / ".github" / "workflows" / "claude-handoff.yml"
SRC = FILE.read_text()
DOC = yaml.safe_load(SRC)
# PyYAML reads the bare key `on:` as the boolean True.
ON = DOC.get("on", DOC.get(True))
# The exact allow-lists. A blocklist missed `Bash(git checkout:*)` (review of
# marketplace #1449); comparing the whole string makes any new tool a visible
# edit to this file. LS and the GitHub MCP comment/label tools are required:
# claude-code-action@v1 agent mode does not post the model's final text, and
# run 50800619786 on wqm-1#204 exited green after 6 hidden permission denials.
PLAN_TOOLS = (
    "Read,Grep,Glob,LS,Bash(gh issue view:*),Bash(gh issue comment:*),"
    "Bash(gh issue edit:*),Bash(git log:*),Bash(git show:*),"
    "mcp__github__get_issue,mcp__github__get_issue_comments,"
    "mcp__github__add_issue_comment,mcp__github__update_issue"
)
REVIEW_TOOLS = (
    "Read,Grep,Glob,LS,Bash(gh pr view:*),Bash(gh pr diff:*),Bash(gh pr checks:*),"
    "Bash(gh pr comment:*),Bash(gh pr edit:*),Bash(gh issue view:*),"
    "Bash(gh run view:*),Bash(gh run list:*),Bash(git log:*),Bash(git show:*),"
    "Bash(git diff:*),mcp__github__get_pull_request,"
    "mcp__github__get_pull_request_diff,mcp__github__get_pull_request_files,"
    "mcp__github__get_issue,mcp__github__get_issue_comments,"
    "mcp__github__add_issue_comment,mcp__github__update_pull_request"
)


def test_starts_only_on_a_label():
    assert set(ON) == {"issues", "pull_request_target"}
    assert ON["issues"] == {"types": ["labeled"]}
    assert ON["pull_request_target"] == {"types": ["labeled"]}


def test_review_uses_the_base_branch_workflow_and_only_reads_the_pr():
    # Under `pull_request` a PR could widen its own reviewer's tools and
    # approve itself (second review of marketplace #1449).
    review = DOC["jobs"]["review"]
    assert "pull_request_target" in review["if"]
    checkout = review["steps"][0]
    assert checkout["with"]["ref"] == "${{ github.event.pull_request.head.sha }}"
    assert not re.search(r"npm (ci|install|run|test)|pip install|node |python ", SRC)


def test_a_failed_run_hands_back_to_the_captain():
    plan_fail = DOC["jobs"]["plan"]["steps"][-1]
    assert plan_fail["if"] == "failure() || cancelled()"
    assert "--add-label needs-captain" in plan_fail["run"]
    assert "Add first." in plan_fail["run"]
    assert "needs-plan" in plan_fail["run"]
    assert "plan-ready" in plan_fail["run"]
    review_fail = DOC["jobs"]["review"]["steps"][-1]
    assert review_fail["if"] == "failure() || cancelled()"
    assert "--add-label needs-captain" in review_fail["run"]
    assert "needs-review" in review_fail["run"]
    assert "review-passed" in review_fail["run"]
    assert "changes-requested" in review_fail["run"]


def test_each_job_runs_only_for_its_own_label():
    assert "github.event.label.name == 'needs-plan'" in DOC["jobs"]["plan"]["if"]
    assert "github.event.label.name == 'needs-review'" in DOC["jobs"]["review"]["if"]


def test_can_never_write_code():
    for job in DOC["jobs"].values():
        assert job["permissions"]["contents"] == "read"
    tools = re.findall(r'--allowedTools "([^"]+)"', SRC)
    assert tools == [PLAN_TOOLS, REVIEW_TOOLS]
    joined = ",".join(tools)
    for banned in (
        "Write",
        "Edit",
        "MultiEdit",
        "NotebookEdit",
        "Bash(git checkout:*)",
        "Bash(git push:*)",
        "Bash(git commit:*)",
        "mcp__github__merge_pull_request",
        "mcp__github__create_pull_request",
        "mcp__github__push_files",
    ):
        assert banned not in joined.split(",")


def test_claude_output_and_denials_are_visible():
    for job in DOC["jobs"].values():
        action = next(
            s
            for s in job["steps"]
            if str(s.get("uses", "")).startswith("anthropics/claude-code-action")
        )
        assert "show_full_output" not in action.get("with", {})
        assert "--permission-mode default" in action["with"]["claude_args"]
        surface = next(s for s in job["steps"] if s.get("name") == "Surface Claude tool denials")
        assert surface["if"] == "always()"
        assert "permission_denials" in surface["run"]
    assert "show_full_output: true" not in SRC


def test_a_green_run_without_a_comment_still_fails():
    plan_steps = DOC["jobs"]["plan"]["steps"]
    plan_check = next(s for s in plan_steps if s.get("name") == "Fail if the plan did not land")
    assert "(?m)^## Plan" in plan_check["run"]
    assert "plan-ready" in plan_check["run"]
    assert "needs-plan" in plan_check["run"]
    assert "gh api --paginate" in plan_check["run"]
    review_steps = DOC["jobs"]["review"]["steps"]
    review_name = "Fail if the review did not land"
    review_check = next(s for s in review_steps if s.get("name") == review_name)
    assert "(?m)^## Review" in review_check["run"]
    assert "review-passed" in review_check["run"]
    assert "changes-requested" in review_check["run"]
    assert "gh api --paginate" in review_check["run"]


def test_checkout_keeps_the_token_out_of_git_config():
    for job in DOC["jobs"].values():
        checkout = next(s for s in job["steps"] if s.get("uses", "").startswith("actions/checkout"))
        assert checkout["with"]["persist-credentials"] is False


def test_review_can_read_ci_and_verdicts_never_stack():
    assert DOC["jobs"]["review"]["permissions"]["checks"] == "read"
    assert (
        "--remove-label needs-review --remove-label changes-requested --add-label review-passed"
        in SRC
    )
    assert (
        "--remove-label needs-review --remove-label review-passed --add-label changes-requested"
        in SRC
    )


def test_prompts_forbid_approving_merging_and_pushing():
    assert "Never approve, merge, push or change files." in SRC
    assert "Do not change any file. Do not open a PR." in SRC


def test_concurrency_is_per_job():
    assert "concurrency" not in DOC
    assert DOC["jobs"]["plan"]["concurrency"]["group"].startswith("claude-plan-")
    assert DOC["jobs"]["review"]["concurrency"]["group"].startswith("claude-review-")
