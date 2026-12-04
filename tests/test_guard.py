import json
import os
import subprocess
import sys

import pytest

from orch.guard import decide, turn_decision

PROTECTED = ["tests/", "testdata/", "source.csv"]


def bash(cmd, cwd):
    return {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(cwd)}


def write(path, cwd, tool="Write"):
    return {"tool_name": tool, "tool_input": {"file_path": str(path)}, "cwd": str(cwd)}


@pytest.fixture
def repo(tmp_path):
    hd = tmp_path / ".orch" / "runs" / "t" / "handoffs"
    hd.mkdir(parents=True)
    return tmp_path, hd


@pytest.mark.parametrize("role,cmd,allowed", [
    ("implementer", "gh pr merge 3 --squash", False),
    ("implementer", "cd src && gh pr merge 3", False),
    ("reviewer", "bash -c 'gh pr ready 3'", False),
    ("implementer", "GH_TOKEN=x gh pr merge 3", False),
    ("reviewer", "gh pr review 3 --approve", False),
    ("implementer", "git push origin HEAD", False),
    ("implementer", "git commit -m fix", True),
    ("reviewer", "git commit -m fix", False),
    ("reviewer", "gh pr diff 3", True),
    ("implementer", "uv run pytest tests/", True),
    ("implementer", "gh pr close 3", False),
    ("implementer", "gh pr create --fill", False),
    ("implementer", "gh pr view 3", True),
    ("implementer", "gh api -X PUT repos/o/r/pulls/3/merge", False),
    ("implementer", "git switch main", False),
    ("implementer", "git checkout -- main.py", False),
    ("implementer", "git reset --hard HEAD~1", False),
    ("implementer", "git rebase main", False),
    ("reviewer", "echo $(gh pr merge 3)", False),
    ("reviewer", "ls | gh pr ready 3", False),
    ("brainstorm", "git commit -m x", False),
    ("reviewer", "gh pr review 3 --comment --body x", False),
    ("implementer", "echo 'unterminated", True),
    ("implementer", "echo 'gh pr merge", False),
])
def test_bash_rules(repo, role, cmd, allowed):
    cwd, hd = repo
    d = decide(role, bash(cmd, cwd), hd, PROTECTED)
    assert d.allow is allowed, d.reason


def test_implementer_cannot_write_tests(repo):
    cwd, hd = repo
    assert not decide("implementer", write(cwd / "tests" / "test_x.py", cwd), hd, PROTECTED).allow


def test_implementer_cannot_write_protected_file_relative(repo):
    cwd, hd = repo
    assert not decide("implementer", write("source.csv", cwd, "Edit"), hd, PROTECTED).allow


def test_implementer_can_write_main(repo):
    cwd, hd = repo
    assert decide("implementer", write(cwd / "main.py", cwd), hd, PROTECTED).allow


def test_implementer_can_write_handoff(repo):
    cwd, hd = repo
    assert decide("implementer", write(hd / "implementation.md", cwd), hd, PROTECTED).allow


def test_implementer_cannot_write_orch_state(repo):
    cwd, hd = repo
    assert not decide("implementer", write(hd.parent / "state.json", cwd), hd, PROTECTED).allow


def test_reviewer_cannot_write_main(repo):
    cwd, hd = repo
    assert not decide("reviewer", write(cwd / "main.py", cwd, "MultiEdit"), hd, PROTECTED).allow


def test_reviewer_can_write_review_json(repo):
    cwd, hd = repo
    assert decide("reviewer", write(hd / "review.json", cwd), hd, PROTECTED).allow


def test_brainstorm_only_task_file(repo, monkeypatch):
    cwd, hd = repo
    task = cwd / "tasks" / "t.md"
    monkeypatch.setenv("ORCH_TASK_PATH", str(task))
    assert decide("brainstorm", write(task, cwd), hd, PROTECTED).allow
    assert not decide("brainstorm", write(cwd / "main.py", cwd), hd, PROTECTED).allow


def test_notebook_edit_uses_notebook_path(repo):
    cwd, hd = repo
    p = {"tool_name": "NotebookEdit", "tool_input": {"notebook_path": str(cwd / "tests" / "n.ipynb")}, "cwd": str(cwd)}
    assert not decide("implementer", p, hd, PROTECTED).allow


def test_other_tools_allowed(repo):
    cwd, hd = repo
    assert decide("reviewer", {"tool_name": "Read", "tool_input": {"file_path": "x"}, "cwd": str(cwd)}, hd, PROTECTED).allow


def test_main_exits_2_with_reason(repo):
    cwd, hd = repo
    env = {"ORCH_HANDOFF_DIR": str(hd), "ORCH_PROTECTED": "tests/:source.csv", "PATH": "/usr/bin:/bin"}
    r = subprocess.run([sys.executable, "-m", "orch.guard", "implementer"],
                       input=json.dumps(bash("gh pr merge 3", cwd)), capture_output=True, text=True, env=env)
    assert r.returncode == 2
    assert "merge" in r.stderr


def test_main_exits_0_when_allowed(repo):
    cwd, hd = repo
    env = {"ORCH_HANDOFF_DIR": str(hd), "ORCH_PROTECTED": "tests/", "PATH": "/usr/bin:/bin"}
    r = subprocess.run([sys.executable, "-m", "orch.guard", "implementer"],
                       input=json.dumps(bash("ls", cwd)), capture_output=True, text=True, env=env)
    assert r.returncode == 0


HEREDOC_COMMIT = """git commit -m "$(cat <<'EOF'
feat: add X (closes #3)

Body line; with | pipes & stuff
EOF
)\""""


@pytest.mark.parametrize("role,cmd,allowed", [
    # Final review, Critical 1: ordinary commit messages must not be blocked
    ("implementer", HEREDOC_COMMIT, True),
    ("implementer", 'git commit -m "feat: add X (closes #3)"', True),
    ("implementer", 'git commit -m "a; b"', True),
    ("implementer", 'git commit -m "a|b"', True),
    ("implementer", 'git commit -m "line one\nline two"', True),
    ("implementer", 'git add -A && git commit -m "fix: thing (x)"', True),
    ("implementer", 'echo "$(gh pr merge 3)"', False),
    ("implementer", "echo `gh pr merge 3`", False),
    ("implementer", "ls\ngh pr merge 1", False),
    # Final review, minors: realistic wrappers
    ("implementer", "timeout 60 git push", False),
    ("implementer", "nice -n 5 git push", False),
    ("implementer", "env -u X gh pr merge 1", False),
    ("reviewer", "bash -lc 'gh pr ready 3'", False),
    ("implementer", "eval 'git push origin HEAD'", False),
    ("implementer", "gh pr -R o/r merge 1", False),
    ("implementer", "git commit --amend --no-edit", False),
    ("reviewer", "gh pr comment 3 --body hi", False),
    ("reviewer", "gh pr edit 3 --title x", False),
    ("reviewer", "gh pr checkout 3", False),
    ("reviewer", "gh api repos/o/r/issues/3/comments -f body=x", False),
    ("reviewer", "gh api repos/o/r/pulls/3/files", True),
    ("implementer", "gh pr view 3 --json state", True),
])
def test_bash_rules_after_review(repo, role, cmd, allowed):
    cwd, hd = repo
    d = decide(role, bash(cmd, cwd), hd, PROTECTED)
    assert d.allow is allowed, d.reason


def test_protected_entry_without_slash_covers_children(repo):
    cwd, hd = repo
    assert not decide("implementer", write(cwd / "testdata" / "e.json", cwd), hd, ["testdata"]).allow
    assert decide("implementer", write(cwd / "testdatax.py", cwd), hd, ["testdata"]).allow


# ---- turn lock ---------------------------------------------------------------------------

def _turn(tmp_path, turn):
    f = tmp_path / "turn.json"
    f.write_text(json.dumps({"turn": turn, "role": "implementer", "state": "IMPLEMENTING"}))
    (tmp_path / "state.json").write_text(json.dumps({"state": "REVIEWING"}))  # orch has moved on
    return str(f)


@pytest.mark.parametrize("tool", ["Bash", "Edit", "Write", "MultiEdit", "NotebookEdit"])
def test_turn_lock_blocks_changes_after_turn(tmp_path, tool):
    d = turn_decision(tool, _turn(tmp_path, "implementer-r1-2"), "implementer-r0-1")
    assert not d.allow and "your turn is over" in d.reason and "REVIEWING" in d.reason


@pytest.mark.parametrize("tool", ["Read", "Grep", "Glob"])
def test_turn_lock_still_lets_agent_read(tmp_path, tool):
    assert turn_decision(tool, _turn(tmp_path, None), "implementer-r0-1").allow


def test_turn_lock_allows_own_turn_and_fails_closed(tmp_path):
    assert turn_decision("Bash", _turn(tmp_path, "T"), "T").allow
    assert not turn_decision("Bash", str(tmp_path / "missing.json"), "T").allow
    assert turn_decision("Bash", None, None).allow  # not launched by orch


def test_guard_main_applies_turn_lock(tmp_path):
    env = {**os.environ, "ORCH_TURN_FILE": _turn(tmp_path, None), "ORCH_TURN_ID": "T",
           "ORCH_HANDOFF_DIR": str(tmp_path)}
    r = subprocess.run([sys.executable, "-I", "-m", "orch.guard", "implementer"], env=env, capture_output=True,
                       text=True, input=json.dumps(bash("ls", tmp_path)))
    assert r.returncode == 2 and "your turn is over" in r.stderr
