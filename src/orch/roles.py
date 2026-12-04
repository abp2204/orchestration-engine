"""Per-role Claude Code settings (hook wiring) and prompts."""

import json
import shlex
import sys
from importlib.resources import files
from pathlib import Path

from orch.guard import Role
from orch.handoffs import Finding, ReviewHandoff, TestReviewHandoff


ALLOW = {"implementer": ["Bash", "Edit", "Write", "MultiEdit", "NotebookEdit"],
         "reviewer": ["Bash", "Write"], "brainstorm": ["Edit", "Write"],
         "qa": ["Bash", "Edit", "Write", "MultiEdit", "NotebookEdit"], "test_review": ["Bash", "Write"]}


def settings_for(role: Role, interactive: bool = False) -> dict:
    """The guard on every mutating tool call; for interactive panes also the done/steer signals and
    allow rules, so the agent never stops on a permission prompt (the guard is the real gate)."""
    py = shlex.quote(sys.executable)
    settings = {
        "hooks": {
            "PreToolUse": [
                {"matcher": "Bash|Edit|Write|MultiEdit|NotebookEdit",
                 "hooks": [{"type": "command", "command": f"{py} -I -m orch.guard {role}"}]}
            ]
        }
    }
    if interactive:
        settings["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": f"{py} -I -m orch.signals stop"}]}]
        if role != "brainstorm":  # brainstorming is all human input; only steering of a working agent is logged
            settings["hooks"]["UserPromptSubmit"] = [
                {"hooks": [{"type": "command", "command": f"{py} -I -m orch.signals prompt"}]}]
        settings["permissions"] = {"allow": ALLOW[role]}
    return settings


def _template(name: str) -> str:
    return files("orch.prompts").joinpath(f"{name}.md").read_text()


def _finding_line(f: Finding) -> str:
    loc = f"{f.file}:{f.line}" if f.line is not None else f.file
    repro = f" Repro: {f.repro}" if f.repro else ""
    return f"- [{f.severity}] {loc} — {f.summary}.{repro}"


def implementer_prompt(prd: str, handoff_dir: Path, findings: list[Finding] | None,
                       test_failure: str | None = None, protected: list[str] | None = None,
                       replanned: bool = False, leftover: list[str] | None = None,
                       tests_md: str | None = None, feedback_file: Path | None = None) -> str:
    repair = ""
    if tests_md:
        repair += ("\n## Acceptance tests (already written)\n\nA QA agent wrote tests for this task before you "
                   "started, and the author of the plan approved them. Your job is to make them pass. They are "
                   "under the protected paths, so you cannot change them; if one looks wrong, say so in your "
                   "handoff. QA's notes, including the interface the tests expect:\n\n" + tests_md.strip() + "\n")
    if findings:
        repair += ("\n## Repair round\n\nThe reviewer found these problems. Fix every blocking one:\n\n"
                   + "\n".join(_finding_line(f) for f in findings) + "\n")
    elif test_failure:
        repair += ("\n## Repair round\n\nThe test suite failed. Make it pass without editing the tests:\n\n"
                   f"```\n{test_failure}\n```\n")
    elif replanned:
        repair += ("\n## The plan changed\n\nThis branch already has work toward an earlier version of this task, "
                  "and there may be uncommitted changes from a round that was stopped. Update the work to match "
                  "the task above: keep what still fits, change or remove what doesn't, and commit.\n")
    if leftover:
        repair += ("\n## Uncommitted changes from an interrupted round\n\n"
                   + "\n".join(f"- `{p}`" for p in leftover[:20])
                   + "\n\nThese were left by a round that was stopped. Keep what fits the task, discard "
                     "the rest (`git checkout -- <file>`, delete new files), and commit.\n")
    if feedback_file and (findings or test_failure):
        repair += f"\n(This round's feedback is also saved in `{feedback_file}`.)\n"
    return _template("implementer").format(
        prd=prd, protected=", ".join(protected or ["tests/"]), repair=repair, handoff_dir=handoff_dir)


def reviewer_prompt(prd: str, pr_number: int, handoff_dir: Path, revision: int,
                    test_command: list[str], review_context: list[str], qa_tests: bool = False) -> str:
    context = (" and against these reference files: " + ", ".join(f"`{c}`" for c in review_context)) if review_context else ""
    if qa_tests:
        context += (". The tests were written by a QA agent from the PRD before implementation and approved by "
                    "the plan's author; the implementer could not change them. Review the implementation, and "
                    "report a criterion the tests miss as a finding")
    return _template("reviewer").format(
        prd=prd, pr_number=pr_number, handoff_dir=handoff_dir, revision=revision,
        test_command=shlex.join(test_command), context=context,
        schema=json.dumps(ReviewHandoff.model_json_schema(), indent=2))


def qa_prompt(prd: str, handoff_dir: Path, protected: list[str], test_command: list[str],
              feedback: str | None = None, feedback_file: Path | None = None, replanned: bool = False,
              round_no: int = 0, leftover: list[str] | None = None) -> str:
    rework = ""
    if feedback:
        rework = ("\n## Rework (round {n})\n\nThe plan's author reviewed your tests and sent them back. "
                  "Address every point, commit, and write a fresh handoff:\n\n{fb}\n").format(n=round_no, fb=feedback.strip())
        if feedback_file:
            rework += f"\n(Also saved in `{feedback_file}`.)\n"
    elif replanned:
        rework = ("\n## The plan changed\n\nTests for an earlier version of this task may already be on this "
                  "branch. Update them to match the task above: keep what still fits, change or remove the rest.\n")
    if leftover:
        rework += ("\n## Uncommitted changes from an interrupted round\n\n"
                   + "\n".join(f"- `{p}`" for p in leftover[:20])
                   + "\n\nThese were left by a round that was stopped. Keep what fits, discard the rest, and commit.\n")
    return _template("qa").format(prd=prd, handoff_dir=handoff_dir, protected=", ".join(protected),
                                  test_command=shlex.join(test_command), rework=rework)


def test_review_prompt(prd: str, tests_md: str, test_run: str, handoff_dir: Path, round_no: int,
                       budget: int) -> str:
    return _template("test_review").format(
        prd=prd, tests_md=tests_md.strip(), test_run=test_run.strip() or "(no output)", handoff_dir=handoff_dir,
        round_no=round_no, rounds_left=max(budget - round_no, 0),
        schema=json.dumps(TestReviewHandoff.model_json_schema(), indent=2))


def brainstorm_prompt(task_path: Path, replan_note: str = "") -> str:
    replan = ""
    if replan_note:
        replan = ("\n## This is a replan\n\nThe user stopped a run in progress to change the plan. "
                  f"{replan_note} Start by asking what they want to change, then update the file.\n")
    return _template("brainstorm").format(task_path=task_path, slug=Path(task_path).stem.lower(), replan=replan)
