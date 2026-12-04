"""A readable report for the human, written whenever a run stops in NEEDS_HUMAN_ATTENTION."""

from pathlib import Path

from orch.handoffs import ReviewHandoff
from orch.states import State
from orch.store import EventRecord, RunState

RETRYABLE = ("tests failed", "no commits", "protected path changed", "invalid handoff", "agent exited",
             "no tests committed", "QA changed a non-test file")


def _decisions(run: RunState, budget: int) -> list[str]:
    reason = run.reason or ""
    resume = f"orch resume {run.slug}"
    out = []
    tests_stage = run.failed_from in (State.WRITING_TESTS, State.REVIEWING_TESTS)
    if reason.startswith("test review rounds spent"):
        out.append(f"Give QA one more round with the last rejection: `{resume}`")
    elif reason.startswith("revision budget spent") or "budget spent" in reason:
        out.append(f"Grant one more repair round: `{resume} --budget {budget + 1}`")
    if reason.startswith("uncommitted") and run.failed_from == State.IMPLEMENTING:
        out.append(f"Commit, stash or discard those changes, then continue: `{resume}`. If the implementer's "
                   "commits and handoff are already in place, orch goes straight on to the PR without rerunning it")
    elif reason.startswith(RETRYABLE) or reason.endswith("timed out") or reason.startswith("uncommitted"):
        out.append(f"Let the agent retry this step: `{resume}`")
    if reason.startswith(RETRYABLE) or reason.endswith("timed out") or reason.startswith("uncommitted"):
        if run.failed_from in (State.IMPLEMENTING, State.REPAIRING):
            out.append(f"Or fix it yourself, commit on `{run.branch}` (working tree clean), "
                       f"and accept your fix without rerunning the agent: `{resume} --accept`")
    if tests_stage:
        out.append(f"Or write or fix the tests yourself, commit them on `{run.branch}`, and accept them as "
                   f"approved: `{resume} --accept`")
    if not out:
        out.append(f"Investigate, then retry: `{resume}`")
    accept = " (and `accept` for `--accept`)" if any("--accept" in d for d in out) else ""
    out.append(f"If orch is still open in its tmux pane, type `y` there instead of running `{resume}`{accept}")
    if run.pr_number:
        out.append(f"Abandon: close PR #{run.pr_number} and delete branch `{run.branch}`")
    else:
        out.append(f"Abandon: delete branch `{run.branch}`")
    return [f"- [ ] {d}" for d in out]


def render_attention(run: RunState, events: list[EventRecord], last_review: ReviewHandoff | None,
                     test_tail: str | None, log_paths: list[Path], pr_url: str | None, budget: int) -> str:
    parts = [f"# Needs your attention: {run.title}", "## What happened"]
    happened = [
        f"- **Reason:** {run.reason}",
        f"- **Stopped in:** `{run.failed_from}`",
        f"- **Revision {run.revision} of {budget}**",
        f"- **Branch:** `{run.branch}`",
    ]
    if run.pr_number:
        happened.append(f"- **PR:** {pr_url or '#' + str(run.pr_number)}")
    parts.append("\n".join(happened))

    evidence = []
    if last_review and last_review.blocking:
        evidence.append("Blocking findings from the last review:\n")
        for f in last_review.blocking:
            loc = f"{f.file}:{f.line}" if f.line is not None else f.file
            evidence.append(f"- `{loc}` — {f.summary}" + (f" (repro: {f.repro})" if f.repro else ""))
    if test_tail:
        evidence.append(f"\nLast test output:\n\n```\n{test_tail.strip()}\n```")
    if log_paths:
        evidence.append("\nAgent logs:\n\n" + "\n".join(f"- `{p}`" for p in log_paths))
    parts += ["## Evidence", "\n".join(evidence).strip() or "_No extra evidence recorded._"]

    parts += ["## Decisions", "\n".join(_decisions(run, budget))]

    timeline = [f"- {e.at:%H:%M} `{e.from_state}` → `{e.to_state}` ({e.event}, {e.actor}, rev {e.revision})"
                + (f" — {e.note}" if e.note else "") for e in events[-10:]]
    parts += ["## Timeline", "\n".join(timeline) or "_No events._"]
    return "\n\n".join(parts) + "\n"
