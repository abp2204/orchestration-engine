"""Per-role Claude Code settings (hook wiring) and prompts."""

import json
import shlex
import sys
from importlib.resources import files
from pathlib import Path

from orch.guard import Role
from orch.handoffs import Finding, ReviewHandoff


def settings_for(role: Role) -> dict:
    command = f"{shlex.quote(sys.executable)} -I -m orch.guard {role}"
    return {
        "hooks": {
            "PreToolUse": [
                {"matcher": "Bash|Edit|Write|MultiEdit|NotebookEdit",
                 "hooks": [{"type": "command", "command": command}]}
            ]
        }
    }


def _template(name: str) -> str:
    return files("orch.prompts").joinpath(f"{name}.md").read_text()


def _finding_line(f: Finding) -> str:
    loc = f"{f.file}:{f.line}" if f.line is not None else f.file
    repro = f" Repro: {f.repro}" if f.repro else ""
    return f"- [{f.severity}] {loc} — {f.summary}.{repro}"


def implementer_prompt(prd: str, handoff_dir: Path, findings: list[Finding] | None,
                       test_failure: str | None = None, protected: list[str] | None = None) -> str:
    repair = ""
    if findings:
        repair = ("\n## Repair round\n\nThe reviewer found these problems. Fix every blocking one:\n\n"
                  + "\n".join(_finding_line(f) for f in findings) + "\n")
    elif test_failure:
        repair = ("\n## Repair round\n\nThe test suite failed. Make it pass without editing the tests:\n\n"
                  f"```\n{test_failure}\n```\n")
    return _template("implementer").format(
        prd=prd, protected=", ".join(protected or ["tests/"]), repair=repair, handoff_dir=handoff_dir)


def reviewer_prompt(prd: str, pr_number: int, handoff_dir: Path, revision: int,
                    test_command: list[str], review_context: list[str]) -> str:
    context = (" and against these reference files: " + ", ".join(f"`{c}`" for c in review_context)) if review_context else ""
    return _template("reviewer").format(
        prd=prd, pr_number=pr_number, handoff_dir=handoff_dir, revision=revision,
        test_command=shlex.join(test_command), context=context,
        schema=json.dumps(ReviewHandoff.model_json_schema(), indent=2))


def brainstorm_prompt(task_path: Path) -> str:
    return _template("brainstorm").format(task_path=task_path, slug=Path(task_path).stem.lower())
