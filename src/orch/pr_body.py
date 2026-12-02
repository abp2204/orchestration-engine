"""The PR body is rebuilt from the event log after every transition: the PR is the record."""

from orch.handoffs import ReviewHandoff
from orch.states import Event
from orch.store import EventRecord

FOOTER = "_Orchestrated by orch. Agents commented; a human merges._"


def section(markdown: str, heading: str) -> str:
    """Body text under `heading` up to the next heading of the same or higher level."""
    level = len(heading) - len(heading.lstrip("#"))
    out, inside = [], False
    for line in markdown.splitlines():
        stripped = line.strip()
        if stripped == heading:
            inside = True
            continue
        if inside and stripped.startswith("#") and len(stripped) - len(stripped.lstrip("#")) <= level:
            break
        if inside:
            out.append(line)
    return "\n".join(out).strip()


def acceptance_from_prd(prd: str) -> list[str]:
    items = []
    for line in section(prd, "## Acceptance criteria").splitlines():
        s = line.strip()
        if s.startswith(("- ", "* ")):
            items.append(s[2:].removeprefix("[ ] ").removeprefix("[x] ").strip())
    return items


def _activity_line(rec: EventRecord, reviews: dict[int, ReviewHandoff]) -> str | None:
    labels = {
        Event.IMPLEMENTED: "Initial implementation",
        Event.REPAIRED: "Repair",
        Event.REVIEW_PASSED: "Independent review passed",
        Event.TESTS_FAILED: "Tests failed",
        Event.TESTS_PASSED: "Tests passed",
    }
    if rec.event == Event.REVIEW_FAILED:
        review = reviews.get(rec.revision)
        first = review.blocking[0].summary if review and review.blocking else "review failed"
        what = f"Blocking finding: {first}"
    elif rec.event in labels:
        what = labels[rec.event]
    else:
        return None
    return f"- **{what}** · {rec.actor.capitalize()} · Revision {rec.revision}"


def render_pr_body(title: str, implementation_md: str, acceptance: list[str],
                   events: list[EventRecord], reviews: dict[int, ReviewHandoff]) -> str:
    summary = section(implementation_md, "## Summary") or "_No summary yet._"
    criteria = "\n".join(f"- [ ] {a}" for a in acceptance) or "_None listed in the PRD._"
    activity = [line for rec in events if (line := _activity_line(rec, reviews))]
    return "\n\n".join([
        f"_Task: {title}_",
        "## Implementation summary", summary,
        "## Acceptance criteria", criteria,
        "## Agent activity", "\n".join(activity) or "_No agent activity yet._",
        "---", FOOTER,
    ]) + "\n"
