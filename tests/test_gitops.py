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


def _origin_with_new_main_commit(tmp_path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a").write_text("1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "one")
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-q", "-u", "origin", "main")
    other = tmp_path / "other"  # someone merges a PR on GitHub
    _git(tmp_path, "clone", "-q", str(origin), str(other))
    (other / "b").write_text("2\n")
    _git(other, "add", "-A")
    _git(other, "commit", "-qm", "merged on github")
    _git(other, "push", "-q", "origin", "main")
    return repo


@pytest.mark.parametrize("on_main", [True, False])
def test_update_base_fast_forwards_main(tmp_path, on_main):
    repo = _origin_with_new_main_commit(tmp_path)
    if not on_main:
        _git(repo, "switch", "-q", "-c", "elsewhere")
    git = Git(repo)
    assert git.update_base("main") is None
    log = subprocess.run(["git", "log", "--format=%s", "main"], cwd=repo, capture_output=True, text=True).stdout
    assert log.splitlines()[0] == "merged on github"


def test_update_base_warns_without_remote(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "a").write_text("1\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "one")
    assert "could not update main" in Git(tmp_path).update_base("main")


def test_branches_most_recent_first(tmp_path):
    repo = _origin_with_new_main_commit(tmp_path)
    _git(repo, "switch", "-q", "-c", "feat/x")
    (repo / "c").write_text("3\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "work on x")
    names = [b[0] for b in Git(repo).branches()]
    assert names[0] == "feat/x" and "main" in names
    assert Git(repo).branches()[0][2] == "work on x"
