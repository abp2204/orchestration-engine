import json
import subprocess
from pathlib import Path

import pytest

from fakes import FakeCmd, FakeRunner
from orch.config import OrchConfig
from orch.engine import Engine
from orch.gitops import Git, GitHub
from orch.runners import AgentResult
from orch.states import Event as E, State as S
from orch.store import RunState, RunStore, run_dir_for

PRD = "# Row validation\n\n## Acceptance criteria\n- Reject ambiguous plants\n"
IMPL = "## Summary\nDid it.\n\n## Files changed\n- app.py\n\n## Reading order\n- `app.py` — start here\n\n## How to verify\npytest\n"
BLOCK = {"severity": "blocking", "file": "app.py", "line": 1, "summary": "ambiguous plant resolution"}


def sh(repo, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def env(tmp_path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    sh(repo, "init", "-q", "-b", "main")
    (repo / ".git" / "info" / "exclude").write_text(".orch/\norch-attention/\n")
    (repo / "tasks").mkdir()
    (repo / "tasks" / "t.md").write_text(PRD)
    (repo / "app.py").write_text("x = 0\n")
    sh(repo, "add", "-A")
    sh(repo, "commit", "-qm", "init")
    sh(repo, "remote", "add", "origin", str(origin))
    sh(repo, "push", "-q", "-u", "origin", "main")
    store = RunStore(run_dir_for(repo, "t"))
    store.save(RunState(slug="t", task_path="tasks/t.md", title="Row validation",
                        state=S.AWAITING_PLAN_APPROVAL, branch="feat/t", plan_approved=True))
    return repo, store


def make_engine(repo, store, script, pr_state="MERGED", tests=None, cfg=None):
    cmd = FakeCmd({("gh", "pr", "list"): "[]", ("gh", "pr", "create"): "https://github.com/o/r/pull/1\n",
                   ("gh", "pr", "view"): json.dumps({"state": pr_state}),
                   ("gh", "repo", "view"): '{"nameWithOwner": "o/r"}'})
    results = list(tests or [(True, "ok")])

    def run_tests(command, cwd, timeout):
        r = results.pop(0) if len(results) > 1 else results[0]
        if isinstance(r, Exception):
            raise r
        return r

    runner = FakeRunner(script)
    eng = Engine(repo, store, cfg or OrchConfig(test_command=["true"], qa_agent=False), runner, Git(repo), GitHub(repo, cmd),
                 run_tests=run_tests, sleep=lambda s: None)
    return eng, runner, cmd


def implement(content="x = 1\n", path="app.py", handoff=IMPL):
    def fn(cwd: Path):
        p = cwd / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
        sh(cwd, "add", "-A")
        sh(cwd, "commit", "-qm", f"edit {path}")
        if handoff is not None:
            (cwd / ".orch" / "runs" / "t" / "handoffs" / "implementation.md").write_text(handoff)
    return fn


def review(verdict, findings=None, raw=None):
    def fn(cwd: Path):
        p = cwd / ".orch" / "runs" / "t" / "handoffs" / "review.json"
        p.write_text(raw if raw is not None else json.dumps(
            {"verdict": verdict, "findings": findings or [], "checks_run": ["pytest"]}))
    return fn


def events(store):
    return [e.event for e in store.events()]


def test_happy_path_with_one_repair(env):
    repo, store = env
    eng, runner, cmd = make_engine(repo, store, {
        ("implementer", 0): implement("x = 1\n"),
        ("reviewer", 0): review("fail", [BLOCK]),
        ("implementer", 1): implement("x = 2\n"),
        ("reviewer", 1): review("pass"),
    })
    final = eng.run()
    assert final.state == S.COMPLETE
    assert final.revision == 1
    assert events(store) == [E.PLAN_APPROVED, E.BRANCH_READY, E.IMPLEMENTED, E.PR_OPENED, E.REVIEW_FAILED,
                             E.REPAIRED, E.REVIEW_PASSED, E.TESTS_PASSED, E.MERGED]
    assert cmd.called("gh", "pr", "ready", "1")
    assert len(cmd.called("gh", "pr", "review", "1", "--comment")) == 2
    assert "ambiguous plant resolution" in runner.calls[2][1]
    assert (repo / "docs" / "tasks" / "t.md").read_text() == PRD
    body = cmd.called("gh", "pr", "edit")[-1]
    assert body
    remote = subprocess.run(["git", "ls-remote", "origin", "feat/t"], cwd=repo, capture_output=True, text=True).stdout
    assert remote.split()[0] == Git(repo).head()


def test_budget_exhausted_needs_human(env):
    repo, store = env
    script = {("implementer", i): implement(f"x = {i + 1}\n") for i in range(3)}
    script |= {("reviewer", i): review("fail", [BLOCK]) for i in range(3)}
    eng, runner, cmd = make_engine(repo, store, script)
    final = eng.run()
    assert final.state == S.NEEDS_HUMAN_ATTENTION
    assert final.reason == "revision budget spent"
    assert final.revision == 2
    assert not cmd.called("gh", "pr", "ready")


def test_fail_writes_attention_report_first(env):
    repo, store = env
    script = {("implementer", i): implement(f"x = {i + 1}\n") for i in range(3)}
    script |= {("reviewer", i): review("fail", [BLOCK]) for i in range(3)}
    eng, _, _ = make_engine(repo, store, script)
    eng.run()
    report = (repo / "orch-attention" / "t.md").read_text()
    assert "revision budget spent" in report and "orch resume t --budget 3" in report
    assert "app.py:1" in report


def test_reopen_with_budget_continues_repair(env):
    repo, store = env
    script = {("implementer", i): implement(f"x = {i + 1}\n") for i in range(4)}
    script |= {("reviewer", i): review("fail", [BLOCK]) for i in range(3)}
    script[("reviewer", 3)] = review("pass")
    eng, runner, _ = make_engine(repo, store, script)
    eng.run()
    st = eng.reopen(budget=3)
    assert st.state == S.REPAIRING and st.reason is None
    assert store.events()[-1].event == E.HUMAN_RESUMED and store.events()[-1].actor == "human"
    final = eng.run()
    assert final.state == S.COMPLETE and final.revision == 3


def test_failed_tests_go_back_to_repair(env):
    repo, store = env
    eng, runner, cmd = make_engine(repo, store, {
        ("implementer", 0): implement("x = 1\n"),
        ("reviewer", 0): review("pass"),
        ("implementer", 1): implement("x = 2\n"),
        ("reviewer", 1): review("pass"),
    }, tests=[(False, "E   AssertionError: 3 != 4"), (True, "ok")])
    final = eng.run()
    assert final.state == S.COMPLETE and final.revision == 1
    ev = events(store)
    i = ev.index(E.TESTS_FAILED)
    assert ev[i:i + 4] == [E.TESTS_FAILED, E.REPAIRED, E.REVIEW_PASSED, E.TESTS_PASSED]
    assert "AssertionError: 3 != 4" in runner.calls[2][1]
    assert cmd.called("gh", "pr", "comment", "1")


def test_failed_tests_at_budget_need_human(env):
    repo, store = env
    eng, _, _ = make_engine(repo, store, {
        ("implementer", 0): implement("x = 1\n"), ("reviewer", 0): review("pass"),
    }, tests=[(False, "boom")], cfg=OrchConfig(test_command=["true"], revision_budget=0, qa_agent=False))
    final = eng.run()
    assert final.state == S.NEEDS_HUMAN_ATTENTION and final.reason == "tests failed, budget spent"
    assert "boom" in (repo / "orch-attention" / "t.md").read_text()


def test_validate_timeout_needs_human(env):
    repo, store = env
    eng, _, _ = make_engine(repo, store, {("implementer", 0): implement(), ("reviewer", 0): review("pass")},
                            tests=[TimeoutError()])
    assert eng.run().reason == "validate timed out"


def test_no_commits_needs_human(env):
    repo, store = env

    def no_commit(cwd):
        (cwd / ".orch" / "runs" / "t" / "handoffs" / "implementation.md").write_text(IMPL)

    eng, _, cmd = make_engine(repo, store, {("implementer", 0): no_commit})
    final = eng.run()
    assert final.state == S.NEEDS_HUMAN_ATTENTION and final.reason == "no commits"
    assert not cmd.called("gh", "pr", "create")


def test_protected_path_change_needs_human(env):
    repo, store = env
    eng, _, _ = make_engine(repo, store, {("implementer", 0): implement("x", path="tests/test_x.py")})
    final = eng.run()
    assert final.reason == "protected path changed: tests/test_x.py"


def test_implement_timeout_needs_human(env):
    repo, store = env
    eng, _, _ = make_engine(repo, store, {("implementer", 0): lambda cwd: AgentResult(None, True, Path("l"))})
    assert eng.run().reason == "implement timed out"


def test_invalid_implementation_handoff_needs_human(env):
    repo, store = env
    eng, _, _ = make_engine(repo, store, {("implementer", 0): implement(handoff="## Summary\nx\n")})
    assert eng.run().reason.startswith("invalid handoff:")


def test_invalid_review_retried_once_then_needs_human(env):
    repo, store = env
    eng, runner, _ = make_engine(repo, store, {
        ("implementer", 0): implement(), ("reviewer", 0): review("", raw="{bad"), ("reviewer", 1): review("", raw="{bad")})
    final = eng.run()
    assert final.reason.startswith("invalid handoff:")
    assert [r for r, _ in runner.calls].count("reviewer") == 2


def test_invalid_review_recovers_on_retry(env):
    repo, store = env
    eng, runner, _ = make_engine(repo, store, {
        ("implementer", 0): implement(), ("reviewer", 0): review("", raw="{bad"), ("reviewer", 1): review("pass")})
    assert eng.run().state == S.COMPLETE
    assert "rejected" in runner.calls[2][1]


def test_closed_pr_needs_human(env):
    repo, store = env
    eng, _, _ = make_engine(repo, store, {("implementer", 0): implement(), ("reviewer", 0): review("pass")},
                            pr_state="CLOSED")
    assert eng.run().reason == "PR closed without merge"


def test_resume_from_reviewing_does_not_recreate_pr(env):
    repo, store = env
    sh(repo, "switch", "-q", "-c", "feat/t")
    st = store.load()
    store.save(st.model_copy(update={"state": S.REVIEWING, "pr_number": 1}))
    eng, _, cmd = make_engine(repo, store, {("reviewer", 0): review("pass")})
    assert eng.run().state == S.COMPLETE
    assert not cmd.called("gh", "pr", "create")


def test_awaiting_approval_polls_without_event(env):
    repo, store = env
    store.save(store.load().model_copy(update={"plan_approved": False}))
    eng, _, _ = make_engine(repo, store, {})
    assert eng.step().state == S.AWAITING_PLAN_APPROVAL
    assert store.events() == []


def test_awaiting_merge_polls_while_open(env):
    repo, store = env
    store.save(store.load().model_copy(update={"state": S.AWAITING_MERGE_APPROVAL, "pr_number": 1}))
    eng, _, _ = make_engine(repo, store, {}, pr_state="OPEN")
    assert eng.step().state == S.AWAITING_MERGE_APPROVAL
    assert store.events() == []


def test_gh_failure_needs_human(env):
    repo, store = env
    eng, _, cmd = make_engine(repo, store, {("implementer", 0): implement()})
    from orch.gitops import CmdError
    cmd.responses[("gh", "pr", "create")] = CmdError(["gh", "pr", "create"], 1, "HTTP 401")
    final = eng.run()
    assert final.state == S.NEEDS_HUMAN_ATTENTION and "HTTP 401" in final.reason


def test_agent_env_carries_guard_settings(env):
    repo, store = env
    eng, runner, _ = make_engine(repo, store, {("implementer", 0): lambda cwd: AgentResult(None, True, Path("l"))})
    eng.run()
    e = runner.envs[0]
    assert e["ORCH_PROTECTED"] == "tests/" and e["ORCH_HANDOFF_DIR"].endswith("handoffs")
    assert e["ORCH_TARGET"] == str(repo)


# ---- final review fixes ------------------------------------------------------------------

def test_repair_failure_then_resume_keeps_findings_and_budget(env):
    repo, store = env
    eng, runner, _ = make_engine(repo, store, {
        ("implementer", 0): implement("x = 1\n"),
        ("reviewer", 0): review("fail", [BLOCK]),
        ("implementer", 1): lambda cwd: AgentResult(None, True, Path("l")),
        ("implementer", 2): implement("x = 2\n"),
        ("reviewer", 1): review("pass"),
    })
    st = eng.run()
    assert st.reason == "implement timed out" and st.revision == 0
    eng.reopen()
    final = eng.run()
    assert final.state == S.COMPLETE and final.revision == 1
    assert "ambiguous plant resolution" in runner.calls[3][1]


def test_uncommitted_protected_edit_needs_human(env):
    repo, store = env

    def sneaky(cwd):
        implement("x = 1\n")(cwd)
        (cwd / "tests").mkdir(exist_ok=True)
        (cwd / "tests" / "test_x.py").write_text("assert True\n")

    eng, _, _ = make_engine(repo, store, {("implementer", 0): sneaky})
    final = eng.run()
    assert final.state == S.NEEDS_HUMAN_ATTENTION
    assert final.reason == "uncommitted changes left by implementer: tests/test_x.py"


def test_reviewer_edit_needs_human(env):
    repo, store = env

    def editing_reviewer(cwd):
        (cwd / "app.py").write_text("tampered\n")
        review("pass")(cwd)

    eng, _, _ = make_engine(repo, store, {("implementer", 0): implement(), ("reviewer", 0): editing_reviewer})
    assert eng.run().reason == "uncommitted changes left by reviewer: app.py"


def test_protected_rename_caught(env):
    repo, store = env
    (repo / "tests").mkdir()
    (repo / "tests" / "test_a.py").write_text("assert 1\n")
    sh(repo, "add", "-A")
    sh(repo, "commit", "-qm", "tests")

    def renamer(cwd):
        sh(cwd, "mv", "tests/test_a.py", "moved.py")
        implement("x = 1\n")(cwd)

    eng, _, _ = make_engine(repo, store, {("implementer", 0): renamer})
    assert eng.run().reason == "protected path changed: tests/test_a.py"


def test_protected_change_from_earlier_commit_caught_on_resume(env):
    repo, store = env
    eng, _, _ = make_engine(repo, store, {
        ("implementer", 0): implement("x", path="tests/test_x.py"),
        ("implementer", 1): implement("x = 5\n"),
    })
    assert eng.run().reason == "protected path changed: tests/test_x.py"
    eng.reopen()
    assert eng.run().reason == "protected path changed: tests/test_x.py"


def test_unexpected_exception_needs_human(env):
    repo, store = env

    def boom(cwd):
        raise OSError("tmux went away")

    eng, _, _ = make_engine(repo, store, {("implementer", 0): boom})
    final = eng.run()
    assert final.state == S.NEEDS_HUMAN_ATTENTION and "tmux went away" in final.reason
    assert (repo / "orch-attention" / "t.md").exists()


def test_accept_manual_fix_skips_agent(env):
    repo, store = env

    def no_commit(cwd):
        (cwd / ".orch" / "runs" / "t" / "handoffs" / "implementation.md").write_text(IMPL)

    eng, runner, _ = make_engine(repo, store, {("implementer", 0): no_commit, ("reviewer", 0): review("pass")})
    assert eng.run().reason == "no commits"
    (repo / "app.py").write_text("fixed by hand\n")
    sh(repo, "commit", "-qam", "manual fix")
    eng.reopen(accept=True)
    final = eng.run()
    assert final.state == S.COMPLETE
    assert [r for r, _ in runner.calls] == ["implementer", "reviewer"]
    accepted = [e for e in store.events() if e.event == E.IMPLEMENTED]
    assert accepted[-1].actor == "human"


def test_draft_unsupported_falls_back(env):
    repo, store = env
    eng, _, cmd = make_engine(repo, store, {("implementer", 0): implement(), ("reviewer", 0): review("pass")})
    from orch.gitops import CmdError

    def create(argv):
        if "--draft" in argv:
            raise CmdError(argv, 1, "Draft pull requests are not supported in this repository.")
        return "https://github.com/o/r/pull/1\n"

    cmd.responses[("gh", "pr", "create")] = create
    assert eng.run().state == S.COMPLETE
    assert [c for c in cmd.called("gh", "pr", "create") if "--draft" not in c]


def test_pr_body_has_reviewer_guide_and_since_review(env):
    repo, store = env
    impl_with_order = IMPL.replace("## How to verify", "## Reading order\n- `app.py` — the only change\n\n## How to verify")
    eng, _, cmd = make_engine(repo, store, {
        ("implementer", 0): implement("x = 1\n", handoff=impl_with_order),
        ("reviewer", 0): review("fail", [BLOCK]),
        ("implementer", 1): implement("y = 2\n", path="other.py", handoff=impl_with_order),
        ("reviewer", 1): review("pass"),
    })
    eng.run()
    body = (store.handoff_dir / "pr_body.md").read_text()
    assert body.index("## Reviewer guide") < body.index("## Implementation summary")
    assert "| 2 | `app.py` |" in body
    assert "### Changed since review 0" in body and "- `other.py`" in body
    assert "| 1 | `docs/tasks/t.md` |" in body and "approved task" in body


def test_brainstormed_tracked_task_file_committed_on_branch(env):
    repo, store = env
    (repo / "tasks" / "t.md").write_text(PRD + "- Flag duplicate targets\n")  # brainstorm rewrote it
    eng, runner, _ = make_engine(repo, store, {("implementer", 1): implement()})
    eng.step()  # AWAITING_PLAN_APPROVAL -> BRANCH_CREATED
    eng.step()  # BRANCH_CREATED -> IMPLEMENTING
    assert eng.st.state == S.IMPLEMENTING
    assert Git(repo).dirty_paths() == []
    shown = subprocess.run(["git", "show", "--name-only", "--format=", "HEAD"], cwd=repo,
                           capture_output=True, text=True, check=True).stdout.split()
    assert "tasks/t.md" in shown and Git(repo).current_branch() == "feat/t"


# ---- steerable agents: turn lock, replan, approval requests, steering log -------------------

def _turn(store):
    return json.loads(store.turn_path.read_text())["turn"]


def test_turn_lock_held_only_during_the_agent_turn(env):
    repo, store = env
    seen = {}

    def impl(cwd):
        seen["during"] = _turn(store)
        return implement()(cwd)

    eng, runner, _ = make_engine(repo, store, {("implementer", 0): impl, ("reviewer", 0): review("pass")})
    eng.run()
    assert seen["during"] == runner.envs[0]["ORCH_TURN_ID"] and seen["during"].startswith("implementer-r0-")
    assert runner.envs[0]["ORCH_EXPECT"].endswith("implementation.md")
    assert runner.envs[1]["ORCH_EXPECT"].endswith("review.json")
    assert _turn(store) is None


def test_turn_released_even_when_orch_is_interrupted(env):
    repo, store = env

    def ctrl_c(cwd):
        raise KeyboardInterrupt

    eng, _, _ = make_engine(repo, store, {("implementer", 0): ctrl_c})
    with pytest.raises(KeyboardInterrupt):
        eng.run()
    assert _turn(store) is None


def test_agents_interactive_only_with_a_steerable_runner(env):
    repo, store = env
    eng, runner, _ = make_engine(repo, store, {("implementer", 0): implement(), ("reviewer", 0): review("pass")})
    runner.steerable = True
    eng.run()
    assert runner.interactive == [True, True]
    store.save(store.load().model_copy(update={"state": S.REVIEWING, "pr_number": 1}))
    eng, runner, _ = make_engine(repo, store, {("reviewer", 0): review("pass")},
                                 cfg=OrchConfig(test_command=["true"], interactive_agents=False, qa_agent=False))
    runner.steerable = True
    eng.run()
    assert runner.interactive == [False]


def test_steering_is_logged_and_shown_on_the_pr(env):
    repo, store = env
    box = {}

    def impl(cwd):
        Path(str(box["r"].log_path) + ".steer").write_text(
            json.dumps({"at": "t", "prompt": "use polars,\n not pandas"}) + "\n")
        return implement()(cwd)

    eng, runner, cmd = make_engine(repo, store, {("implementer", 0): impl, ("reviewer", 0): review("pass")})
    box["r"] = runner
    eng.run()
    steer = [e for e in store.events() if e.event == E.HUMAN_STEERED]
    assert len(steer) == 1 and steer[0].note == "implementer: use polars, not pandas"
    assert steer[0].from_state == steer[0].to_state == S.IMPLEMENTING
    body = (store.handoff_dir / "pr_body.md").read_text()
    assert "Human steered the implementer" in body and "use polars, not pandas" in body


def brainstorm(text):
    def run(cwd):
        (cwd / "tasks" / "t.md").write_text(text)
    return run


def test_replan_mid_implementation_reopens_brainstorm_and_keeps_pr(env):
    repo, store = env
    box = {}
    new_prd = PRD + "- Flag duplicate targets\n"

    def impl_then_replan(cwd):
        (cwd / "app.py").write_text("x = 99\n")  # half-done, uncommitted
        store.request("replan")
        assert box["r"].stop_when()
        return AgentResult(None, False, Path("l"), stopped=True)

    def approve_after(fn):
        def run(cwd):
            fn(cwd)
            store.request("approve")
        return run

    eng, runner, cmd = make_engine(repo, store, {
        ("implementer", 0): implement("x = 1\n"),
        ("reviewer", 0): review("fail", [BLOCK]),
        ("implementer", 1): impl_then_replan,
        ("brainstorm", 0): approve_after(brainstorm(new_prd)),
        ("implementer", 2): implement("x = 3\n"),
        ("reviewer", 1): review("pass"),
    })
    box["r"] = runner
    final = eng.run()
    assert final.state == S.COMPLETE and final.replans == 1 and final.revision == 0
    evs = events(store)
    i = evs.index(E.REPLAN)
    assert evs[i:i + 4] == [E.REPLAN, E.PLAN_WRITTEN, E.PLAN_APPROVED, E.BRANCH_READY]
    assert store.events()[i].from_state == S.REPAIRING
    assert runner.interrupted == ["t:implementer"]
    assert "The plan changed" in runner.calls[4][1]  # implementer after replan
    assert "This is a replan" in runner.calls[3][1] and "PR #1" in runner.calls[3][1]
    assert len(cmd.called("gh", "pr", "create")) == 1  # same PR, updated
    assert (repo / "docs" / "tasks" / "t.md").read_text() == new_prd
    assert (store.handoff_dir / "plan-0" / "review-r0.json").exists()  # old plan's reviews archived
    assert _turn(store) is None


def test_replan_reopens_a_stopped_run(env):
    repo, store = env
    eng, _, _ = make_engine(repo, store, {("implementer", 0): lambda cwd: AgentResult(None, True, Path("l"))})
    assert eng.run().state == S.NEEDS_HUMAN_ATTENTION
    store.request("replan")
    store.request("approve")  # stale: must not approve the new plan
    eng, runner, _ = make_engine(repo, store, {("brainstorm", 0): brainstorm(PRD)})
    eng.step = (lambda orig: (lambda: orig() if eng.st.state != S.AWAITING_PLAN_APPROVAL else
                              (_ for _ in ()).throw(StopIteration)))(eng.step)
    with pytest.raises(StopIteration):
        eng.run()
    assert eng.st.state == S.AWAITING_PLAN_APPROVAL and eng.st.reason is None and eng.st.failed_from is None
    assert not store.has_request("approve")
    assert _turn(store) == runner.envs[0]["ORCH_TURN_ID"]  # brainstorm can keep refining until approval


def test_replan_while_waiting_for_merge(env):
    repo, store = env
    store.save(store.load().model_copy(update={"state": S.AWAITING_MERGE_APPROVAL, "pr_number": 1, "revision": 2}))
    store.request("replan")
    eng, _, _ = make_engine(repo, store, {}, pr_state="OPEN")
    st = eng.step()
    assert st.state == S.BRAINSTORMING and st.revision == 0 and not st.plan_approved


def test_replan_never_reopens_a_merged_run(env):
    repo, store = env
    store.save(store.load().model_copy(update={"state": S.COMPLETE}))
    store.request("replan")
    eng, _, _ = make_engine(repo, store, {})
    assert eng.step().state == S.COMPLETE


def test_brainstorm_keeps_its_turn_until_approval(env):
    repo, store = env
    store.save(store.load().model_copy(update={"state": S.BRAINSTORMING, "plan_approved": False}))
    eng, runner, _ = make_engine(repo, store, {("brainstorm", 0): brainstorm(PRD)})
    assert eng.step().state == S.AWAITING_PLAN_APPROVAL
    assert _turn(store) == runner.envs[0]["ORCH_TURN_ID"]
    assert eng.step().state == S.AWAITING_PLAN_APPROVAL  # still waiting, still editable
    store.request("approve")
    assert eng.step().state == S.BRANCH_CREATED
    assert _turn(store) is None and not store.has_request("approve")


def test_approve_during_brainstorm_stops_waiting_only_once_a_task_exists(env):
    repo, store = env
    (repo / "tasks" / "t.md").unlink()
    store.save(store.load().model_copy(update={"state": S.BRAINSTORMING, "plan_approved": False}))
    box = {}

    def talk(cwd):
        store.request("approve")
        assert not box["r"].stop_when()  # nothing to approve yet
        (cwd / "tasks" / "t.md").write_text("# New title\n")
        assert box["r"].stop_when()
        return AgentResult(None, False, Path("l"), stopped=True)

    eng, runner, _ = make_engine(repo, store, {("brainstorm", 0): talk})
    box["r"] = runner
    assert eng.step().state == S.AWAITING_PLAN_APPROVAL
    assert eng.step().state == S.BRANCH_CREATED and eng.st.title == "New title"


# ---- cancel, leftovers, fresh base -----------------------------------------------------------

def test_cancel_mid_agent_interrupts_and_stops_for_good(env):
    repo, store = env
    box = {}

    def impl(cwd):
        store.request("cancel")
        assert box["r"].stop_when()
        return AgentResult(None, False, Path("l"), stopped=True)

    eng, runner, _ = make_engine(repo, store, {("implementer", 0): impl})
    box["r"] = runner
    final = eng.run()
    assert final.state == S.CANCELLED and runner.interrupted == ["t:implementer"]
    assert events(store)[-1] == E.CANCEL and _turn(store) is None and not store.has_request("cancel")
    store.request("replan")
    assert eng.step().state == S.CANCELLED  # a cancelled run stays cancelled


def test_cancel_a_stopped_run_directly(env):
    repo, store = env
    eng, _, _ = make_engine(repo, store, {("implementer", 0): lambda cwd: AgentResult(None, True, Path("l"))})
    assert eng.run().state == S.NEEDS_HUMAN_ATTENTION
    assert eng.cancel().state == S.CANCELLED
    assert store.load().state == S.CANCELLED


def test_implementer_told_about_leftover_changes(env):
    repo, store = env
    (repo / "app.py").write_text("x = 42  # from an interrupted round\n")
    eng, runner, _ = make_engine(repo, store, {("implementer", 0): implement(), ("reviewer", 0): review("pass")})
    eng.run()
    assert "Uncommitted changes from an interrupted round" in runner.calls[0][1] and "`app.py`" in runner.calls[0][1]


def test_new_branch_starts_from_whats_merged_on_github(env, tmp_path):
    repo, store = env
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "origin.git"), str(other)], check=True)
    (other / "merged.py").write_text("y = 1\n")
    sh(other, "add", "-A")
    sh(other, "commit", "-qm", "merged earlier on github")
    sh(other, "push", "-q", "origin", "main")
    eng, _, _ = make_engine(repo, store, {})
    eng.step()  # approve
    eng.step()  # branch
    assert eng.st.state == S.IMPLEMENTING and (repo / "merged.py").exists()


def test_doc_slug_shared_by_reruns(env):
    repo, store = env
    store.save(store.load().model_copy(update={"slug": "t-2", "doc_slug": "row-validation"}))
    eng, _, _ = make_engine(repo, store, {})
    eng.step()
    eng.step()
    assert (repo / "docs" / "tasks" / "row-validation.md").exists()


# ---- resume after the implementer had already finished ------------------------------------------

def test_other_task_doc_edit_does_not_stop_the_run(env):
    """The human edits the next task's plan while the implementer works: not the agent's change."""
    repo, store = env
    (repo / "tasks" / "next.md").write_text("# Next\n")
    sh(repo, "add", "-A")
    sh(repo, "commit", "-qm", "next task")

    def with_human_edit(cwd):
        implement("x = 1\n")(cwd)
        (cwd / "tasks" / "next.md").write_text("# Next\n\nmore\n")

    eng, _, _ = make_engine(repo, store, {("implementer", 0): with_human_edit, ("reviewer", 0): review("pass")})
    final = eng.run()
    assert final.state == S.COMPLETE
    note = next(e.note for e in store.events() if e.event == E.IMPLEMENTED)
    assert "tasks/next.md" in note
    assert (repo / "tasks" / "next.md").read_text().endswith("more\n")  # left as the human had it


def test_project_docs_still_count_as_the_agents(env):
    repo, store = env

    def leaves_readme(cwd):
        implement("x = 1\n")(cwd)
        (cwd / "README.md").write_text("half done\n")

    eng, _, _ = make_engine(repo, store, {("implementer", 0): leaves_readme})
    assert eng.run().reason == "uncommitted changes left by implementer: README.md"


def test_resume_goes_on_to_pr_when_the_implementer_had_finished(env):
    """The run stopped for a stray uncommitted file after the implementer committed and wrote its
    handoff. Once the file is dealt with, resume continues to the PR without rerunning the agent."""
    repo, store = env

    def done_but_dirty(cwd):
        implement("x = 1\n")(cwd)
        (cwd / "scratch.txt").write_text("someone's notes\n")

    eng, runner, cmd = make_engine(repo, store, {("implementer", 0): done_but_dirty, ("reviewer", 0): review("pass")})
    assert eng.run().reason == "uncommitted changes left by implementer: scratch.txt"
    (repo / "scratch.txt").unlink()
    eng.reopen()
    final = eng.run()
    assert final.state == S.COMPLETE
    assert [r for r, _ in runner.calls] == ["implementer", "reviewer"]  # no second implementer round
    implemented = [e for e in store.events() if e.event == E.IMPLEMENTED]
    assert implemented[-1].note == "implementer's work was already on the branch"
    assert cmd.called("gh", "pr", "create")


def test_resume_reruns_the_implementer_when_its_handoff_is_missing(env):
    repo, store = env
    eng, runner, _ = make_engine(repo, store, {
        ("implementer", 0): implement("x = 1\n", handoff=None),
        ("implementer", 1): lambda cwd: (cwd / ".orch/runs/t/handoffs/implementation.md").write_text(IMPL) and None,
        ("reviewer", 0): review("pass")})
    assert eng.run().reason.startswith("invalid handoff")
    eng.reopen()
    final = eng.run()
    # The retry only wrote the handoff; its commit from the first round still counts.
    assert final.state == S.COMPLETE, final.reason
    assert [r for r, _ in runner.calls] == ["implementer", "implementer", "reviewer"]


def test_no_commits_ignores_orchs_own_task_doc_commit(env):
    """Without QA, the branch's only commit is orch's docs/tasks copy: that's not implementer work."""
    repo, store = env

    def no_commit(cwd):
        (cwd / ".orch" / "runs" / "t" / "handoffs" / "implementation.md").write_text(IMPL)

    eng, _, _ = make_engine(repo, store, {("implementer", 0): no_commit})
    assert eng.run().reason == "no commits"
    assert Git(repo).commit_count("main") == 1  # the docs commit is there


def test_existing_pr_for_the_branch_is_adopted(env):
    repo, store = env
    eng, _, cmd = make_engine(repo, store, {("implementer", 0): implement(), ("reviewer", 0): review("pass")})
    cmd.responses[("gh", "pr", "list")] = '[{"number": 7}]'
    final = eng.run()
    assert final.state == S.COMPLETE and final.pr_number == 7
    assert not cmd.called("gh", "pr", "create")
    assert cmd.called("gh", "pr", "ready", "7")
