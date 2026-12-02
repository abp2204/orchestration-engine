import os
import stat
import subprocess
import sys

from orch.runners import SubprocessRunner, build_claude_cmd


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
