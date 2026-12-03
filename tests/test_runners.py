import os
import stat
import subprocess
import sys

from orch.runners import KICKOFF, SubprocessRunner, build_claude_cmd


def _fake_claude(tmp_path, body):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    exe = bindir / "claude"
    exe.write_text("#!/bin/sh\n" + body + "\n")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    return bindir


def test_build_cmd_headless_flags(tmp_path):
    cmd = build_claude_cmd("implementer", tmp_path / "p.md", tmp_path / "s.json", interactive=False)
    for flag in ("-p", "--settings", "bypassPermissions", "stream-json", "--verbose"):
        assert flag in cmd
    assert cmd[0] == "claude"


def test_build_cmd_interactive_appends_prompt(tmp_path):
    pf = tmp_path / "p.md"
    pf.write_text("ask questions")
    cmd = build_claude_cmd("brainstorm", pf, tmp_path / "s.json", interactive=True)
    assert "-p" not in cmd
    assert cmd[cmd.index("--append-system-prompt") + 1] == "ask questions"
    assert cmd[-1] == KICKOFF  # first user message, so the agent speaks first


def test_subprocess_runner_timeout(tmp_path, monkeypatch):
    bindir = _fake_claude(tmp_path, "sleep 5")
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    r = SubprocessRunner().run("implementer", "hi", tmp_path, {}, 1, tmp_path / "logs" / "a.log")
    assert r.timed_out is True


def test_subprocess_runner_exit_code_and_env(tmp_path, monkeypatch):
    bindir = _fake_claude(tmp_path, 'cat > /dev/null; echo "{\\"role\\": \\"$ORCH_ROLE_SEEN\\"}"; exit 3')
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    log = tmp_path / "logs" / "a.log"
    r = SubprocessRunner().run("implementer", "hi", tmp_path, {"ORCH_ROLE_SEEN": "impl"}, 10, log)
    assert r.exit_code == 3 and not r.timed_out
    assert '"impl"' in log.read_text()


def test_subprocess_runner_feeds_prompt_on_stdin(tmp_path, monkeypatch):
    bindir = _fake_claude(tmp_path, "cat")
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    log = tmp_path / "a.log"
    SubprocessRunner().run("reviewer", "the prompt text", tmp_path, {}, 10, log)
    assert "the prompt text" in log.read_text()


def test_pretty_logs_raw_lines(tmp_path):
    log = tmp_path / "out.log"
    lines = ['{"type":"assistant","message":{"content":[{"type":"text","text":"hello"},'
             '{"type":"tool_use","name":"Bash","input":{"command":"ls"}}]}}',
             '{"type":"result","subtype":"success","result":"done"}',
             "not json at all"]
    r = subprocess.run([sys.executable, "-m", "orch.pretty", "--log", str(log)],
                       input="\n".join(lines) + "\n", capture_output=True, text=True)
    assert r.returncode == 0
    assert len(log.read_text().splitlines()) == 3
    assert "hello" in r.stdout and "Bash" in r.stdout and "not json at all" in r.stdout


def test_subprocess_runner_kills_agent_on_ctrl_c(tmp_path, monkeypatch):
    import pytest
    import orch.runners as runners

    killed = []

    class FakeProc:
        pid = 4242

        def wait(self, timeout=None):
            if not killed:
                raise KeyboardInterrupt
            return 0

    monkeypatch.setattr(runners.subprocess, "Popen", lambda *a, **k: FakeProc())
    monkeypatch.setattr(runners.os, "killpg", lambda pid, sig: killed.append(pid))
    with pytest.raises(KeyboardInterrupt):
        SubprocessRunner().run("implementer", "hi", tmp_path, {}, 10, tmp_path / "a.log")
    assert killed == [4242]


def test_tmux_runner_kills_pane_on_ctrl_c(tmp_path, monkeypatch):
    import pytest
    import orch.runners as runners

    calls = []

    def fake_run(argv, **kw):
        calls.append(argv)
        class R:
            stdout = "%9\n"
            returncode = 0
        return R()

    def interrupt(_):
        raise KeyboardInterrupt

    monkeypatch.setattr(runners.subprocess, "run", fake_run)
    monkeypatch.setattr(runners.time, "sleep", interrupt)
    with pytest.raises(KeyboardInterrupt):
        runners.TmuxRunner("orch", 0.01).run("implementer", "hi", tmp_path, {}, 10, tmp_path / "a.log")
    assert ["tmux", "kill-pane", "-t", "%9"] in calls


def test_tmux_runner_notices_dead_pane(tmp_path, monkeypatch):
    import orch.runners as runners

    def fake_run(argv, **kw):
        class R:
            stdout = "%9\n" if argv[1] == "split-window" else "%1\n"  # list-panes no longer shows %9
            returncode = 0
        return R()

    monkeypatch.setattr(runners.subprocess, "run", fake_run)
    monkeypatch.setattr(runners.time, "sleep", lambda s: None)
    r = runners.TmuxRunner("orch", 0.01).run("brainstorm", "hi", tmp_path, {}, None, tmp_path / "a.log")
    assert r.exit_code is None and r.timed_out is False
