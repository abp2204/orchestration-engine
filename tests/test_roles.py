from pathlib import Path

from orch.handoffs import Finding
from orch.roles import implementer_prompt, reviewer_prompt, settings_for, brainstorm_prompt


def test_settings_hook_points_at_guard():
    s = settings_for("reviewer")
    hook = s["hooks"]["PreToolUse"][0]
    assert hook["matcher"] == "Bash|Edit|Write|MultiEdit|NotebookEdit"
    assert "-m orch.guard reviewer" in hook["hooks"][0]["command"]


def test_implementer_prompt_includes_findings():
    f = Finding(severity="blocking", file="main.py", line=40, summary="ambiguous plant resolution")
    p = implementer_prompt("# PRD", Path("/h"), [f])
    assert "ambiguous plant resolution" in p
    assert "main.py:40" in p


def test_implementer_prompt_includes_test_failure():
    p = implementer_prompt("# PRD", Path("/h"), None, test_failure="AssertionError: 3 != 4")
    assert "AssertionError: 3 != 4" in p


def test_implementer_prompt_names_handoff():
    p = implementer_prompt("# PRD", Path("/h"), None)
    assert "/h/implementation.md" in p and "## How to verify" in p


def test_reviewer_prompt_names_review_json_and_pr():
    p = reviewer_prompt("# PRD", 3, Path("/h"), 0, ["uv", "run", "pytest"], ["source.csv"])
    assert "/h/review.json" in p and "#3" in p
    assert "uv run pytest" in p and "source.csv" in p


def test_brainstorm_prompt_names_task():
    assert "tasks/t.md" in brainstorm_prompt(Path("tasks/t.md"))


def test_implementer_prompt_asks_for_reading_order():
    p = implementer_prompt("# PRD", Path("/h"), None)
    assert "## Reading order" in p


def test_brainstorm_prompt_gives_exit_and_approve_steps():
    p = brainstorm_prompt(Path("docs/PRD.md"))
    assert "/exit" in p and "orch approve prd" in p
