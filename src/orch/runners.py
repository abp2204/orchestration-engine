"""Launch Claude Code agents: in tmux panes (live view) or as plain subprocesses."""

import json
import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import NamedTuple, Protocol

from orch.guard import Role
from orch.roles import settings_for


class AgentResult(NamedTuple):
    exit_code: int | None
    timed_out: bool
    log_path: Path


class AgentRunner(Protocol):
    def run(self, role: Role, prompt: str, cwd: Path, env: dict[str, str], timeout_s: int | None,
            log_path: Path, interactive: bool = False) -> AgentResult: ...


KICKOFF = "Start now: read the task file if it exists, then ask me your first question."


def build_claude_cmd(role: Role, prompt_file: Path, settings_file: Path, interactive: bool) -> list[str]:
    """Headless runs read the prompt on stdin; interactive runs get it as an appended system prompt
    plus a first user message, so the agent starts talking instead of waiting at an empty prompt."""
    if interactive:
        return ["claude", "--settings", str(settings_file),
                "--append-system-prompt", Path(prompt_file).read_text(), KICKOFF]
    return ["claude", "-p", "--settings", str(settings_file), "--permission-mode", "bypassPermissions",
            "--output-format", "stream-json", "--verbose"]


def _prepare(role: Role, prompt: str, log_path: Path) -> tuple[Path, Path]:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    prompt_file = log_path.with_suffix(".prompt.md")
    settings_file = log_path.with_suffix(".settings.json")
    prompt_file.write_text(prompt)
    settings_file.write_text(json.dumps(settings_for(role), indent=2))
    return prompt_file, settings_file


def _shell_line(role: Role, prompt_file: Path, settings_file: Path, cwd: Path, env: dict[str, str],
                log_path: Path, interactive: bool) -> str:
    exports = "".join(f"export {k}={shlex.quote(v)}; " for k, v in env.items())
    exit_file = shlex.quote(str(log_path) + ".exit")
    if interactive:
        cmd = shlex.join(build_claude_cmd(role, prompt_file, settings_file, True))
        return f"cd {shlex.quote(str(cwd))}; {exports}{cmd}; echo $? > {exit_file}"
    cmd = shlex.join(build_claude_cmd(role, prompt_file, settings_file, False))
    pretty = shlex.join([sys.executable, "-m", "orch.pretty", "--log", str(log_path)])
    return (f"cd {shlex.quote(str(cwd))}; {exports}{cmd} < {shlex.quote(str(prompt_file))} | {pretty}; "
            f"echo ${{PIPESTATUS[0]}} > {exit_file}")


def _read_exit(log_path: Path) -> int | None:
    p = Path(str(log_path) + ".exit")
    try:
        return int(p.read_text().strip())
    except (FileNotFoundError, ValueError):
        return None


class SubprocessRunner:
    """No tmux: runs the same shell line in the foreground."""

    def run(self, role, prompt, cwd, env, timeout_s, log_path, interactive=False) -> AgentResult:
        log_path = Path(log_path)
        prompt_file, settings_file = _prepare(role, prompt, log_path)
        line = _shell_line(role, prompt_file, settings_file, Path(cwd), env, log_path, interactive)
        proc = subprocess.Popen(["bash", "-c", line], start_new_session=True)
        try:
            proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            return AgentResult(None, True, log_path)
        except KeyboardInterrupt:  # never leave an agent running behind a stopped orchestrator
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            raise
        return AgentResult(_read_exit(log_path), False, log_path)


class TmuxRunner:
    """Each agent step gets its own tmux pane so the run is watchable live."""

    def __init__(self, session: str | None = None, poll_s: float = 1.0):
        self.target = session or os.environ.get("TMUX_PANE") or "orch"
        self.poll_s = poll_s

    def _tmux(self, *args: str) -> str:
        return subprocess.run(["tmux", *args], capture_output=True, text=True, check=True).stdout.strip()

    def run(self, role, prompt, cwd, env, timeout_s, log_path, interactive=False) -> AgentResult:
        log_path = Path(log_path)
        prompt_file, settings_file = _prepare(role, prompt, log_path)
        Path(str(log_path) + ".exit").unlink(missing_ok=True)
        line = _shell_line(role, prompt_file, settings_file, Path(cwd), env, log_path, interactive)
        flags = ["-P", "-F", "#{pane_id}"] + ([] if interactive else ["-d"])
        pane = self._tmux("split-window", *flags, "-t", self.target, "-c", str(cwd), "bash", "-c", line)
        try:
            self._tmux("select-pane", "-t", pane, "-T", role)
            self._tmux("select-layout", "-t", self.target, "main-vertical")
        except subprocess.CalledProcessError:
            pass
        deadline = None if timeout_s is None else time.monotonic() + timeout_s
        try:
            while (code := _read_exit(log_path)) is None:
                if deadline is not None and time.monotonic() > deadline:
                    self._kill(pane)
                    return AgentResult(None, True, log_path)
                if not self._alive(pane):
                    return AgentResult(_read_exit(log_path), False, log_path)
                time.sleep(self.poll_s)
        except KeyboardInterrupt:  # never leave an agent running behind a stopped orchestrator
            self._kill(pane)
            raise
        return AgentResult(code, False, log_path)

    def _kill(self, pane: str) -> None:
        subprocess.run(["tmux", "kill-pane", "-t", pane], capture_output=True)

    def _alive(self, pane: str) -> bool:
        r = subprocess.run(["tmux", "list-panes", "-a", "-F", "#{pane_id}"], capture_output=True, text=True)
        return r.returncode == 0 and pane in r.stdout.split()
