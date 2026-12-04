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
        Event.TESTS_WRITTEN: "Acceptance tests written before the code",
        Event.TESTS_APPROVED: "Tests approved by the plan's author",
    }
    if rec.event == Event.HUMAN_STEERED:
        role, _, said = rec.note.partition(": ")
        return f"- **Human steered the {role}**: \u201c{said}\u201d · Revision {rec.revision}"
    if rec.event == Event.REPLAN:
        return f"- **Plan changed**: the human sent the run back to brainstorming from {rec.from_state}"
    if rec.event == Event.TESTS_REJECTED:
        return f"- **Tests sent back to QA**: {rec.note} · Brainstorm · Test round {rec.revision}"
    if rec.event == Event.TESTS_PASSED and rec.note == "no tests collected":
        return f"- **No tests ran** (the test command collected none) · Orchestrator · Revision {rec.revision}"
    if rec.event == Event.REVIEW_FAILED:
        review = reviews.get(rec.revision)
        first = review.blocking[0].summary if review and review.blocking else "review failed"
        what = f"Blocking finding: {first}"
    elif rec.event in labels:
        what = labels[rec.event]
    else:
        return None
    actor = {"qa": "QA"}.get(rec.actor, rec.actor.capitalize())
    note = f" ({rec.note})" if rec.event == Event.TESTS_WRITTEN and rec.note else ""
    return f"- **{what}**{note} · {actor} · Revision {rec.revision}"


def render_reviewer_guide(order: list[tuple[str, str]], numstat: dict[str, tuple[int, int]],
                          since_review: tuple[int, list[str]] | None) -> str:
    """Which files to read, in what order, and why — so a human can review the PR in one pass."""
    ordered, described = [], set()
    for path, why in order:
        if path in numstat and path not in described:
            ordered.append((path, why))
            described.add(path)
    rest = sorted((p for p in numstat if p not in described), key=lambda p: -sum(numstat[p]))
    lines = ["## Reviewer guide", ""]
    if not ordered:
        lines += ["_The implementer gave no reading order; files are listed largest change first._", ""]
        ordered, rest = [(p, "") for p in rest], []
    total = sum(a + d for a, d in numstat.values())
    lines += [f"{len(numstat)} files, {total} lines changed. Read top to bottom.", "",
              "| # | File | +/− | Why read it |", "|---|---|---|---|"]
    for i, (path, why) in enumerate(ordered, 1):
        add, dele = numstat[path]
        lines.append(f"| {i} | `{path}` | +{add} −{dele} | {why.replace('|', '/')} |")
    if rest:
        lines += ["", "Also changed, not described: " + ", ".join(
            f"`{p}` (+{numstat[p][0]} −{numstat[p][1]})" for p in rest)]
    if since_review:
        rev, files = since_review
        lines += ["", f"### Changed since review {rev} (the repair for its findings)", "",
                  *([f"- `{f}`" for f in files] or ["_Nothing._"])]
    return "\n".join(lines)


def render_pr_body(title: str, implementation_md: str, acceptance: list[str],
                   events: list[EventRecord], reviews: dict[int, ReviewHandoff], guide: str = "",
                   tests_md: str = "") -> str:
    summary = section(implementation_md, "## Summary") or "_No summary yet._"
    criteria = "\n".join(f"- [ ] {a}" for a in acceptance) or "_None listed in the PRD._"
    activity = [line for rec in events if (line := _activity_line(rec, reviews))]
    coverage = section(tests_md, "## Criteria coverage") if tests_md else ""
    tests = ["## Acceptance tests",
             "_Written by a QA agent from the approved task before any code, approved by the plan's author, "
             "and protected from the implementer._\n\n" + coverage] if coverage else []
    return "\n\n".join([
        *([guide] if guide else []),
        f"_Task: {title}_",
        "## Implementation summary", summary,
        "## Acceptance criteria", criteria,
        *tests,
        "## Agent activity", "\n".join(activity) or "_No agent activity yet._",
        "---", FOOTER,
    ]) + "\n"
