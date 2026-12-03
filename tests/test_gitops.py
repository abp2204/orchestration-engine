import subprocess
from pathlib import Path

import pytest

from fakes import FakeCmd
from orch.gitops import CmdError, Git, GitHub, real_cmd
from orch.handoffs import Finding


def test_ensure_branch_creates_when_missing(tmp_path):
    cmd = FakeCmd({("git", "rev-parse", "--verify", "--quiet"): CmdError(["git"], 1, "")})
    Git(tmp_path, cmd).ensure_branch("feat/x", "main")
    assert ["git", "switch", "-c", "feat/x", "main"] in cmd.calls


def test_ensure_branch_reuses_existing(tmp_path):
    cmd = FakeCmd({("git", "rev-parse", "--verify", "--quiet"): "abc\n"})
    Git(tmp_path, cmd).ensure_branch("feat/x", "main")
    assert ["git", "switch", "feat/x"] in cmd.calls
    assert not [c for c in cmd.calls if "-c" in c]


def test_create_draft_pr_reuses_open_pr(tmp_path):
    cmd = FakeCmd({("gh", "pr", "list"): '[{"number": 7}]'})
    assert GitHub(tmp_path, cmd).create_draft_pr("feat/x", "main", "T", tmp_path / "b.md") == 7
    assert not cmd.called("gh", "pr", "create")


def test_create_draft_pr_parses_number(tmp_path):
    cmd = FakeCmd({("gh", "pr", "list"): "[]", ("gh", "pr", "create"): "https://github.com/o/r/pull/12\n"})
    assert GitHub(tmp_path, cmd).create_draft_pr("feat/x", "main", "T", tmp_path / "b.md") == 12
    create = cmd.called("gh", "pr", "create")[0]
    assert "--draft" in create and "--head" in create and "feat/x" in create


def test_inline_comment_skipped_without_line(tmp_path):
    cmd = FakeCmd()
    GitHub(tmp_path, cmd).inline_comment(3, "abc", Finding(severity="blocking", file="main.py", summary="x"))
    assert cmd.calls == []


def test_inline_comment_args(tmp_path):
    cmd = FakeCmd({("gh", "repo", "view"): '{"nameWithOwner": "o/r"}'})
    f = Finding(severity="blocking", file="main.py", line=40, summary="bad", repro="run it")
    GitHub(tmp_path, cmd).inline_comment(3, "abc", f)
    call = cmd.called("gh", "api")[0]
    assert "repos/o/r/pulls/3/comments" in call
    assert "path=main.py" in call and "line=40" in call and "commit_id=abc" in call


def test_pr_state_parses_json(tmp_path):
    cmd = FakeCmd({("gh", "pr", "view"): '{"state": "MERGED"}'})
    assert GitHub(tmp_path, cmd).pr_state(3) == "MERGED"


def test_comment_review_and_ready(tmp_path):
    cmd = FakeCmd()
    gh = GitHub(tmp_path, cmd)
    gh.comment_review(3, tmp_path / "r.md")
    gh.mark_ready(3)
    gh.comment(3, tmp_path / "c.md")
    assert cmd.called("gh", "pr", "review", "3", "--comment")
    assert cmd.called("gh", "pr", "ready", "3")
    assert cmd.called("gh", "pr", "comment", "3")


def test_real_cmd_raises_on_failure(tmp_path):
    with pytest.raises(CmdError) as e:
        real_cmd(["git", "rev-parse", "HEAD"], tmp_path)
    assert e.value.returncode != 0


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def test_commit_count_and_changed_paths_real_repo(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "a.txt").write_text("a")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "a")
    git = Git(tmp_path)
    assert git.is_clean() and git.current_branch() == "main"
    git.ensure_branch("feat/x", "main")
    base = git.head()
    (tmp_path / "b.txt").write_text("b")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "b")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "t.py").write_text("x")
    git.add_commit(["tests/t.py"], "c")
    assert git.commit_count("main") == 2
    assert sorted(git.changed_paths(base)) == ["b.txt", "tests/t.py"]
    assert git.branch_exists("feat/x") and not git.branch_exists("nope")
    (tmp_path / "untracked").write_text("x")
    assert git.is_clean()
    (tmp_path / "b.txt").write_text("changed")
    assert not git.is_clean()


def test_numstat_real_repo(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "a.txt").write_text("a\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "a")
    git = Git(tmp_path)
    git.ensure_branch("feat/x", "main")
    (tmp_path / "a.txt").write_text("b\nc\n")
    (tmp_path / "img.bin").write_bytes(b"\x00\x01\x02")
    git.add_commit(["a.txt", "img.bin"], "change")
    assert git.numstat("main") == {"a.txt": (2, 1), "img.bin": (0, 0)}
