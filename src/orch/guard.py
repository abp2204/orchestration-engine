"""Claude Code PreToolUse hook. Exit code 2 blocks the tool call and shows the reason to the agent.

Usage (from a role's settings file): python -I -m orch.guard <implementer|reviewer|brainstorm>
Env: ORCH_HANDOFF_DIR, ORCH_PROTECTED (colon-separated), ORCH_TARGET, ORCH_TASK_PATH.
"""

import json
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Literal, NamedTuple

Role = Literal["implementer", "reviewer", "brainstorm"]

WRITE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
SHELLS = {"bash", "sh", "zsh", "dash"}
PREFIX_WORDS = {"sudo", "env", "command", "exec", "nohup", "time", "xargs"}
SEPARATORS = re.compile(r"\|\||&&|[;|&\n]")
UNPARSABLE_DANGER = re.compile(
    r"\bgh\s+pr\s+(merge|ready|close)\b|\bgh\s+api\b.*merge|--approve"
    r"|\bgit\s+(push|checkout|switch|rebase|commit)\b|\breset\s+--hard\b"
)


class Decision(NamedTuple):
    allow: bool
    reason: str


ALLOW = Decision(True, "")


def _deny(reason: str) -> Decision:
    return Decision(False, f"Blocked by orch: {reason}. The orchestrator owns this step.")


def _segments(command: str) -> list[str]:
    flat = command.replace("$(", ";").replace("`", ";").replace(")", ";")
    return [s.strip() for s in SEPARATORS.split(flat) if s.strip()]


def _strip_prefixes(tokens: list[str]) -> list[str]:
    i = 0
    while i < len(tokens) and (re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[i]) or tokens[i] in PREFIX_WORDS):
        i += 1
    return tokens[i:]


def _git_subcommand(args: list[str]) -> tuple[str, list[str]]:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in ("-C", "-c", "--git-dir", "--work-tree") else 1
    return (args[i], args[i + 1:]) if i < len(args) else ("", [])


def _check_tokens(role: Role, tokens: list[str]) -> Decision:
    tokens = _strip_prefixes(tokens)
    if not tokens:
        return ALLOW
    head = os.path.basename(tokens[0])
    if head in SHELLS and "-c" in tokens:
        i = tokens.index("-c")
        return _check_bash(role, tokens[i + 1]) if i + 1 < len(tokens) else ALLOW
    if head == "gh":
        args = tokens[1:]
        if args[:1] == ["pr"] and args[1:2] and args[1] in ("merge", "ready", "close"):
            return _deny(f"agents may not run `gh pr {args[1]}`")
        if args[:2] == ["pr", "review"] and ("--approve" in args or "-a" in args):
            return _deny("agents may not approve PRs")
        if args[:1] == ["api"] and any("merge" in a for a in args):
            return _deny("agents may not merge through the GitHub API")
        return ALLOW
    if head == "git":
        sub, rest = _git_subcommand(tokens[1:])
        if sub == "push":
            return _deny("agents may not push; the orchestrator pushes")
        if sub in ("checkout", "switch", "rebase"):
            return _deny(f"agents may not run `git {sub}`")
        if sub == "reset" and "--hard" in rest:
            return _deny("agents may not hard-reset")
        if sub == "commit" and role != "implementer":
            return _deny(f"the {role} may not commit")
    return ALLOW


def _check_bash(role: Role, command: str) -> Decision:
    for seg in _segments(command):
        try:
            tokens = shlex.split(seg)
        except ValueError:
            if UNPARSABLE_DANGER.search(seg):
                return _deny("unparsable command mentions a restricted git/gh operation")
            continue
        d = _check_tokens(role, tokens)
        if not d.allow:
            return d
    return ALLOW


def _under(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _check_write(role: Role, raw: str, cwd: Path, handoff_dir: Path, protected: list[str]) -> Decision:
    path = Path(raw)
    path = (path if path.is_absolute() else cwd / path).resolve()
    hd = handoff_dir.resolve()
    if role == "brainstorm":
        task = os.environ.get("ORCH_TASK_PATH")
        if task and path == Path(task).resolve():
            return ALLOW
        return _deny("the brainstorm agent may only edit the task file")
    if _under(path, hd):
        return ALLOW
    if role == "reviewer":
        return _deny("the reviewer is read-only; write only your handoff file")
    root = Path(os.environ.get("ORCH_TARGET") or cwd).resolve()
    if not _under(path, root):
        return ALLOW
    rel = path.relative_to(root).as_posix()
    if rel == ".orch" or rel.startswith(".orch/"):
        return _deny("orchestrator state is off limits")
    for p in protected:
        if (p.endswith("/") and (rel.startswith(p) or rel == p.rstrip("/"))) or rel == p:
            return _deny(f"`{p}` is protected; tests belong to the human")
    return ALLOW


def decide(role: Role, payload: dict, handoff_dir: Path, protected: list[str]) -> Decision:
    tool = payload.get("tool_name", "")
    inp = payload.get("tool_input") or {}
    cwd = Path(payload.get("cwd") or os.getcwd())
    if tool == "Bash":
        return _check_bash(role, inp.get("command", ""))
    if tool in WRITE_TOOLS:
        raw = inp.get("file_path") or inp.get("notebook_path")
        if not raw:
            return ALLOW
        return _check_write(role, raw, cwd, handoff_dir, protected)
    return ALLOW


def main() -> int:
    role = sys.argv[1] if len(sys.argv) > 1 else ""
    if role not in ("implementer", "reviewer", "brainstorm"):
        print(f"orch.guard: unknown role {role!r}", file=sys.stderr)
        return 2
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError:
        print("orch.guard: could not parse hook input", file=sys.stderr)
        return 2
    handoff_dir = Path(os.environ.get("ORCH_HANDOFF_DIR", ".orch/none"))
    protected = [p for p in os.environ.get("ORCH_PROTECTED", "").split(":") if p]
    d = decide(role, payload, handoff_dir, protected)
    if not d.allow:
        print(d.reason, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
