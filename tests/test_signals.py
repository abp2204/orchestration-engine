import json
import os
import subprocess
import sys
import time

import pytest

from orch.signals import on_prompt, on_stop


@pytest.fixture
def env(tmp_path):
    turn = tmp_path / "turn.json"
    turn.write_text(json.dumps({"turn": "T", "role": "implementer", "state": "IMPLEMENTING"}))
    return {"ORCH_TURN_FILE": str(turn), "ORCH_TURN_ID": "T", "ORCH_EXPECT": str(tmp_path / "impl.md"),
            "ORCH_STARTED": f"{time.time() - 1:.3f}", "ORCH_DONE_FILE": str(tmp_path / "a.log.done"),
            "ORCH_STEER_FILE": str(tmp_path / "a.log.steer"), "ORCH_ROLE": "implementer"}


def done(env):
    return os.path.exists(env["ORCH_DONE_FILE"])


def test_stop_with_fresh_handoff_is_done(env):
    open(env["ORCH_EXPECT"], "w").write("x")
    assert on_stop({"transcript_path": "/t.jsonl"}, env) is None
    assert json.load(open(env["ORCH_DONE_FILE"]))["transcript"] == "/t.jsonl"


def test_stop_without_handoff_asks_agent_once(env):
    out = on_stop({}, env)
    assert out["decision"] == "block" and "ask your question" in out["reason"] and not done(env)
    assert on_stop({"stop_hook_active": True}, env) is None and not done(env)  # then it may stop and ask


def test_brainstorm_stop_without_file_never_blocks(env):
    assert on_stop({}, {**env, "ORCH_ROLE": "brainstorm"}) is None


def test_stale_handoff_is_not_done(env):
    open(env["ORCH_EXPECT"], "w").write("x")
    assert on_stop({}, {**env, "ORCH_STARTED": f"{time.time() + 60:.3f}"}) is not None
    assert not done(env)


def test_not_my_turn_is_never_done(env):
    open(env["ORCH_EXPECT"], "w").write("x")
    assert on_stop({}, {**env, "ORCH_TURN_ID": "OLD"}) is None and not done(env)


def test_prompt_logs_human_steering_but_not_kickoff(env):
    on_prompt({"prompt": "[orch] Start your implementer task now."}, env)
    on_prompt({"prompt": "use polars, not pandas"}, env)
    on_prompt({"prompt": "ignored: not my turn"}, {**env, "ORCH_TURN_ID": "OLD"})
    lines = [json.loads(l)["prompt"] for l in open(env["ORCH_STEER_FILE"])]
    assert lines == ["use polars, not pandas"]


def test_signals_main_never_fails(env, tmp_path):
    r = subprocess.run([sys.executable, "-I", "-m", "orch.signals", "stop"], input="not json",
                       env={**os.environ, **env}, capture_output=True, text=True)
    assert r.returncode == 0 and json.loads(r.stdout)["decision"] == "block"
