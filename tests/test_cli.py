import subprocess
from pathlib import Path

import pytest

from orch.cli import _drive as REAL_DRIVE
from orch.cli import main
from orch.config import OrchConfig, load_config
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


@pytest.fixture(autouse=True)
def no_driving(monkeypatch, tmp_path_factory):
    """CLI tests never drive a real engine (it would wait for agents and approval), and keep user
    settings in a temp folder."""
    monkeypatch.setattr("orch.cli._drive", lambda engine: 0)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path_factory.mktemp("config")))


def run_cli(repo, *args):
    return main(["run", "tasks/row-validation.md", "--target", str(repo), *args])


def test_run_refuses_dirty_tree(repo, capsys):
    (repo / "app.py").write_text("changed\n")
    assert run_cli(repo) == 1
    assert "target repo has uncommitted changes" in capsys.readouterr().err
    assert not run_dir_for(repo, "row-validation").exists()


def test_run_from_any_branch_with_explicit_branch(repo, monkeypatch):
    sh(repo, "switch", "-q", "-c", "other")
    started = {}
    monkeypatch.setattr("orch.cli._build_engine", lambda target, store, cfg, no_tmux: started.setdefault("s", store.load()))
    assert run_cli(repo, "--branch", "other") == 0
    assert started["s"].branch == "other"


def test_run_refuses_base_branch(repo, capsys):
    assert run_cli(repo, "--branch", "main") == 1
    assert "never commits to it" in capsys.readouterr().err


def test_run_refuses_existing_run(repo, capsys):
    RunStore(run_dir_for(repo, "row-validation")).save(RunState(
        slug="row-validation", task_path="tasks/row-validation.md", title="x", state=State.REVIEWING, branch="b"))
    assert run_cli(repo) == 1
    err = " ".join(capsys.readouterr().err.split())
    assert "orch resume row-validation" in err and "orch rerun row-validation" in err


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


def test_resume_switches_to_the_run_branch(repo, capsys):
    _stopped_run(repo)
    sh(repo, "switch", "-q", "-c", "feat/row-validation")
    sh(repo, "switch", "-q", "main")
    assert main(["resume", "row-validation", "--target", str(repo)]) == 0
    from orch.gitops import Git
    assert Git(repo).current_branch() == "feat/row-validation"


def test_resume_refuses_dirty_tree_off_branch(repo, capsys):
    _stopped_run(repo)
    sh(repo, "switch", "-q", "-c", "feat/row-validation")
    sh(repo, "switch", "-q", "main")
    (repo / "app.py").write_text("wip\n")
    assert main(["resume", "row-validation", "--target", str(repo)]) == 1
    assert "switch to feat/row-validation" in capsys.readouterr().err


def test_resume_keeps_leftovers_for_an_interrupted_agent_step(repo, capsys):
    _stopped_run(repo)  # stopped in IMPLEMENTING: the implementer will pick the leftovers up
    sh(repo, "switch", "-q", "-c", "feat/row-validation")
    (repo / "app.py").write_text("wip\n")
    assert main(["resume", "row-validation", "--target", str(repo)]) == 0
    assert "Keeping 1 uncommitted change" in capsys.readouterr().out


@pytest.mark.parametrize("failed_from,extra", [(State.REVIEWING, []), (State.IMPLEMENTING, ["--accept"])])
def test_resume_refuses_dirty_tree(repo, capsys, failed_from, extra):
    _stopped_run(repo, failed_from=failed_from)
    sh(repo, "switch", "-q", "-c", "feat/row-validation")
    (repo / "app.py").write_text("wip\n")
    assert main(["resume", "row-validation", "--target", str(repo), *extra]) == 1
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



# ---- run naming, reruns, branch picker ---------------------------------------------------------

def _capture_start(monkeypatch):
    started = {}
    monkeypatch.setattr("orch.cli._build_engine",
                        lambda target, store, cfg, no_tmux: started.setdefault("s", store.load()))
    return started


def test_run_name_comes_from_the_title(repo, monkeypatch):
    (repo / "tasks" / "PRD.md").write_text("# Row-level Validation!\n")
    started = _capture_start(monkeypatch)
    assert main(["run", "tasks/PRD.md", "--target", str(repo)]) == 0
    st = started["s"]
    assert st.slug == "row-level-validation" and st.branch == "feat/row-level-validation"
    assert st.doc_slug == "row-level-validation"


def test_same_file_reruns_after_merge_without_renaming(repo, monkeypatch):
    RunStore(run_dir_for(repo, "row-validation")).save(RunState(
        slug="row-validation", task_path="tasks/row-validation.md", title="Row validation", state=State.COMPLETE,
        branch="feat/row-validation", doc_slug="row-validation"))
    sh(repo, "branch", "feat/row-validation")  # the merged run's branch is still around locally
    started = _capture_start(monkeypatch)
    assert run_cli(repo) == 0
    st = started["s"]
    assert st.slug == "row-validation-2" and st.branch == "feat/row-validation-2"
    assert st.doc_slug == "row-validation"


def test_rerun_cancels_an_open_run_and_starts_again(repo, monkeypatch):
    store = _stopped_run(repo)
    started = _capture_start(monkeypatch)
    assert main(["rerun", "row-validation", "--target", str(repo)]) == 0
    assert store.load().state == State.CANCELLED
    assert started["s"].slug == "row-validation-2"


def test_runs_can_be_named_by_task_file(repo, monkeypatch, capsys):
    _stopped_run(repo)
    monkeypatch.chdir(repo)
    assert main(["status", "tasks/row-validation.md"]) == 0
    assert "NEEDS_HUMAN_ATTENTION" in capsys.readouterr().out


def _tty(monkeypatch, answers):
    import io
    import sys
    fake = io.StringIO()
    fake.isatty = lambda: True
    monkeypatch.setattr(sys, "stdin", fake)
    replies = iter(answers)
    monkeypatch.setattr("orch.cli.console.input", lambda prompt="": next(replies))


def test_branch_picker_defaults_to_a_new_branch(repo, monkeypatch):
    _tty(monkeypatch, [""])
    started = _capture_start(monkeypatch)
    assert run_cli(repo) == 0
    assert started["s"].branch == "feat/row-validation"


def test_branch_picker_picks_an_existing_branch(repo, monkeypatch, capsys):
    sh(repo, "branch", "feat/older-work")
    _tty(monkeypatch, ["1"])
    started = _capture_start(monkeypatch)
    assert run_cli(repo) == 0
    assert started["s"].branch == "feat/older-work"
    out = capsys.readouterr().out
    assert "Which branch" in out and "(existing)" in out


def test_branch_picker_takes_a_typed_name_and_rejects_bad_ones(repo, monkeypatch, capsys):
    _tty(monkeypatch, ["bad..name", "fix/my-thing"])
    started = _capture_start(monkeypatch)
    assert run_cli(repo) == 0
    assert started["s"].branch == "fix/my-thing"
    assert "isn't a valid branch name" in capsys.readouterr().out


# ---- cancel, revert, doctor, Ctrl-C ----------------------------------------------------------------

def test_cancel_stopped_run(repo, capsys):
    store = _stopped_run(repo)
    sh(repo, "branch", "feat/row-validation")
    assert main(["cancel", "row-validation", "--target", str(repo)]) == 0
    assert store.load().state == State.CANCELLED
    assert "--clean" in capsys.readouterr().out
    assert main(["cancel", "row-validation", "--target", str(repo)]) == 1  # already finished


def test_cancel_clean_deletes_the_branch(repo):
    store = _stopped_run(repo)
    sh(repo, "switch", "-q", "-c", "feat/row-validation")
    assert main(["cancel", "row-validation", "--target", str(repo), "--clean"]) == 0
    from orch.gitops import Git
    git = Git(repo)
    assert git.current_branch() == "main" and not git.branch_exists("feat/row-validation")


def test_cancel_while_orch_runs_goes_through_the_engine(repo, monkeypatch):
    import os
    store = _stopped_run(repo, state=State.IMPLEMENTING)
    store.pid_path.write_text(str(os.getpid()))
    monkeypatch.setattr("orch.cli.time.sleep", lambda s: store.save(store.load().model_copy(
        update={"state": State.CANCELLED})) if store.has_request("cancel") else None)
    assert main(["cancel", "row-validation", "--target", str(repo)]) == 0
    assert store.has_request("cancel")


def test_revert_only_for_merged_runs(repo, capsys):
    _stopped_run(repo)
    assert main(["revert", "row-validation", "--target", str(repo)]) == 1
    assert "only a merged run can be reverted" in " ".join(capsys.readouterr().err.split())


def test_revert_opens_a_revert_pr(tmp_path, monkeypatch):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    sh(repo, "init", "-q", "-b", "main")
    (repo / "app.py").write_text("x = 0\n")
    sh(repo, "add", "-A")
    sh(repo, "commit", "-qm", "init")
    sh(repo, "switch", "-q", "-c", "feat/mul")
    (repo / "app.py").write_text("x = 1\n")
    sh(repo, "commit", "-qam", "feat")
    sh(repo, "switch", "-q", "main")
    sh(repo, "merge", "-q", "--no-ff", "-m", "Merge pull request #7", "feat/mul")
    sh(repo, "remote", "add", "origin", str(origin))
    sh(repo, "push", "-q", "-u", "origin", "main")
    merge_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()
    store = RunStore(run_dir_for(repo, "mul"))
    store.save(RunState(slug="mul", task_path="t.md", title="Add mul", state=State.COMPLETE, branch="feat/mul",
                        pr_number=7))
    (repo / ".git" / "info" / "exclude").write_text(".orch/\n")
    made = {}
    monkeypatch.setattr("orch.cli.GitHub.merge_commit", lambda self, pr: merge_sha)
    monkeypatch.setattr("orch.cli.GitHub.create_pr",
                        lambda self, branch, base, title, body: made.update(branch=branch, title=title) or 9)
    monkeypatch.setattr("orch.cli.GitHub.pr_url", lambda self, pr: f"https://github.com/o/r/pull/{pr}")
    assert main(["revert", "mul", "--target", str(repo)]) == 0
    assert made == {"branch": "revert/mul", "title": "Revert: Add mul"} and store.load().revert_pr == 9
    shown = subprocess.run(["git", "show", "revert/mul:app.py"], cwd=repo, capture_output=True, text=True).stdout
    assert shown == "x = 0\n"  # the merge is undone on the revert branch
    remote = subprocess.run(["git", "ls-remote", "origin", "revert/mul"], cwd=repo, capture_output=True, text=True)
    assert remote.stdout.strip()
    from orch.gitops import Git
    assert Git(repo).current_branch() == "main"


def test_doctor_reports_problems(repo, monkeypatch, capsys):
    import orch.doctor as doctor
    monkeypatch.setattr(doctor.shutil, "which", lambda t: None if t == "tmux" else f"/bin/{t}")

    def fake_run(argv, cwd, timeout=20):
        if argv[:2] == ["gh", "auth"]:
            return 1, "You are not logged into any GitHub hosts."
        if argv[:2] == ["claude", "auth"]:
            return 0, '{"loggedIn": true}'
        if argv[:2] == ["git", "ls-remote"]:
            return 2, "fatal: 'origin' does not appear to be a git repository"
        return doctor.subprocess.run(argv, cwd=cwd, capture_output=True, text=True).returncode, ""

    monkeypatch.setattr(doctor, "_run", fake_run)
    assert main(["doctor", "--target", str(repo)]) == 1
    out = capsys.readouterr().out
    assert "gh auth login" in out and "git remote add origin" in out and "brew install tmux" in out
    assert "claude signed in" in out


def test_ctrl_c_pauses_with_resume_hint(repo, capsys):
    store = _stopped_run(repo, state=State.IMPLEMENTING)

    class Interrupted:
        runner = None

        def __init__(self):
            self.store = store

        def run(self):
            raise KeyboardInterrupt

    assert REAL_DRIVE(Interrupted()) == 130
    out = " ".join(capsys.readouterr().out.split())
    assert "orch resume row-validation" in out and "orch cancel row-validation" in out
    assert not store.pid_path.exists()



# ---- help and tips -----------------------------------------------------------------------------

def test_help_lists_every_command(capsys):
    assert main(["help"]) == 0
    out = capsys.readouterr().out
    for cmd in ("run", "approve", "status", "resume", "replan", "cancel", "rerun", "revert", "doctor", "tips"):
        assert f"orch {cmd}" in out
    assert main([]) == 0 and "orch run" in capsys.readouterr().out  # bare `orch` shows help too


def _panel_text(live=True):
    from orch.cli import _status_panel
    from rich.console import Console
    c = Console(width=100, record=True)
    st = RunState(slug="s", task_path="t", title="x", state=State.IMPLEMENTING, branch="b")
    c.print(_status_panel(st, RunStore(Path("/nonexistent")), 2, live=live))
    return c.export_text()


def test_tips_toggle_persists(capsys):
    assert "zoom pane" in _panel_text()
    assert main(["tips", "off"]) == 0
    assert "zoom pane" not in _panel_text() and "help" in _panel_text()
    assert main(["tips"]) == 0 and "off" in capsys.readouterr().out
    assert main(["tips", "on"]) == 0
    assert "zoom pane" in _panel_text()


def test_orch_pane_commands(repo, capsys):
    from orch.cli import _pane_command
    store = _stopped_run(repo, state=State.IMPLEMENTING)
    redraws = []
    _pane_command(store, "tips\n", lambda: redraws.append(1))
    assert redraws == [1] and "zoom pane" not in _panel_text()
    _pane_command(store, "orch tips on", lambda: redraws.append(1))
    assert "zoom pane" in _panel_text()
    _pane_command(store, "help", lambda: None)
    out = capsys.readouterr().out
    assert "Type in this pane" in out and "orch doctor" in out
    _pane_command(store, "frobnicate", lambda: None)
    assert "Type help" in " ".join(capsys.readouterr().out.split())
    _pane_command(store, "replan", lambda: None)
    assert store.has_request("replan")


# ---- continuing a stopped run ------------------------------------------------------------------

@pytest.mark.parametrize("failed_from", [State.IMPLEMENTING, State.REVIEWING])
def test_resume_leaves_other_task_docs_alone(repo, capsys, failed_from):
    (repo / "tasks" / "rich-ui.md").write_text("# Rich UI\n")
    sh(repo, "add", "-A")
    sh(repo, "commit", "-qm", "next task")
    _stopped_run(repo, failed_from=failed_from)
    sh(repo, "switch", "-q", "-c", "feat/row-validation")
    (repo / "tasks" / "rich-ui.md").write_text("# Rich UI\n\nedited\n")
    assert main(["resume", "row-validation", "--target", str(repo)]) == 0
    assert "Leaving tasks/rich-ui.md alone" in " ".join(capsys.readouterr().out.split())


def test_y_in_the_pane_continues_a_stopped_run(repo, capsys):
    from orch.cli import _pane_command
    store = _stopped_run(repo)
    _pane_command(store, "y\n", lambda: None)
    assert store.has_request("resume") and not store.has_request("approve")
    _pane_command(store, "accept\n", lambda: None)
    assert store.has_request("accept")
    _pane_command(store, "q\n", lambda: None)
    assert store.has_request("quit")


def test_y_while_working_is_not_a_resume(repo, capsys):
    from orch.cli import _pane_command
    store = _stopped_run(repo, state=State.IMPLEMENTING)
    _pane_command(store, "resume\n", lambda: None)
    assert not store.has_request("resume")
    assert "Nothing to resume" in capsys.readouterr().out


def test_approve_from_a_shell_points_a_stopped_run_to_resume(repo, capsys):
    store = _stopped_run(repo)
    assert main(["approve", "row-validation", "--target", str(repo)]) == 1
    assert "orch resume row-validation" in capsys.readouterr().err
    assert not store.has_request("resume")


def test_waiting_orch_pane_resumes_on_y(repo):
    from orch.cli import _wait_for_human
    from orch.cli import _ensure_excluded
    store = _stopped_run(repo)
    _ensure_excluded(repo)
    sh(repo, "switch", "-q", "-c", "feat/row-validation")

    class Waiting:
        cfg = OrchConfig()

        def __init__(self):
            self.store, self.reopened, self.ran = store, [], 0

        def reopen(self, budget=None, accept=False):
            self.reopened.append(accept)

        def run(self):
            self.ran += 1
            return store.load()

    eng = Waiting()
    store.request("accept")
    _wait_for_human(eng, poll_s=0)
    assert eng.reopened == [True] and eng.ran == 1
    store.request("quit")
    assert _wait_for_human(eng, poll_s=0) is None


def test_agents_open_section_in_live_panel():
    from orch.agentview import Agent
    from orch.cli import _status_panel, PANEL_WIDTH
    from rich.console import Console
    c = Console(width=200, record=True)
    st = RunState(slug="s", task_path="t", title="x", state=State.IMPLEMENTING, branch="b")
    ags = [Agent("%1", "s:qa", "QA r0 - done (pane stays open)", False),
           Agent("%2", "s:implementer", "implementer r0 - working", True)]
    c.print(_status_panel(st, RunStore(Path("/nonexistent")), 2, live=True, agents=ags))
    text = c.export_text()
    assert "Agents open" in text and "▶ 2" in text and "(showing)" in text and "Ctrl-b Tab" in text and "(3)" not in text
    assert "next agent" in text  # on the tmux tip sheet
    assert max(len(l) for l in text.splitlines()) <= PANEL_WIDTH


def test_orch_pane_agent_commands(repo, monkeypatch, capsys):
    from orch import cli
    calls = []

    class R:
        main = "%0"
        def agents(self):
            from orch.agentview import Agent
            return [Agent("%1", "k1", "a", True), Agent("%2", "k2", "b", False)]

    monkeypatch.setenv("XDG_CONFIG_HOME", str(repo / "cfg"))
    monkeypatch.setattr(cli.agentview, "cycle", lambda main, step, focus=None: calls.append(("cycle", step)))
    monkeypatch.setattr(cli.agentview, "pick", lambda main, i, focus=None: calls.append(("pick", i)) or True)
    monkeypatch.setattr(cli.agentview, "show_all", lambda main: calls.append(("all",)))
    store = RunStore(repo / ".orch" / "runs" / "x")
    redraws = []
    for line in ("next", "prev", "2", "view all"):
        cli._pane_command(store, line + "\n", lambda: redraws.append(1), R())
    assert calls == [("cycle", 1), ("cycle", -1), ("pick", 1), ("all",)] and len(redraws) == 4
    assert cli.user_settings.load()["agent_view"] == "all"
