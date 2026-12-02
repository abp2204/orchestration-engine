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


def test_reviewer_guide_orders_files_and_flags_undescribed():
    from orch.pr_body import render_reviewer_guide
    guide = render_reviewer_guide(
        [("src/states.py", "the table"), ("src/engine.py", "handlers"), ("gone.py", "deleted from plan")],
        {"src/engine.py": (120, 4), "src/states.py": (40, 0), "uv.lock": (300, 0), "src/util.py": (12, 1)},
        since_review=None)
    lines = guide.splitlines()
    assert lines[0] == "## Reviewer guide"
    rows = [l for l in lines if l.startswith("| ") and l[2].isdigit()]
    assert rows[0].startswith("| 1 | `src/states.py` | +40 −0 | the table")
    assert rows[1].startswith("| 2 | `src/engine.py` | +120 −4 | handlers")
    assert "gone.py" not in guide
    assert "Also changed, not described: `uv.lock` (+300 −0), `src/util.py` (+12 −1)" in guide


def test_reviewer_guide_since_last_review():
    from orch.pr_body import render_reviewer_guide
    guide = render_reviewer_guide([("a.py", "x")], {"a.py": (1, 0)}, since_review=(0, ["a.py", "b.py"]))
    assert "### Changed since review 0" in guide
    assert "- `a.py`\n- `b.py`" in guide


def test_reviewer_guide_without_order_lists_by_size():
    from orch.pr_body import render_reviewer_guide
    guide = render_reviewer_guide([], {"small.py": (1, 0), "big.py": (50, 5)}, since_review=None)
    rows = [l for l in guide.splitlines() if l.startswith("| ") and l[2].isdigit()]
    assert rows[0].startswith("| 1 | `big.py`") and "no reading order" in guide.lower()


def test_guide_goes_first_in_body():
    body = render_pr_body("T", IMPL, ["a"], [], {}, guide="## Reviewer guide\n\nX")
    assert body.index("## Reviewer guide") < body.index("## Implementation summary")


def test_reviewer_guide_dedupes_paths():
    from orch.pr_body import render_reviewer_guide
    guide = render_reviewer_guide([("a.py", "first"), ("a.py", "again")], {"a.py": (1, 0)}, since_review=None)
    assert guide.count("`a.py`") == 1 and "first" in guide
