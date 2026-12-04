"""The QA stage: a QA agent writes tests from the approved plan, the brainstorm agent approves them,
the implementer can't change them; and each agent role keeps its own Claude session across rounds."""

import json
from pathlib import Path

from fakes import FakeRunner  # noqa: F401  (used through make_engine)
from orch.config import OrchConfig
from orch.engine import Engine
from orch.gitops import Git, GitHub
from orch.guard import decide
from orch.handoffs import parse_test_files
from orch.runners import Session, _prepare, build_claude_cmd
from orch.states import Event as E, State as S
from test_engine import BLOCK, env, events, implement, make_engine, review  # noqa: F401

TESTS_MD = ("## Summary\nTests for row validation.\n\n## Test files\n- `tests/test_rows.py` — every criterion\n\n"
            "## Criteria coverage\n- Reject ambiguous plants: test_rejects_ambiguous\n\n"
            "## Interface\n`validate(rows) -> list[str]`\n")
QA_CFG = OrchConfig(test_command=["true"])


def hd(cwd: Path) -> Path:
    return cwd / ".orch" / "runs" / "t" / "handoffs"


def write_tests(body="def test_rejects_ambiguous():\n    assert False\n", path="tests/test_rows.py",
                handoff=TESTS_MD):
    return implement(body, path=path, handoff=None) if handoff is None else _with_handoff(body, path, handoff)


def _with_handoff(body, path, handoff):
    commit = implement(body, path=path, handoff=None)

    def fn(cwd: Path):
        commit(cwd)
        (hd(cwd) / "tests.md").write_text(handoff)
    return fn


def test_review(verdict, findings=None, notes=""):
    def fn(cwd: Path):
        (hd(cwd) / "test-review.json").write_text(json.dumps(
            {"verdict": verdict, "findings": findings or [], "notes": notes}))
    return fn


test_review.__test__ = False  # a helper, not a test

REJECT = [{"file": "tests/test_rows.py", "summary": "doesn't check the error message", "criterion": "Reject ambiguous plants"}]


def qa_engine(store_env, script, tests=None, has_session=lambda sid: False, cfg=QA_CFG):
    repo, store = store_env
    eng, runner, cmd = make_engine(repo, store, script, tests=tests or [(False, "1 failed"), (True, "ok")], cfg=cfg)
    eng.has_session = has_session
    return eng, runner, cmd


def test_qa_writes_tests_brainstorm_approves_then_implementer(env):
    repo, store = env
    eng, runner, cmd = qa_engine(env, {
        ("qa", 0): write_tests(),
        ("test_review", 0): test_review("approve", notes="covers everything"),
        ("implementer", 0): implement("x = 1\n"),
        ("reviewer", 0): review("pass"),
    })
    final = eng.run()
    assert final.state == S.COMPLETE, final.reason
    assert events(store) == [E.PLAN_APPROVED, E.WRITE_TESTS, E.TESTS_WRITTEN, E.TESTS_APPROVED, E.IMPLEMENTED,
                             E.PR_OPENED, E.REVIEW_PASSED, E.TESTS_PASSED, E.MERGED]
    assert [r for r, _ in runner.calls] == ["qa", "test_review", "implementer", "reviewer"]
    written = next(e for e in store.events() if e.event == E.TESTS_WRITTEN)
    assert written.actor == "qa" and "fail, as expected" in written.note
    # the test review runs in the brainstorm agent's conversation and pane
    tr = runner.calls.index(next(c for c in runner.calls if c[0] == "test_review"))
    assert runner.envs[tr]["ORCH_PANE"] == "brainstorm"
    assert runner.sessions[tr].id == final.sessions["brainstorm"]
    assert "1 failed" in runner.calls[tr][1]  # orch's test run after QA is in the review prompt
    # the implementer is told about the tests and the interface QA chose
    assert "validate(rows) -> list[str]" in runner.calls[2][1]
    assert "QA agent" in runner.calls[3][1]
    assert final.tests_head
    body = (hd(repo) / "pr_body.md").read_text()
    assert "## Acceptance tests" in body and "test_rejects_ambiguous" in body
    assert "`tests/test_rows.py`" in body.split("## Implementation summary")[0]  # in the reviewer guide


def test_rejected_tests_go_back_to_qa_with_feedback_in_the_same_session(env):
    repo, store = env
    eng, runner, cmd = qa_engine(env, {
        ("qa", 0): write_tests(),
        ("test_review", 0): test_review("reject", REJECT),
        ("qa", 1): write_tests("def test_rejects_ambiguous():\n    assert 'ambiguous' == ''\n"),
        ("test_review", 1): test_review("approve"),
        ("implementer", 0): implement("x = 1\n"),
        ("reviewer", 0): review("pass"),
    }, has_session=lambda sid: True)
    final = eng.run()
    assert final.state == S.COMPLETE, final.reason
    assert final.test_revision == 1
    assert E.TESTS_REJECTED in events(store)
    qa_calls = [i for i, (r, _) in enumerate(runner.calls) if r == "qa"]
    second = runner.calls[qa_calls[1]][1]
    assert "doesn't check the error message" in second and "Rework (round 1)" in second
    assert runner.sessions[qa_calls[0]] == Session(final.sessions["qa"], resume=False)
    assert runner.sessions[qa_calls[1]] == Session(final.sessions["qa"], resume=True)
    assert "resumed" in runner.envs[qa_calls[1]]["ORCH_LABEL"]
    fb = hd(repo) / "feedback" / "qa-r1.md"
    assert "doesn't check the error message" in fb.read_text()
    assert str(fb) in second
    body = (hd(repo) / "pr_body.md").read_text()
    assert "Tests sent back to QA" in body


def test_missing_session_starts_a_fresh_one(env):
    repo, store = env
    eng, runner, cmd = qa_engine(env, {
        ("qa", 0): write_tests(),
        ("test_review", 0): test_review("reject", REJECT),
        ("qa", 1): write_tests("def test_rejects_ambiguous():\n    assert 1 == 2\n"),
        ("test_review", 1): test_review("approve"),
        ("implementer", 0): implement("x = 1\n"),
        ("reviewer", 0): review("pass"),
    }, has_session=lambda sid: False)
    final = eng.run()
    assert final.state == S.COMPLETE
    qa = [s for (r, _), s in zip(runner.calls, runner.sessions) if r == "qa"]
    assert not qa[1].resume and qa[1].id != qa[0].id  # Claude lost it: new session, feedback still in the prompt


def test_test_review_rounds_spent_needs_human_then_resume_gives_one_more(env):
    repo, store = env
    script = {("qa", i): write_tests(f"def test_x():\n    assert {i} == -1\n") for i in range(4)}
    script |= {("test_review", i): test_review("reject", REJECT) for i in range(3)}
    script[("test_review", 3)] = test_review("approve")
    script |= {("implementer", 0): implement("x = 1\n"), ("reviewer", 0): review("pass")}
    eng, runner, cmd = qa_engine(env, script)
    final = eng.run()
    assert final.state == S.NEEDS_HUMAN_ATTENTION
    assert final.reason == "test review rounds spent" and final.failed_from == S.REVIEWING_TESTS
    assert [r for r, _ in runner.calls].count("qa") == 3  # first write + 2 rewrites
    report = (repo / "orch-attention" / "t.md").read_text()
    assert "Give QA one more round" in report and "--accept" in report
    eng.reopen()
    assert eng.st.state == S.WRITING_TESTS and eng.test_budget == 3
    assert "doesn't check the error message" in eng.st.test_feedback
    assert eng.run().state == S.COMPLETE


def test_accepting_hand_written_tests_skips_review(env):
    repo, store = env
    eng, runner, cmd = qa_engine(env, {("qa", 0): lambda cwd: None,  # QA wrote nothing
                                       ("implementer", 0): implement("x = 1\n"),
                                       ("reviewer", 0): review("pass")}, tests=[(True, "ok")])
    assert eng.run().state == S.NEEDS_HUMAN_ATTENTION
    implement("def test_mine():\n    pass\n", path="tests/test_mine.py", handoff=None)(repo)
    eng.reopen(accept=True)
    assert eng.st.state == S.REVIEWING_TESTS
    final = eng.run()
    assert final.state == S.COMPLETE, final.reason
    assert "test_review" not in [r for r, _ in runner.calls]
    assert any(e.event == E.TESTS_APPROVED and e.actor == "human" for e in store.events())


def test_qa_may_not_change_source(env):
    repo, store = env
    eng, runner, cmd = qa_engine(env, {("qa", 0): _with_handoff("x = 9\n", "app.py", TESTS_MD)})
    final = eng.run()
    assert final.state == S.NEEDS_HUMAN_ATTENTION
    assert final.reason == "QA changed a non-test file: app.py"


def test_qa_must_commit_tests(env):
    repo, store = env
    eng, runner, cmd = qa_engine(env, {("qa", 0): lambda cwd: (hd(cwd) / "tests.md").write_text(TESTS_MD) and None})
    final = eng.run()
    assert final.state == S.NEEDS_HUMAN_ATTENTION and final.reason == "no tests committed"


def test_qa_with_no_tests_collected_is_reported_to_the_reviewer(env):
    repo, store = env
    eng, runner, cmd = qa_engine(env, {
        ("qa", 0): write_tests(),
        ("test_review", 0): test_review("reject", REJECT),
        ("qa", 1): write_tests("def test_y():\n    assert 0\n"),
        ("test_review", 1): test_review("approve"),
        ("implementer", 0): implement("x = 1\n"),
        ("reviewer", 0): review("pass"),
    }, tests=[(False, "no tests ran in 0.01s"), (False, "1 failed"), (True, "ok")])
    final = eng.run()
    assert final.state == S.COMPLETE
    written = [e.note for e in store.events() if e.event == E.TESTS_WRITTEN]
    assert written == ["no tests collected", "tests fail, as expected before implementation"]


def test_implementer_cannot_change_approved_tests(env):
    repo, store = env
    eng, runner, cmd = qa_engine(env, {
        ("qa", 0): write_tests(),
        ("test_review", 0): test_review("approve"),
        ("implementer", 0): implement("def test_rejects_ambiguous():\n    pass\n", path="tests/test_rows.py"),
    })
    final = eng.run()
    assert final.state == S.NEEDS_HUMAN_ATTENTION
    assert final.reason == "protected path changed: tests/test_rows.py"


def test_implementer_and_reviewer_resume_their_own_sessions(env):
    repo, store = env
    eng, runner, cmd = qa_engine(env, {
        ("qa", 0): write_tests(),
        ("test_review", 0): test_review("approve"),
        ("implementer", 0): implement("x = 1\n"),
        ("reviewer", 0): review("fail", [BLOCK]),
        ("implementer", 1): implement("x = 2\n"),
        ("reviewer", 1): review("pass"),
    }, has_session=lambda sid: True)
    final = eng.run()
    assert final.state == S.COMPLETE
    by_role = {}
    for (role, _), s in zip(runner.calls, runner.sessions):
        by_role.setdefault(role, []).append(s)
    assert by_role["implementer"] == [Session(final.sessions["implementer"]), Session(final.sessions["implementer"], True)]
    assert by_role["reviewer"] == [Session(final.sessions["reviewer"]), Session(final.sessions["reviewer"], True)]
    assert final.sessions["reviewer"] != final.sessions["implementer"]  # the reviewer stays independent
    assert "ambiguous plant resolution" in (hd(repo) / "feedback" / "implementer-r1.md").read_text()


def test_replan_resets_the_test_stage(env):
    repo, store = env
    eng, runner, cmd = qa_engine(env, {("qa", 0): write_tests(), ("test_review", 0): test_review("reject", REJECT)})
    eng.step(), eng.step(), eng.step(), eng.step()  # approve, branch, write tests, review (rejected)
    assert eng.st.state == S.WRITING_TESTS and eng.st.test_feedback
    store.request("replan")
    eng.step()
    assert eng.st.state == S.BRAINSTORMING
    assert eng.st.test_revision == 0 and eng.st.test_feedback is None and eng.st.tests_head is None
    assert (hd(repo) / "plan-0" / "test-review-r0.json").exists()


def test_no_tests_collected_without_qa_passes_with_a_note(env):
    repo, store = env
    eng, runner, cmd = make_engine(repo, store, {("implementer", 0): implement("x = 1\n"),
                                                 ("reviewer", 0): review("pass")},
                                   tests=[(False, "collected 0 items\n\nno tests ran in 0.00s")])
    final = eng.run()
    assert final.state == S.COMPLETE
    assert any(e.event == E.TESTS_PASSED and e.note == "no tests collected" for e in store.events())
    assert cmd.called("gh", "pr", "comment")
    assert cmd.called("gh", "pr", "ready", "1")


def test_parse_test_files():
    assert parse_test_files(TESTS_MD) == [("tests/test_rows.py", "every criterion")]


# ---- guard and runner ------------------------------------------------------------------


def _write(path, cwd):
    return {"tool_name": "Write", "tool_input": {"file_path": str(path)}, "cwd": str(cwd)}


def _bash(cmd, cwd):
    return {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(cwd)}


def test_guard_qa_writes_only_tests_and_may_commit(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_TARGET", str(tmp_path))
    h = tmp_path / ".orch" / "runs" / "t" / "handoffs"
    h.mkdir(parents=True)
    prot = ["tests/", "testdata/"]
    assert decide("qa", _write(tmp_path / "tests" / "test_a.py", tmp_path), h, prot).allow
    assert decide("qa", _write(h / "tests.md", tmp_path), h, prot).allow
    assert not decide("qa", _write(tmp_path / "app.py", tmp_path), h, prot).allow
    assert decide("qa", _bash("git commit -m tests", tmp_path), h, prot).allow
    assert not decide("qa", _bash("git push", tmp_path), h, prot).allow
    assert not decide("qa", _bash("gh pr create --fill", tmp_path), h, prot).allow


def test_guard_test_review_is_read_only(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_TARGET", str(tmp_path))
    monkeypatch.setenv("ORCH_TASK_PATH", str(tmp_path / "tasks" / "t.md"))
    h = tmp_path / ".orch" / "runs" / "t" / "handoffs"
    h.mkdir(parents=True)
    assert decide("test_review", _write(h / "test-review.json", tmp_path), h, ["tests/"]).allow
    assert not decide("test_review", _write(tmp_path / "tests" / "test_a.py", tmp_path), h, ["tests/"]).allow
    assert not decide("test_review", _write(tmp_path / "tasks" / "t.md", tmp_path), h, ["tests/"]).allow
    assert not decide("test_review", _bash("git commit -m x", tmp_path), h, ["tests/"]).allow
    assert decide("test_review", _bash("uv run pytest -q", tmp_path), h, ["tests/"]).allow


def test_resumed_session_gets_the_round_as_a_user_message(tmp_path):
    fresh = build_claude_cmd("qa", tmp_path / "p.md", tmp_path / "s.json", True, Session("abc"))
    assert ["--session-id", "abc"] == fresh[fresh.index("--session-id"):fresh.index("--session-id") + 2]
    assert "--append-system-prompt" in fresh
    resumed = build_claude_cmd("qa", tmp_path / "p.md", tmp_path / "s.json", True, Session("abc", True))
    assert "--resume" in resumed and "--append-system-prompt" not in resumed
    headless = build_claude_cmd("qa", tmp_path / "p.md", tmp_path / "s.json", False, Session("abc", True))
    assert ["--resume", "abc"] == headless[headless.index("--resume"):headless.index("--resume") + 2]
    pf, _ = _prepare("qa", "Fix the tests.", tmp_path / "logs" / "x.log", True, Session("abc", True))
    text = pf.read_text()
    assert text.startswith("[orch] New round") and text.endswith("Fix the tests.")
