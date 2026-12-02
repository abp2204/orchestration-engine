from datetime import datetime, timezone
from pathlib import Path

from orch.attention import render_attention
from orch.handoffs import ReviewHandoff
from orch.states import Event as E, State as S
from orch.store import EventRecord, RunState


def run(reason, failed_from=S.REVIEWING, pr=5):
    return RunState(slug="row-validation", task_path="tasks/row-validation.md", title="Row validation",
                    state=S.NEEDS_HUMAN_ATTENTION, revision=2, branch="feat/row-validation",
                    pr_number=pr, reason=reason, failed_from=failed_from)


REVIEW = ReviewHandoff(verdict="fail", checks_run=["pytest"], findings=[
    {"severity": "blocking", "file": "main.py", "line": 40, "summary": "Station 7 resolved without area", "repro": "orch x"}])


def test_budget_reason_offers_budget_bump():
    md = render_attention(run("revision budget spent"), [], REVIEW, None, [], "https://x/pull/5", budget=2)
    assert "orch resume row-validation --budget 3" in md
    assert "Revision 2 of 2" in md


def test_tests_failed_includes_tail_in_fence():
    md = render_attention(run("tests failed, budget spent", S.VALIDATING), [], None, "E   assert 1 == 2", [], None, budget=2)
    assert "```\nE   assert 1 == 2\n```" in md
    assert "orch resume row-validation --budget 3" in md


def test_timeout_offers_retry():
    md = render_attention(run("implement timed out", S.IMPLEMENTING), [], None, None, [Path("/l/i.log")], None, budget=2)
    assert "`orch resume row-validation`" in md
    assert "/l/i.log" in md


def test_findings_listed_with_location():
    md = render_attention(run("revision budget spent"), [], REVIEW, None, [], None, budget=2)
    assert "main.py:40" in md and "Station 7 resolved without area" in md


def test_abandon_always_offered():
    md = render_attention(run("no commits", S.IMPLEMENTING, pr=None), [], None, None, [], None, budget=2)
    assert "Abandon" in md and "feat/row-validation" in md
    md2 = render_attention(run("no commits", S.REPAIRING), [], None, None, [], None, budget=2)
    assert "close PR #5" in md2


def test_timeline_last_ten():
    evs = [EventRecord(at=datetime(2026, 12, 2, tzinfo=timezone.utc), from_state=S.REVIEWING, event=E.REVIEW_FAILED,
                       to_state=S.REPAIRING, revision=i, actor="reviewer", note=f"n{i}") for i in range(12)]
    md = render_attention(run("revision budget spent"), evs, None, None, [], None, budget=2)
    ends = [l.rsplit(" — ", 1)[-1] for l in md.splitlines() if " — n" in l]
    assert ends == [f"n{i}" for i in range(2, 12)]


def test_agent_step_failure_offers_accept():
    md = render_attention(run("no commits", S.IMPLEMENTING), [], None, None, [], None, budget=2)
    assert "`orch resume row-validation --accept`" in md
    md2 = render_attention(run("revision budget spent"), [], REVIEW, None, [], None, budget=2)
    assert "--accept" not in md2
