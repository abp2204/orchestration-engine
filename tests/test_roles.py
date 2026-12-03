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


def test_brainstorm_prompt_gives_approve_steps_and_keeps_pane():
    p = brainstorm_prompt(Path("docs/PRD.md"))
    assert "orch approve prd" in p and "`y`" in p and "Don't tell them to exit" in p
    assert "This is a replan" not in p
    assert "branch `feat/prd`" in brainstorm_prompt(Path("docs/PRD.md"), "Work is on branch `feat/prd`.")


def test_interactive_settings_wire_signals_and_allow_rules():
    s = settings_for("implementer", interactive=True)
    assert "orch.signals stop" in s["hooks"]["Stop"][0]["hooks"][0]["command"]
    assert "orch.signals prompt" in s["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
    assert "Bash" in s["permissions"]["allow"]
    assert "orch.guard implementer" in s["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert "Stop" not in settings_for("implementer")["hooks"]  # headless: exit code is the signal
    b = settings_for("brainstorm", interactive=True)
    assert "Bash" not in b["permissions"]["allow"] and "UserPromptSubmit" not in b["hooks"]


def test_replanned_implementer_updates_existing_work():
    p = implementer_prompt("# T", Path("/h"), None, replanned=True)
    assert "The plan changed" in p
