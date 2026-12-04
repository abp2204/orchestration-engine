"""Claude Code hooks that tell orch what an interactive agent is doing.

  stop    (Stop hook): the agent finished a turn. If it is still this agent's turn and it wrote
          its handoff file during this turn's session, orch is told the step is done. An
          implementer or reviewer that stops without a handoff is asked once to either finish
          or ask its question plainly, so a step never silently stalls.
  prompt  (UserPromptSubmit hook): the human typed into the pane. Logged as steering (it shows
          in the PR's activity) and it resets the step's timeout.

Env (set by orch per launch): ORCH_TURN_FILE, ORCH_TURN_ID, ORCH_EXPECT, ORCH_STARTED,
ORCH_DONE_FILE, ORCH_STEER_FILE, ORCH_ROLE.
Never exits non-zero: a broken signal must not wedge the agent; orch's timeout still applies.
"""

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

KICKOFF_PREFIX = "[orch]"


def my_turn(env: dict[str, str]) -> bool:
    try:
        return json.loads(Path(env["ORCH_TURN_FILE"]).read_text()).get("turn") == env.get("ORCH_TURN_ID")
    except (KeyError, OSError, ValueError):
        return False


def handoff_fresh(env: dict[str, str]) -> bool:
    try:
        return Path(env["ORCH_EXPECT"]).stat().st_mtime >= float(env.get("ORCH_STARTED", "0"))
    except (KeyError, OSError, ValueError):
        return False


def on_stop(payload: dict, env: dict[str, str]) -> dict | None:
    """Returns hook JSON output (a block decision), or None to let the agent stop."""
    if not my_turn(env):
        return None
    if handoff_fresh(env):
        Path(env["ORCH_DONE_FILE"]).write_text(json.dumps({"transcript": payload.get("transcript_path")}))
        return None
    if env.get("ORCH_ROLE") in ("implementer", "reviewer", "qa", "test_review") and not payload.get("stop_hook_active"):
        return {"decision": "block", "reason": (
            f"orch: you have not written {env.get('ORCH_EXPECT')}, so orch is still waiting on you. "
            "If you are finished, write it now (as your last action). If you need the human, "
            "ask your question in one short paragraph and stop.")}
    return None


def on_prompt(payload: dict, env: dict[str, str]) -> None:
    prompt = str(payload.get("prompt", ""))
    if not my_turn(env) or prompt.startswith(KICKOFF_PREFIX) or "ORCH_STEER_FILE" not in env:
        return
    line = json.dumps({"at": datetime.now(timezone.utc).isoformat(), "prompt": prompt})
    with open(env["ORCH_STEER_FILE"], "a") as f:
        f.write(line + "\n")


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except (OSError, ValueError):
        payload = {}
    env = dict(os.environ)
    try:
        if argv[:1] == ["stop"]:
            out = on_stop(payload, env)
            if out:
                print(json.dumps(out))
        elif argv[:1] == ["prompt"]:
            on_prompt(payload, env)
    except Exception as e:  # never wedge the agent
        print(f"orch.signals: {e}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
