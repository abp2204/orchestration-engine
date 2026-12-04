"""Launch Claude Code agents: in tmux panes (live view) or as plain subprocesses."""

import json
import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, NamedTuple, Protocol

from orch import agentview
from orch import settings as user_settings
from orch.guard import Role
from orch.roles import settings_for
from orch.signals import KICKOFF_PREFIX


class AgentResult(NamedTuple):
    exit_code: int | None
    timed_out: bool
    log_path: Path
    stopped: bool = False  # orch stopped waiting because the human asked (replan/approve)


StopWhen = Callable[[], bool] | None


class Session(NamedTuple):
    """Which Claude Code conversation an agent turn runs in. resume=False starts it under this id;
    resume=True continues it, so the agent keeps everything from its earlier rounds."""
    id: str
    resume: bool = False


def session_exists(session_id: str) -> bool:
    """True if Claude Code has this conversation on disk (~/.claude/projects/<folder>/<id>.jsonl),
    so `claude --resume` can open it."""
    base = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
    try:
        return any(base.glob(f"*/{session_id}.jsonl"))
    except OSError:
        return False


class AgentRunner(Protocol):
    def run(self, role: Role, prompt: str, cwd: Path, env: dict[str, str], timeout_s: int | None,
            log_path: Path, interactive: bool = False, stop_when: StopWhen = None,
            session: Session | None = None) -> AgentResult: ...

    def interrupt(self, key: str) -> None: ...


def kickoff_for(role: Role, prompt_file: Path) -> str:
    """The first user message of an interactive session, so the agent starts at once. It starts
    with [orch] so the steering log can tell it apart from what the human types."""
    if role == "brainstorm":
        return f"{KICKOFF_PREFIX} Start now: read the task file if it exists, then ask me your first question."
    what = {"test_review": "test review", "qa": "QA (test-writing)"}.get(role, role)
    return (f"{KICKOFF_PREFIX} Start your {what} task now. Your instructions are in your system prompt "
            f"(the same text is in {prompt_file}).")


def resume_message(prompt: str) -> str:
    """A resumed conversation keeps the system prompt it started with (Claude Code records it once),
    so a new round's instructions arrive as the next user message instead."""
    return (f"{KICKOFF_PREFIX} New round from orch. Everything you did and learned earlier in this "
            f"conversation still applies; these are your instructions for this round:\n\n{prompt}")


def build_claude_cmd(role: Role, prompt_file: Path, settings_file: Path, interactive: bool,
                     session: Session | None = None) -> list[str]:
    """Headless runs read the prompt on stdin. Interactive runs get it as an appended system prompt
    plus a first user message; the prompt text is read from its file by the shell (see _shell_line),
    which keeps the tmux command short. A resumed session gets the prompt (wrapped by
    resume_message when it is written to the file) as its next user message."""
    sess = [] if session is None else ["--resume" if session.resume else "--session-id", session.id]
    if interactive:
        base = ["claude", "--settings", str(settings_file), "--permission-mode", "acceptEdits", *sess]
        if session is not None and session.resume:
            return [*base, PROMPT_PLACEHOLDER]
        return [*base, "--append-system-prompt", PROMPT_PLACEHOLDER, kickoff_for(role, prompt_file)]
    return ["claude", "-p", "--settings", str(settings_file), "--permission-mode", "bypassPermissions",
            *sess, "--output-format", "stream-json", "--verbose"]


PROMPT_PLACEHOLDER = "@@ORCH_PROMPT@@"


def _prepare(role: Role, prompt: str, log_path: Path, interactive: bool,
             session: Session | None = None) -> tuple[Path, Path]:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    prompt_file = log_path.with_suffix(".prompt.md")
    settings_file = log_path.with_suffix(".settings.json")
    prompt_file.write_text(resume_message(prompt) if session is not None and session.resume else prompt)
    settings_file.write_text(json.dumps(settings_for(role, interactive), indent=2))
    for suffix in (".exit", ".done", ".steer"):
        Path(str(log_path) + suffix).unlink(missing_ok=True)
    return prompt_file, settings_file


def signal_env(log_path: Path) -> dict[str, str]:
    return {"ORCH_DONE_FILE": str(log_path) + ".done", "ORCH_STEER_FILE": str(log_path) + ".steer"}


def _shell_line(role: Role, prompt_file: Path, settings_file: Path, cwd: Path, env: dict[str, str],
                log_path: Path, interactive: bool, session: Session | None = None) -> str:
    env = {**env, **signal_env(log_path), "ORCH_ROLE": role}
    exports = "".join(f"export {k}={shlex.quote(v)}; " for k, v in env.items())
    exit_file = shlex.quote(str(log_path) + ".exit")
    if interactive:
        cmd = shlex.join(build_claude_cmd(role, prompt_file, settings_file, True, session))
        cmd = cmd.replace(PROMPT_PLACEHOLDER, f'"$(cat {shlex.quote(str(prompt_file))})"')
        return f"cd {shlex.quote(str(cwd))}; {exports}{cmd}; echo $? > {exit_file}"
    cmd = shlex.join(build_claude_cmd(role, prompt_file, settings_file, False, session))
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
    """No tmux: runs the same shell line in the foreground. Only brainstorm is interactive here
    (it takes over this terminal until you /exit); implementer and reviewer run headless."""

    def interrupt(self, key: str) -> None:
        pass

    def run(self, role, prompt, cwd, env, timeout_s, log_path, interactive=False, stop_when=None,
            session=None) -> AgentResult:
        log_path = Path(log_path)
        prompt_file, settings_file = _prepare(role, prompt, log_path, interactive, session)
        line = _shell_line(role, prompt_file, settings_file, Path(cwd), env, log_path, interactive, session)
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
    """Agents run in tmux panes next to the orch pane: one pane per role, kept open after the agent
    finishes so you can scroll back and keep talking to it. A new round of the same role restarts
    that role's pane. Interactive agents are done when their Stop hook reports a fresh handoff
    (see orch.signals); headless ones when the process exits."""

    steerable = True

    def __init__(self, session: str | None = None, poll_s: float = 1.0):
        self.target = session or os.environ.get("TMUX_PANE") or "orch"
        self.poll_s = poll_s
        self._styled = False
        self.main = self.target  # the orch pane's id, once known (see _style)

    def _tmux(self, *args: str) -> str:
        return subprocess.run(["tmux", *args], capture_output=True, text=True, check=True).stdout.strip()

    def _try(self, *args: str) -> None:
        subprocess.run(["tmux", *args], capture_output=True, text=True)

    def _find(self, key: str) -> str | None:
        r = subprocess.run(["tmux", "list-panes", "-s", "-t", self.target, "-F", "#{pane_id} #{@orch_pane}"],
                           capture_output=True, text=True)
        for row in r.stdout.splitlines() if r.returncode == 0 else []:
            pane, _, k = row.partition(" ")
            if k == key:
                return pane
        return None

    def label(self, key: str, text: str) -> None:
        if pane := self._find(key):
            self._try("set-option", "-p", "-t", pane, "@orch_label", text)

    def interrupt(self, key: str) -> None:
        """Stop the agent's current turn (like pressing Esc in its pane); the pane stays open."""
        if pane := self._find(key):
            self._try("send-keys", "-t", pane, "Escape")

    def _style(self) -> None:
        """Label every pane on its border so it's always clear which agent is which."""
        if self._styled:
            return
        self._styled = True
        self._try("set-option", "-p", "-t", self.target, "@orch_label", "orch")
        self.main = agentview.register_main(self.target) or self.target
        agentview.bind_keys()
        self._try("set-option", "-w", "-t", self.target, "pane-border-status", "top")
        self._try("set-option", "-w", "-t", self.target, "pane-border-format",
                  " #{?@orch_label,#{@orch_label},#{pane_title}} ")

    def _open(self, key: str, cwd: Path, line: str) -> str:
        """Start (or restart) the role's pane. With one agent at a time (the default), the agent
        that starts working is the one shown on the right; the others keep running off screen."""
        one = user_settings.load()["agent_view"] != "all"
        if pane := self._find(key):
            self._tmux("respawn-pane", "-k", "-t", pane, "-c", str(cwd), "bash", "-c", line)
            self._arrange(pane, one)
            return pane
        pane = self._tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", self.main, "-c", str(cwd),
                          "bash", "-c", line)
        self._try("set-option", "-p", "-t", pane, "@orch_pane", key)
        self._arrange(pane, one)
        return pane

    def _arrange(self, pane: str, one: bool) -> None:
        if one:
            agentview.show(pane, self.main)
        else:
            agentview.show_all(self.main)

    def agents(self) -> list[agentview.Agent]:
        """The agent panes for the orch pane's "Agents open" list."""
        self._style()
        return agentview.agents(self.main)

    def run(self, role, prompt, cwd, env, timeout_s, log_path, interactive=False, stop_when=None,
            session=None) -> AgentResult:
        log_path = Path(log_path)
        prompt_file, settings_file = _prepare(role, prompt, log_path, interactive, session)
        line = _shell_line(role, prompt_file, settings_file, Path(cwd), env, log_path, interactive, session)
        key = f"{env.get('ORCH_RUN', '')}:{env.get('ORCH_PANE') or role}"
        name = env.get("ORCH_LABEL", role)
        self._style()
        pane = self._open(key, Path(cwd), line)
        self._try("set-option", "-p", "-t", pane, "@orch_label", f"{name} - working")
        if role == "brainstorm":
            self._try("select-pane", "-t", pane)  # brainstorming is a conversation: put the cursor there
        done = Path(str(log_path) + ".done")
        steer = Path(str(log_path) + ".steer")
        steer_seen = 0
        deadline = None if timeout_s is None else time.monotonic() + timeout_s

        def finish(result: AgentResult, status: str) -> AgentResult:
            self._try("set-option", "-p", "-t", pane, "@orch_label", f"{name} - {status}")
            return result

        try:
            while True:
                if interactive and done.exists():
                    status = "plan written, editable until you approve" if role == "brainstorm" else \
                        "done (pane stays open)"
                    return finish(AgentResult(0, False, log_path), status)
                if (code := _read_exit(log_path)) is not None:
                    return finish(AgentResult(code, False, log_path), f"exited {code}")
                if stop_when is not None and stop_when():
                    return finish(AgentResult(None, False, log_path, stopped=True), "stopped by you")
                if steer.exists() and steer.stat().st_size != steer_seen:
                    steer_seen = steer.stat().st_size  # the human is steering: give the step more time
                    if timeout_s is not None:
                        deadline = time.monotonic() + timeout_s
                if deadline is not None and time.monotonic() > deadline:
                    if interactive:
                        self._try("send-keys", "-t", pane, "Escape")
                    else:
                        self._kill(pane)
                    return finish(AgentResult(None, True, log_path), "timed out")
                if not self._alive(pane):
                    return AgentResult(_read_exit(log_path), False, log_path)
                time.sleep(self.poll_s)
        except KeyboardInterrupt:  # never leave an agent working behind a stopped orchestrator
            if interactive:
                self._try("send-keys", "-t", pane, "Escape")
            else:
                self._kill(pane)
            raise

    def _kill(self, pane: str) -> None:
        subprocess.run(["tmux", "kill-pane", "-t", pane], capture_output=True)

    def _alive(self, pane: str) -> bool:
        r = subprocess.run(["tmux", "list-panes", "-a", "-F", "#{pane_id}"], capture_output=True, text=True)
        return r.returncode == 0 and pane in r.stdout.split()
