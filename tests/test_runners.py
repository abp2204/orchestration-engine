import os
import stat
import subprocess
import sys

import json
import time
from pathlib import Path

import pytest

from orch.runners import PROMPT_PLACEHOLDER, SubprocessRunner, TmuxRunner, _shell_line, build_claude_cmd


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
    cmd = build_claude_cmd("implementer", pf, tmp_path / "s.json", interactive=True)
    assert "-p" not in cmd and "bypassPermissions" not in cmd  # no first-run bypass dialog
    assert cmd[cmd.index("--append-system-prompt") + 1] == PROMPT_PLACEHOLDER
    assert cmd[-1].startswith("[orch]")  # first user message, so the agent starts at once


def test_interactive_shell_line_reads_prompt_from_file(tmp_path):
    """The prompt is read by the shell, so the tmux command stays short however long the PRD is."""
    pf = tmp_path / "p.md"
    pf.write_text("x" * 50_000)
    line = _shell_line("implementer", pf, tmp_path / "s.json", tmp_path, {"A": "1"}, tmp_path / "a.log", True)
    assert len(line) < 2000 and f'"$(cat {pf})"' in line and "ORCH_DONE_FILE" in line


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
    assert ["tmux", "kill-pane", "-t", "%9"] in calls  # headless: the agent dies with orch
    calls.clear()
    with pytest.raises(KeyboardInterrupt):
        runners.TmuxRunner("orch", 0.01).run("implementer", "hi", tmp_path, {}, 10, tmp_path / "b.log",
                                             interactive=True)
    assert ["tmux", "send-keys", "-t", "%9", "Escape"] in calls  # interactive: stopped, pane kept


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


# ---- real tmux: interactive panes ------------------------------------------------------------

SIM = """#!/bin/bash
# Simulates an interactive Claude Code session: does its work, fires the Stop hook the way
# Claude Code would (via orch.signals), then sits idle at its prompt like an open session.
{body}
echo '{{"transcript_path": "/tmp/t.jsonl"}}' | {py} -I -m orch.signals stop
sleep 600
"""


@pytest.fixture
def tmux(tmp_path, monkeypatch):
    if not shutil_which("tmux"):
        pytest.skip("tmux not installed")
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path))  # private tmux server for the test
    monkeypatch.delenv("TMUX", raising=False)
    subprocess.run(["tmux", "new-session", "-d", "-s", "t", "-x", "200", "-y", "50"], check=True)
    yield tmp_path
    subprocess.run(["tmux", "kill-server"], capture_output=True)


def shutil_which(x):
    import shutil
    return shutil.which(x)


def _sim(tmp_path, monkeypatch, body):
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    exe = bindir / "claude"
    exe.write_text(SIM.format(body=body, py=sys.executable))
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")


def _env(tmp_path, turn="T1", expect=None):
    turn_file = tmp_path / "turn.json"
    turn_file.write_text(json.dumps({"turn": "T1", "role": "implementer", "state": "IMPLEMENTING"}))
    return {"ORCH_TURN_FILE": str(turn_file), "ORCH_TURN_ID": turn, "ORCH_EXPECT": str(expect or tmp_path / "impl.md"),
            "ORCH_STARTED": f"{time.time():.3f}", "ORCH_RUN": "demo", "ORCH_LABEL": "implementer r0"}


def _panes():
    out = subprocess.run(["tmux", "list-panes", "-s", "-t", "t", "-F", "#{pane_id} #{@orch_pane} #{@orch_label}"],
                         capture_output=True, text=True).stdout
    return [l.split(" ", 2) for l in out.splitlines()]


def test_tmux_done_when_handoff_written_and_pane_stays_open(tmux, monkeypatch):
    _sim(tmux, monkeypatch, 'echo "## Summary" > "$ORCH_EXPECT"')
    r = TmuxRunner("t", 0.05).run("implementer", "do it", tmux, _env(tmux), 30, tmux / "logs" / "a.log",
                                  interactive=True)
    assert (r.exit_code, r.timed_out, r.stopped) == (0, False, False)
    agent = [p for p in _panes() if p[1] == "demo:implementer"]
    assert len(agent) == 1 and agent[0][2] == "implementer r0 - done (pane stays open)"


def test_tmux_no_done_without_handoff_until_stopped(tmux, monkeypatch):
    """An agent that stops to ask the human a question is not done; orch keeps waiting."""
    _sim(tmux, monkeypatch, "true")
    stop_at = time.monotonic() + 1.5
    r = TmuxRunner("t", 0.05).run("implementer", "do it", tmux, _env(tmux), 30, tmux / "logs" / "a.log",
                                  interactive=True, stop_when=lambda: time.monotonic() > stop_at)
    assert r.stopped and r.exit_code is None
    assert not Path(str(tmux / "logs" / "a.log") + ".done").exists()


def test_tmux_stale_turn_never_signals_done(tmux, monkeypatch):
    """An old pane whose turn is over can't mark the current step done."""
    _sim(tmux, monkeypatch, 'echo "## Summary" > "$ORCH_EXPECT"')
    stop_at = time.monotonic() + 1.5
    r = TmuxRunner("t", 0.05).run("implementer", "do it", tmux, _env(tmux, turn="OLD"), 30,
                                  tmux / "logs" / "a.log", interactive=True,
                                  stop_when=lambda: time.monotonic() > stop_at)
    assert r.stopped


def test_tmux_same_role_reuses_its_pane(tmux, monkeypatch):
    _sim(tmux, monkeypatch, 'echo "## Summary" > "$ORCH_EXPECT"')
    runner = TmuxRunner("t", 0.05)
    for name in ("a", "b"):
        runner.run("implementer", "do it", tmux, _env(tmux), 30, tmux / "logs" / f"{name}.log", interactive=True)
    runner.run("reviewer", "review", tmux, _env(tmux, expect=tmux / "review.json"), 30,
               tmux / "logs" / "c.log", interactive=True)
    keys = sorted(p[1] for p in _panes())
    assert keys == ["", "demo:implementer", "demo:reviewer"]  # orch pane + one pane per role


def test_tmux_steering_extends_timeout(tmux, monkeypatch):
    _sim(tmux, monkeypatch, 'for i in 1 2 3 4; do sleep 0.5; echo x >> "$ORCH_STEER_FILE"; done; '
                            'echo "## Summary" > "$ORCH_EXPECT"')
    r = TmuxRunner("t", 0.05).run("implementer", "do it", tmux, _env(tmux), 1, tmux / "logs" / "a.log",
                                  interactive=True)
    assert not r.timed_out and r.exit_code == 0  # 2s of work, 1s timeout, kept alive by steering


def test_tmux_interactive_timeout_keeps_pane(tmux, monkeypatch):
    _sim(tmux, monkeypatch, "true")
    r = TmuxRunner("t", 0.05).run("implementer", "do it", tmux, _env(tmux), 1, tmux / "logs" / "a.log",
                                  interactive=True)
    assert r.timed_out
    assert [p for p in _panes() if p[1] == "demo:implementer"][0][2] == "implementer r0 - timed out"


# ---- one agent at a time on the right ---------------------------------------------------------

def _where():
    """{key: window name} for agent panes, plus the orch window's name."""
    out = subprocess.run(["tmux", "list-panes", "-s", "-t", "t", "-F", "#{@orch_pane}\t#{window_name}\t#{pane_dead}"],
                         capture_output=True, text=True).stdout
    return {k: (w, d) for k, w, d in (l.split("\t") for l in out.splitlines()) if k}


def _three_agents(tmux, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmux / "cfg"))
    _sim(tmux, monkeypatch, 'echo "## Summary" > "$ORCH_EXPECT"')
    runner = TmuxRunner("t", 0.05)
    for role in ("qa", "implementer", "reviewer"):
        runner.run(role, "go", tmux, _env(tmux), 30, tmux / "logs" / f"{role}.log", interactive=True)
    return runner


def test_one_agent_shown_others_parked_and_running(tmux, monkeypatch):
    from orch import agentview
    runner = _three_agents(tmux, monkeypatch)
    ags = runner.agents()
    assert [a.key for a in ags] == ["demo:qa", "demo:implementer", "demo:reviewer"]
    assert [a.shown for a in ags] == [False, False, True]  # the newest working agent is on the right
    where = _where()
    assert where["demo:reviewer"][0] != where["demo:qa"][0] == where["demo:implementer"][0] == "agents"
    assert all(d == "0" for _, d in where.values())  # parked agents keep running
    agentview.cycle(runner.main, 1)
    assert [a.shown for a in runner.agents()] == [True, False, False]  # wraps around
    agentview.cycle(runner.main, -1)
    assert [a.shown for a in runner.agents()] == [False, False, True]
    agentview.pick(runner.main, 1)
    assert [a.shown for a in runner.agents()] == [False, True, False]
    panes = subprocess.run(["tmux", "list-panes", "-t", runner.main], capture_output=True, text=True).stdout
    assert len(panes.splitlines()) == 2  # orch + one agent, never more


def test_restarted_agent_comes_to_the_front(tmux, monkeypatch):
    runner = _three_agents(tmux, monkeypatch)
    runner.run("qa", "again", tmux, _env(tmux), 30, tmux / "logs" / "qa2.log", interactive=True)
    assert [a.key for a in runner.agents() if a.shown] == ["demo:qa"]


def test_view_all_and_back_to_one(tmux, monkeypatch):
    from orch import agentview
    runner = _three_agents(tmux, monkeypatch)
    agentview.show_all(runner.main)
    assert all(a.shown for a in runner.agents())
    agentview.one(runner.main)
    assert sum(a.shown for a in runner.agents()) == 1


def test_ctrl_b_tab_binding_cycles(tmux, monkeypatch):
    runner = _three_agents(tmux, monkeypatch)
    keys = subprocess.run(["tmux", "list-keys", "-T", "prefix", "Tab"], capture_output=True, text=True).stdout
    assert "orch.cli agents next" in keys
    cmd = keys.split("run-shell -b ", 1)[1].strip()
    cmd = cmd[1:-1].replace('\\"', '"') if cmd.startswith('"') else cmd
    subprocess.run(["tmux", "run-shell", "-t", runner.main, cmd], check=True)
    assert [a.key for a in runner.agents() if a.shown] == ["demo:qa"]


def test_orch_agents_command(tmux, monkeypatch, capsys):
    from orch.cli import main
    runner = _three_agents(tmux, monkeypatch)
    session = subprocess.run(["tmux", "display-message", "-p", "-t", runner.main, "#{session_id}"],
                             capture_output=True, text=True).stdout.strip()
    assert main(["agents", "2", "--session", session]) == 0
    out = capsys.readouterr().out
    assert "Agents open" in out and "showing" in out
    assert [a.key for a in runner.agents() if a.shown] == ["demo:implementer"]
