import subprocess
from pathlib import Path

import pytest

from orch.cli import main
from orch.config import load_config
from orch.states import State
from orch.store import RunState, RunStore, run_dir_for


def sh(repo, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    sh(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "tasks").mkdir()
    (tmp_path / "tasks" / "row-validation.md").write_text("# Row validation\n\n## Acceptance criteria\n- a\n")
    (tmp_path / "app.py").write_text("x\n")
    sh(tmp_path, "add", "-A")
    sh(tmp_path, "commit", "-qm", "init")
    return tmp_path


def run_cli(repo, *args):
    return main(["run", "tasks/row-validation.md", "--target", str(repo), *args])


def test_run_refuses_dirty_tree(repo, capsys):
    (repo / "app.py").write_text("changed\n")
    assert run_cli(repo) == 1
    assert "target repo has uncommitted changes" in capsys.readouterr().err
    assert not run_dir_for(repo, "row-validation").exists()


def test_run_refuses_wrong_branch(repo, capsys):
    sh(repo, "switch", "-q", "-c", "other")
    assert run_cli(repo) == 1
    assert "start from main" in capsys.readouterr().err
    assert not run_dir_for(repo, "row-validation").exists()


def test_run_refuses_existing_run(repo, capsys):
    RunStore(run_dir_for(repo, "row-validation")).save(RunState(
        slug="row-validation", task_path="tasks/row-validation.md", title="x", state=State.REVIEWING, branch="b"))
    assert run_cli(repo) == 1
    assert "orch resume row-validation" in capsys.readouterr().err


def test_run_refuses_missing_task(repo, capsys):
    assert main(["run", "tasks/nope.md", "--target", str(repo)]) == 1
    assert "not found" in capsys.readouterr().err


def test_untracked_task_file_is_allowed(repo, monkeypatch):
    (repo / "tasks" / "new.md").write_text("# New\n")
    started = {}
    monkeypatch.setattr("orch.cli._build_engine", lambda target, store, cfg, no_tmux: started.setdefault("s", store.load()))
    assert main(["run", "tasks/new.md", "--target", str(repo)]) == 0
    st = started["s"]
    assert st.state == State.AWAITING_PLAN_APPROVAL and st.title == "New" and st.branch == "feat/new"


def test_brainstorm_starts_in_brainstorming(repo, monkeypatch):
    started = {}
    monkeypatch.setattr("orch.cli._build_engine", lambda target, store, cfg, no_tmux: started.setdefault("s", store.load()))
    assert main(["run", "tasks/idea.md", "--target", str(repo), "--brainstorm"]) == 0
    assert started["s"].state == State.BRAINSTORMING


def test_approve_refused_before_the_task_is_written(repo):
    store = RunStore(run_dir_for(repo, "row-validation"))
    store.save(RunState(slug="row-validation", task_path="tasks/none.md", title="x", state=State.BRAINSTORMING,
                        branch="b"))
    assert main(["approve", "row-validation", "--target", str(repo)]) == 1
    assert not store.has_request("approve")


def test_approve_requests_approval(repo, capsys):
    store = RunStore(run_dir_for(repo, "row-validation"))
    store.save(RunState(slug="row-validation", task_path="tasks/row-validation.md", title="x",
                        state=State.AWAITING_PLAN_APPROVAL, branch="b"))
    assert main(["approve", "row-validation", "--target", str(repo)]) == 0
    assert store.has_request("approve") and "orch resume row-validation" in capsys.readouterr().out


def test_approve_refused_once_past_planning(repo):
    store = RunStore(run_dir_for(repo, "row-validation"))
    store.save(RunState(slug="row-validation", task_path="t", title="x", state=State.REVIEWING, branch="b"))
    assert main(["approve", "row-validation", "--target", str(repo)]) == 1
    assert not store.has_request("approve")


def test_replan_while_orch_runs_only_requests(repo):
    import os
    store = RunStore(run_dir_for(repo, "row-validation"))
    store.save(RunState(slug="row-validation", task_path="t", title="x", state=State.IMPLEMENTING, branch="b"))
    store.pid_path.write_text(str(os.getpid()))  # "orch is running"
    assert main(["replan", "row-validation", "--target", str(repo)]) == 0
    assert store.has_request("replan") and store.load().state == State.IMPLEMENTING


def test_replan_when_orch_stopped_drives_the_run(repo, monkeypatch):
    store = RunStore(run_dir_for(repo, "row-validation"))
    store.save(RunState(slug="row-validation", task_path="t", title="x", state=State.NEEDS_HUMAN_ATTENTION,
                        branch="b", failed_from=State.IMPLEMENTING, reason="timed out"))
    store.pid_path.write_text("999999999")  # stale pid from a crashed orch
    driven = []
    monkeypatch.setattr("orch.cli._build_engine", lambda *a: "engine")
    monkeypatch.setattr("orch.cli._drive", lambda e: driven.append(e) or 0)
    assert main(["replan", "row-validation", "--target", str(repo)]) == 0
    assert driven == ["engine"] and store.has_request("replan")


def test_replan_refused_after_merge(repo):
    store = RunStore(run_dir_for(repo, "row-validation"))
    store.save(RunState(slug="row-validation", task_path="t", title="x", state=State.COMPLETE, branch="b"))
    assert main(["replan", "row-validation", "--target", str(repo)]) == 1


def test_live_panel_has_tmux_tips_and_orch_keys():
    from orch.cli import _status_panel, PANEL_WIDTH
    from rich.console import Console
    c = Console(width=200, record=True)
    st = RunState(slug="s", task_path="t", title="x", state=State.IMPLEMENTING, branch="b")
    c.print(_status_panel(st, RunStore(Path("/nonexistent")), 2, live=True))
    text = c.export_text()
    assert "zoom" in text and "detach" in text and "replan" in text and "steer" in text
    assert max(len(l) for l in text.splitlines()) <= PANEL_WIDTH


def test_approve_unknown_run(repo, capsys):
    assert main(["approve", "nope", "--target", str(repo)]) == 1
    assert "no run" in capsys.readouterr().err


def test_load_config_defaults(tmp_path):
    cfg = load_config(tmp_path)
    assert cfg.base_branch == "main" and cfg.protected_paths == ["tests/"] and cfg.review_context == []
    assert cfg.test_command == ["uv", "run", "pytest", "-q"] and cfg.revision_budget == 2


def test_load_config_reads_toml(tmp_path):
    (tmp_path / "orch.toml").write_text(
        'base_branch = "dev"\nprotected_paths = ["tests/", "source.csv"]\nreview_context = ["source.csv"]\n'
        '[timeouts]\nreview = 60\n')
    cfg = load_config(tmp_path)
    assert cfg.base_branch == "dev" and "source.csv" in cfg.protected_paths and cfg.review_context == ["source.csv"]
    assert cfg.timeouts["review"] == 60 and cfg.timeouts["implement"] == 1200


def test_orch_dir_excluded(repo, monkeypatch):
    monkeypatch.setattr("orch.cli._build_engine", lambda *a: None)
    run_cli(repo)
    excl = (repo / ".git" / "info" / "exclude").read_text()
    assert ".orch/" in excl and "orch-attention/" in excl
    assert subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True).stdout == ""
    # a reviewer that runs the tests must not leave the tree "dirty" with caches
    (repo / "__pycache__").mkdir()
    (repo / "__pycache__" / "app.cpython-312.pyc").write_bytes(b"x")
    (repo / ".pytest_cache").mkdir()
    (repo / ".pytest_cache" / "v").write_text("x")
    assert subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=repo,
                          capture_output=True, text=True).stdout == ""


def test_status_lists_runs(repo, capsys):
    RunStore(run_dir_for(repo, "row-validation")).save(RunState(
        slug="row-validation", task_path="t", title="x", state=State.REVIEWING, branch="b", pr_number=3))
    assert main(["status", "--target", str(repo)]) == 0
    out = capsys.readouterr().out
    assert "row-validation" in out and "REVIEWING" in out


# ---- final review fixes ------------------------------------------------------------------

def _stopped_run(repo, state=State.NEEDS_HUMAN_ATTENTION, failed_from=State.IMPLEMENTING):
    store = RunStore(run_dir_for(repo, "row-validation"))
    store.save(RunState(slug="row-validation", task_path="tasks/row-validation.md", title="x", state=state,
                        branch="feat/row-validation", reason="no commits", failed_from=failed_from))
    return store


def test_resume_refuses_wrong_branch(repo, capsys):
    _stopped_run(repo)
    sh(repo, "switch", "-q", "-c", "feat/row-validation")
    sh(repo, "switch", "-q", "main")
    assert main(["resume", "row-validation", "--target", str(repo)]) == 1
    assert "switch to feat/row-validation" in capsys.readouterr().err


def test_resume_refuses_dirty_tree(repo, capsys):
    _stopped_run(repo)
    sh(repo, "switch", "-q", "-c", "feat/row-validation")
    (repo / "app.py").write_text("wip\n")
    assert main(["resume", "row-validation", "--target", str(repo)]) == 1
    assert "uncommitted changes" in capsys.readouterr().err


def test_resume_accept_passes_flag(repo, monkeypatch):
    store = _stopped_run(repo)
    sh(repo, "switch", "-q", "-c", "feat/row-validation")
    seen = {}

    class FakeEngine:
        def __init__(self):
            self.st = store.load()
            self.store, self.runner = store, None

        def reopen(self, budget=None, accept=False):
            seen.update(budget=budget, accept=accept)

        def run(self):
            return self.st

    monkeypatch.setattr("orch.cli._build_engine", lambda *a: FakeEngine())
    main(["resume", "row-validation", "--target", str(repo), "--accept", "--budget", "3"])
    assert seen == {"budget": 3, "accept": True}


def test_run_from_subfolder_uses_repo_root(repo, monkeypatch):
    (repo / "sub").mkdir()
    monkeypatch.setattr("orch.cli._build_engine", lambda *a: None)
    monkeypatch.chdir(repo / "sub")
    assert main(["run", "../tasks/row-validation.md"]) == 0
    assert run_dir_for(repo, "row-validation").exists()
    assert not (repo / "sub" / ".git").exists()


def test_untracked_task_file_is_excluded(repo, monkeypatch):
    (repo / "tasks" / "new.md").write_text("# New\n")
    monkeypatch.setattr("orch.cli._build_engine", lambda *a: None)
    assert main(["run", "tasks/new.md", "--target", str(repo)]) == 0
    assert "tasks/new.md" in (repo / ".git" / "info" / "exclude").read_text().splitlines()
    assert subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True).stdout == ""


def test_task_outside_repo_rejected(repo, tmp_path_factory, capsys):
    outside = tmp_path_factory.mktemp("o") / "t.md"
    outside.write_text("# t\n")
    assert main(["run", str(outside), "--target", str(repo)]) == 1
    assert "inside the repo" in capsys.readouterr().err


def test_status_shows_budget_zero(repo, capsys):
    store = RunStore(run_dir_for(repo, "row-validation"))
    store.save(RunState(slug="row-validation", task_path="t", title="x", state=State.REVIEWING, branch="b",
                        budget_override=0))
    main(["status", "row-validation", "--target", str(repo)])
    assert "0 / 0" in capsys.readouterr().out


def test_status_panel_fits_tmux_main_pane():
    from orch.cli import _status_panel, PANEL_WIDTH
    from rich.console import Console
    c = Console(width=210, record=True)
    st = RunState(slug="s", task_path="t", title="x", state=State.AWAITING_PLAN_APPROVAL, branch="b")
    c.print(_status_panel(st, RunStore(Path("/nonexistent")), 2))
    assert max(len(l) for l in c.export_text().splitlines()) <= PANEL_WIDTH <= 80
