"""`orch doctor`: check everything a run depends on, before you hit record."""

import json
import shutil
import subprocess
from pathlib import Path
from typing import NamedTuple

from orch.config import load_config


class Check(NamedTuple):
    ok: bool | None  # None = a warning: works, but worth knowing
    name: str
    detail: str
    fix: str = ""


def _run(argv: list[str], cwd: Path, timeout: int = 20) -> tuple[int, str]:
    try:
        r = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).strip()
    except FileNotFoundError:
        return 127, f"{argv[0]} not found"
    except subprocess.TimeoutExpired:
        return 124, f"{' '.join(argv)} timed out after {timeout}s"


def run_checks(target: Path, in_tmux: bool, claude_config: Path = Path.home() / ".claude.json") -> list[Check]:
    out: list[Check] = []
    for tool, fix in (("git", "install git"), ("gh", "brew install gh"), ("claude", "npm i -g @anthropic-ai/claude-code"),
                      ("tmux", "brew install tmux")):
        found = shutil.which(tool)
        out.append(Check(bool(found), f"{tool} installed", found or "not on PATH", fix))

    try:
        cfg = load_config(target)
        out.append(Check(True, "orch.toml", "found and valid" if (target / "orch.toml").exists() else "none (defaults)"))
    except Exception as e:  # tomllib / pydantic errors
        out.append(Check(False, "orch.toml", str(e).splitlines()[0], "fix the file or delete it to use defaults"))
        return out

    code, msg = _run(["git", "rev-parse", "--show-toplevel"], target)
    if code != 0:
        out.append(Check(False, "git repo", msg, "cd into your project, or pass --target"))
        return out
    code, msg = _run(["git", "status", "--porcelain"], target)
    out.append(Check(None if msg else True, "working tree", "uncommitted changes" if msg else "clean",
                     "commit or stash before `orch run`" if msg else ""))
    code, _ = _run(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{cfg.base_branch}"], target)
    out.append(Check(code == 0, f"base branch {cfg.base_branch}", "exists" if code == 0 else "missing",
                     "set base_branch in orch.toml"))
    code, msg = _run(["git", "ls-remote", "--exit-code", "--heads", "origin", cfg.base_branch], target)
    out.append(Check(code == 0, "remote origin", f"reachable, has {cfg.base_branch}" if code == 0 else msg[:120],
                     "git remote add origin <url> && git push -u origin " + cfg.base_branch))

    code, msg = _run(["gh", "auth", "status"], target)
    out.append(Check(code == 0, "gh signed in", "yes" if code == 0 else msg.splitlines()[0][:120] if msg else "no",
                     "gh auth login"))
    if code == 0:
        code, msg = _run(["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"], target)
        out.append(Check(code == 0, "GitHub repo", msg if code == 0 else msg[:120], "push the repo to GitHub first"))

    code, msg = _run(["claude", "auth", "status"], target)
    try:
        logged_in = code == 0 and json.loads(msg).get("loggedIn") is True
    except ValueError:
        logged_in = code == 0
    out.append(Check(logged_in, "claude signed in", "yes" if logged_in else (msg.splitlines()[0][:120] if msg else "no"),
                     "run `claude`, then /login"))
    trusted = False
    try:
        projects = json.loads(claude_config.read_text()).get("projects", {})
        trusted = bool(projects.get(str(target), {}).get("hasTrustDialogAccepted"))
    except (OSError, ValueError):
        pass
    out.append(Check(True if trusted else None, "folder trusted by Claude Code", "yes" if trusted else "not yet",
                     "" if trusted else "run `claude` here once and pick \"Yes, I trust this folder\""))

    exe = cfg.test_command[0] if cfg.test_command else ""
    out.append(Check(bool(shutil.which(exe)), "test command", " ".join(cfg.test_command),
                     f"`{exe}` isn't on PATH; fix test_command in orch.toml"))
    missing = [p for p in cfg.protected_paths if not (target / p).exists()]
    out.append(Check(None if missing else True, "protected paths",
                     ("missing: " + ", ".join(missing)) if missing else ", ".join(cfg.protected_paths) or "none",
                     "check protected_paths in orch.toml" if missing else ""))
    out.append(Check(True if in_tmux else None, "inside tmux", "yes" if in_tmux else "no",
                     "" if in_tmux else "start with `tmux new -s orch` to get a live pane per agent"))
    return out
