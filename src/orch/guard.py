"""Claude Code PreToolUse hook. Exit code 2 blocks the tool call and shows the reason to the agent.

Usage (from a role's settings file): python -I -m orch.guard <implementer|reviewer|brainstorm|qa|test_review>
Env: ORCH_HANDOFF_DIR, ORCH_PROTECTED (colon-separated), ORCH_TARGET, ORCH_TASK_PATH,
ORCH_TURN_FILE + ORCH_TURN_ID (the turn lock: an agent may only change things during its own turn).
"""

import json
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Literal, NamedTuple

Role = Literal["implementer", "reviewer", "brainstorm", "qa", "test_review"]
ROLES = ("implementer", "reviewer", "brainstorm", "qa", "test_review")
COMMITTERS = ("implementer", "qa")

WRITE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
SHELLS = {"bash", "sh", "zsh", "dash"}
# wrapper -> options that take a value (so the value is skipped too)
WRAPPERS = {"sudo": {"-u", "-g"}, "env": {"-u", "-C", "-S"}, "command": set(), "exec": set(), "nohup": set(),
            "time": set(), "xargs": {"-I", "-n", "-P", "-L", "-d"}, "nice": {"-n"}, "stdbuf": {"-i", "-o", "-e"},
            "timeout": {"-s", "-k"}}
OPERATORS = {";", "&", "&&", "|", "||", "\n", "(", ")", "`", "$", "<", ">", "<<", ">>", ";;", "|&", "&>"}
PUNCT = ";&|()<>\n`"
UNPARSABLE_DANGER = re.compile(
    r"\bgh\s+pr\s+(merge|ready|close|create)\b|\bgh\s+api\b.*merge|--approve"
    r"|\bgit\s+(push|checkout|switch|rebase)\b|\breset\s+--hard\b|--amend"
)
GH_GLOBAL_OPTS = {"-R", "--repo"}
REVIEWER_GH_PR_WRITES = {"comment", "edit", "checkout", "create", "reopen", "lock", "unlock"}
GH_API_WRITE_FLAGS = {"-f", "-F", "--field", "--raw-field", "--input"}


class Decision(NamedTuple):
    allow: bool
    reason: str


ALLOW = Decision(True, "")


def _deny(reason: str) -> Decision:
    return Decision(False, f"Blocked by orch: {reason}. The orchestrator owns this step.")


def _tokens(command: str) -> list[str]:
    """Tokenize like a shell: operators only split outside quotes. Raises ValueError on bad quoting."""
    lex = shlex.shlex(command, posix=True, punctuation_chars=PUNCT)
    lex.whitespace = " \t\r"
    lex.whitespace_split = True
    return list(lex)


def _segments(tokens: list[str]) -> list[list[str]]:
    segs, cur = [], []
    for t in tokens:
        if t in OPERATORS or set(t) <= set(PUNCT):
            if cur:
                segs.append(cur)
            cur = []
        else:
            cur.append(t)
    if cur:
        segs.append(cur)
    return segs


def _substitutions(token: str) -> list[str]:
    """Bodies of $(...) and `...` found inside a (quoted) token."""
    out, i = [], 0
    while i < len(token):
        if token.startswith("$(", i):
            depth, j = 1, i + 2
            while j < len(token) and depth:
                depth += {"(": 1, ")": -1}.get(token[j], 0)
                j += 1
            out.append(token[i + 2: j - 1])
            i = j
        elif token[i] == "`":
            j = token.find("`", i + 1)
            j = len(token) if j == -1 else j
            out.append(token[i + 1: j])
            i = j + 1
        else:
            i += 1
    return out


def _strip_prefixes(tokens: list[str]) -> list[str]:
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t):
            i += 1
            continue
        if t in WRAPPERS:
            takes_value = WRAPPERS[t]
            i += 1
            while i < len(tokens) and tokens[i].startswith("-"):
                i += 2 if tokens[i] in takes_value else 1
            if t == "timeout" and i < len(tokens):
                i += 1  # the duration
            continue
        break
    return tokens[i:]


def _git_subcommand(args: list[str]) -> tuple[str, list[str]]:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in ("-C", "-c", "--git-dir", "--work-tree") else 1
    return (args[i], args[i + 1:]) if i < len(args) else ("", [])


def _gh_args(args: list[str]) -> list[str]:
    """Drop gh's -R/--repo option wherever it appears so subcommands line up."""
    out, skip = [], False
    for a in args:
        if skip:
            skip = False
            continue
        if a in GH_GLOBAL_OPTS:
            skip = True
            continue
        if a.startswith("--repo="):
            continue
        out.append(a)
    return out


def _check_gh(role: Role, args: list[str]) -> Decision:
    args = _gh_args(args)
    if args[:1] == ["pr"] and len(args) > 1:
        sub = args[1]
        if sub in ("merge", "ready", "close"):
            return _deny(f"agents may not run `gh pr {sub}`")
        if sub == "create":  # gh pr create can push the branch itself; orch pushes and opens the PR
            return _deny("agents may not open PRs; orch pushes the branch and opens the PR after review")
        if sub == "review" and ("--approve" in args or "-a" in args):
            return _deny("agents may not approve PRs")
        if role == "reviewer" and (sub in REVIEWER_GH_PR_WRITES or sub == "review"):
            return _deny("the reviewer is read-only; the orchestrator posts your review from review.json")
        if role in ("qa", "test_review") and sub not in ("view", "diff", "list", "status", "checks"):
            return _deny(f"the {role} agent has no PR to change; orch opens the PR later")
    if args[:1] == ["api"]:
        if any("merge" in a for a in args):
            return _deny("agents may not merge through the GitHub API")
        if role in ("reviewer", "qa", "test_review"):
            method = next((args[i + 1] for i, a in enumerate(args[:-1]) if a in ("-X", "--method")), "GET")
            if method.upper() != "GET" or any(a in GH_API_WRITE_FLAGS for a in args):
                return _deny("the reviewer may only read from the GitHub API")
    return ALLOW


def _check_tokens(role: Role, tokens: list[str]) -> Decision:
    tokens = _strip_prefixes(tokens)
    if not tokens:
        return ALLOW
    head = os.path.basename(tokens[0])
    if head == "eval":
        return _check_bash(role, " ".join(tokens[1:]))
    if head in SHELLS:
        for i, t in enumerate(tokens[1:], start=1):
            if t.startswith("-") and not t.startswith("--") and "c" in t:
                return _check_bash(role, tokens[i + 1]) if i + 1 < len(tokens) else ALLOW
        return ALLOW
    if head == "gh":
        return _check_gh(role, tokens[1:])
    if head == "git":
        sub, rest = _git_subcommand(tokens[1:])
        if sub == "push":
            return _deny("agents may not push; the orchestrator pushes")
        if sub in ("checkout", "switch", "rebase"):
            return _deny(f"agents may not run `git {sub}`")
        if sub == "reset" and "--hard" in rest:
            return _deny("agents may not hard-reset")
        if sub == "commit" and role not in COMMITTERS:
            return _deny(f"the {role} may not commit")
        if sub == "commit" and "--amend" in rest:
            return _deny("amending rewrites pushed history; make a new commit instead")
    return ALLOW


def _check_bash(role: Role, command: str) -> Decision:
    try:
        tokens = _tokens(command)
    except ValueError:
        if UNPARSABLE_DANGER.search(command):
            return _deny("unparsable command mentions a restricted git/gh operation")
        return ALLOW
    for seg in _segments(tokens):
        d = _check_tokens(role, seg)
        if not d.allow:
            return d
    for tok in tokens:
        for inner in _substitutions(tok):
            d = _check_bash(role, inner)
            if not d.allow:
                return d
    return ALLOW


def is_protected(rel: str, protected: list[str]) -> str | None:
    """Return the matching protected entry for a repo-relative posix path, if any."""
    for p in protected:
        base = p.rstrip("/")
        if rel == base or rel.startswith(base + "/"):
            return p
    return None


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
    if role in ("reviewer", "test_review"):
        who = "the reviewer is" if role == "reviewer" else "test review is"
        return _deny(f"{who} read-only; write only your handoff file")
    root = Path(os.environ.get("ORCH_TARGET") or cwd).resolve()
    if not _under(path, root):
        return ALLOW
    rel = path.relative_to(root).as_posix()
    if rel == ".orch" or rel.startswith(".orch/"):
        return _deny("orchestrator state is off limits")
    if role == "qa":
        if is_protected(rel, protected):
            return ALLOW
        return _deny(f"the QA agent writes only tests, under {', '.join(protected) or 'the protected paths'}; "
                     "the implementer writes the code")
    if p := is_protected(rel, protected):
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


def turn_decision(tool: str, turn_file: str | None, turn_id: str | None) -> Decision:
    """The turn lock. Agent panes stay open for the human, but once orch has moved on, that agent
    can only read and talk: Bash and file writes are refused, so nothing it does can race a step.
    Fails closed when the lock file can't be read."""
    if not turn_file or (tool != "Bash" and tool not in WRITE_TOOLS):
        return ALLOW
    try:
        cur = json.loads(Path(turn_file).read_text())
    except (OSError, ValueError):
        return _deny("cannot read orch's turn lock")
    if cur.get("turn") == turn_id:
        return ALLOW
    try:  # the run's live state, for a precise message
        state = json.loads((Path(turn_file).parent / "state.json").read_text()).get("state")
    except (OSError, ValueError):
        state = None
    where = f" (orch is now in {state})" if state else ""
    return Decision(False, f"Blocked by orch: your turn is over{where}. You can still read files and "
                           "answer the human's questions, but you cannot run commands or edit files. "
                           "Ask the human to type `replan` in the orch pane if the plan should change.")


def main() -> int:
    role = sys.argv[1] if len(sys.argv) > 1 else ""
    if role not in ROLES:
        print(f"orch.guard: unknown role {role!r}", file=sys.stderr)
        return 2
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError:
        print("orch.guard: could not parse hook input", file=sys.stderr)
        return 2
    handoff_dir = Path(os.environ.get("ORCH_HANDOFF_DIR", ".orch/none"))
    protected = [p for p in os.environ.get("ORCH_PROTECTED", "").split(":") if p]
    d = turn_decision(payload.get("tool_name", ""), os.environ.get("ORCH_TURN_FILE"), os.environ.get("ORCH_TURN_ID"))
    if d.allow:
        d = decide(role, payload, handoff_dir, protected)
    if not d.allow:
        print(d.reason, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
