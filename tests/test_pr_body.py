from datetime import datetime, timezone

from orch.handoffs import ReviewHandoff
from orch.pr_body import acceptance_from_prd, render_pr_body, section
from orch.states import Event as E, State as S
from orch.store import EventRecord

IMPL = "## Summary\nJEV-powered schema mapping.\n\n## Files changed\n- main.py\n\n## How to verify\nrun\n"
PRD = "# Row validation\n\n## Context\nx\n\n## Acceptance criteria\n- Flag duplicate targets\n- Reject ambiguous plants\n\n## Out of scope\n- UI\n"


def rec(event, actor, rev, frm=S.REVIEWING, to=S.REPAIRING):
    return EventRecord(at=datetime.now(timezone.utc), from_state=frm, event=event, to_state=to, revision=rev, actor=actor)


def plain(body):
    return [l.replace("**", "").lstrip("- ") for l in body.splitlines()]


def test_activity_lists_fail_then_pass():
    events = [
        rec(E.PLAN_APPROVED, "human", 0),
        rec(E.IMPLEMENTED, "implementer", 0),
        rec(E.PR_OPENED, "orchestrator", 0),
        rec(E.REVIEW_FAILED, "reviewer", 0),
        rec(E.REPAIRED, "implementer", 1),
        rec(E.REVIEW_PASSED, "reviewer", 1),
    ]
    reviews = {0: ReviewHandoff(verdict="fail", checks_run=[], findings=[
        {"severity": "minor", "file": "a", "summary": "style"},
        {"severity": "blocking", "file": "main.py", "line": 4, "summary": "ambiguous plant resolution"}])}
    lines = plain(render_pr_body("Row validation", IMPL, ["a"], events, reviews))
    expected = [
        "Initial implementation · Implementer · Revision 0",
        "Blocking finding: ambiguous plant resolution · Reviewer · Revision 0",
        "Repair · Implementer · Revision 1",
        "Independent review passed · Reviewer · Revision 1",
    ]
    idx = [lines.index(e) for e in expected]
    assert idx == sorted(idx)


def test_tests_events_in_activity():
    events = [rec(E.TESTS_FAILED, "orchestrator", 0), rec(E.TESTS_PASSED, "orchestrator", 1)]
    lines = plain(render_pr_body("T", IMPL, [], events, {}))
    assert "Tests failed · Orchestrator · Revision 0" in lines
    assert "Tests passed · Orchestrator · Revision 1" in lines


def test_acceptance_from_prd():
    assert acceptance_from_prd(PRD) == ["Flag duplicate targets", "Reject ambiguous plants"]


def test_summary_section_extracted():
    body = render_pr_body("T", IMPL, ["Flag duplicate targets"], [], {})
    assert "## Implementation summary\n\nJEV-powered schema mapping." in body
    assert "- [ ] Flag duplicate targets" in body
    assert "a human merges" in body


def test_section_missing_returns_empty():
    assert section("# x\n", "## Nope") == ""
