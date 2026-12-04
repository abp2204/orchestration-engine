"""The engine: one handler per state. Only the engine moves the state, and only on evidence
(exit codes, commits, validated handoff files, test results, PR state)."""

import json
import re
import shutil
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from orch.attention import render_attention
from orch.config import OrchConfig
from orch.gitops import CmdError, Git, GitHub
from orch.guard import is_protected
from orch.handoffs import (HandoffError, ReviewHandoff, TestReviewHandoff, load_implementation, load_review,
                           load_test_review, load_tests_handoff, parse_reading_order, parse_test_files)
from orch.pr_body import acceptance_from_prd, render_pr_body, render_reviewer_guide
from orch.roles import brainstorm_prompt, implementer_prompt, qa_prompt, reviewer_prompt, test_review_prompt
from orch.runners import AgentResult, AgentRunner, Session, session_exists
from orch.states import TERMINAL, Event, State, next_state
from orch.store import Actor, EventRecord, RunState, RunStore, all_runs

Outcome = tuple[Event, Actor, str] | None
RunTests = Callable[[list[str], Path, int | None], tuple[bool, str]]


def default_run_tests(cmd: list[str], cwd: Path, timeout_s: int | None) -> tuple[bool, str]:
    try:
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout_s)
    except subprocess.TimeoutExpired as e:
        raise TimeoutError(str(e)) from e
    return r.returncode == 0, (r.stdout or "") + (r.stderr or "")


def _tail(text: str, n: int = 40) -> str:
    return "\n".join(text.strip().splitlines()[-n:])


_NO_TESTS = re.compile(r"\bno tests ran\b|\bcollected 0 items\b|\bno tests collected\b", re.IGNORECASE)


def no_tests_collected(output: str) -> bool:
    """pytest's 'no tests ran' (exit code 5): the command worked but found nothing to run."""
    return bool(_NO_TESTS.search(output))


PROJECT_DOCS = {"readme.md", "agents.md", "claude.md", "changelog.md", "contributing.md"}


def other_task_docs(target: Path, st: RunState, paths: list[str]) -> list[str]:
    """Of `paths`, the markdown files that belong to other tasks, not this run: a task file next to
    this run's task file, another run's task file, or another task's docs/tasks/ copy. People edit
    the next task's plan while a run works; that edit is not the agent's and must not stop the run.
    Project docs (README.md, AGENTS.md, ...) still count as in scope."""
    mine = {st.task_path, f"docs/tasks/{st.doc_slug or st.slug}.md"}
    task_dir = Path(st.task_path).parent
    others = set()
    for store in all_runs(target):
        try:
            others.add(store.load().task_path)
        except Exception:  # a broken state file elsewhere never stops this run
            continue
    out = []
    for path in paths:
        rel = Path(path)
        if rel.suffix.lower() != ".md" or path in mine or rel.name.lower() in PROJECT_DOCS:
            continue
        if path in others or rel.parent == task_dir or path.startswith("docs/tasks/"):
            out.append(path)
    return out


class Engine:
    def __init__(self, target: Path, store: RunStore, cfg: OrchConfig, runner: AgentRunner, git: Git, gh: GitHub,
                 run_tests: RunTests = default_run_tests, sleep: Callable[[float], None] = time.sleep,
                 on_change: Callable[[RunState], None] = lambda s: None,
                 has_session: Callable[[str], bool] = session_exists):
        self.target = Path(target)
        self.store, self.cfg, self.runner, self.git, self.gh = store, cfg, runner, git, gh
        self.run_tests, self.sleep, self.on_change = run_tests, sleep, on_change
        self.has_session = has_session
        self.st = store.load()
        self._accept_manual = False
        self._resumed = False  # set by reopen(): the step being retried may already be done
        self._ignored: list[str] = []  # other tasks' files left uncommitted; noted, never blocking
        self._handlers: dict[State, Callable[[], Outcome]] = {
            State.BRAINSTORMING: self._brainstorm,
            State.AWAITING_PLAN_APPROVAL: self._await_plan,
            State.BRANCH_CREATED: self._branch,
            State.WRITING_TESTS: self._write_tests,
            State.REVIEWING_TESTS: self._review_tests,
            State.IMPLEMENTING: self._implement,
            State.DRAFT_PR_CREATED: self._open_pr,
            State.REVIEWING: self._review,
            State.REPAIRING: self._repair,
            State.VALIDATING: self._validate,
            State.AWAITING_MERGE_APPROVAL: self._await_merge,
        }

    # ---- public -------------------------------------------------------------------------

    @property
    def budget(self) -> int:
        return self.st.budget_override if self.st.budget_override is not None else self.cfg.revision_budget

    @property
    def test_budget(self) -> int:
        o = self.st.test_budget_override
        return o if o is not None else self.cfg.test_review_budget

    def step(self) -> RunState:
        if self._take_cancel() or self._take_replan():
            return self.st
        if self.st.state in TERMINAL:
            return self.st
        try:
            outcome = self._handlers[self.st.state]()
        except CmdError as e:
            outcome = self._failing(f"command failed: {e}")
        except Exception as e:  # anything unexpected stops the run visibly, never silently
            outcome = self._failing(f"unexpected error: {type(e).__name__}: {e}")
        if outcome is not None:
            self._apply(*outcome)
        return self.st

    def run(self) -> RunState:
        self.on_change(self.st)
        if not self._take_cancel():
            self._take_replan()  # a replan can reopen a stopped (NEEDS_HUMAN_ATTENTION) run
        while self.st.state not in TERMINAL:
            self.step()
        return self.st

    def fail(self, reason: str) -> RunState:
        self._apply(*self._failing(reason))
        return self.st

    def reopen(self, budget: int | None = None, accept: bool = False) -> RunState:
        """Return a stopped run to work. accept=True means the human fixed the step by hand and
        committed: the next implement/repair step is accepted without running the agent."""
        if self.st.state != State.NEEDS_HUMAN_ATTENTION or self.st.failed_from is None:
            raise ValueError("only a run in NEEDS_HUMAN_ATTENTION can be reopened")
        back_to = State.REPAIRING if (self.st.reason or "").endswith("budget spent") else self.st.failed_from
        tests_stage = back_to in (State.WRITING_TESTS, State.REVIEWING_TESTS)
        if tests_stage and accept:
            back_to = State.REVIEWING_TESTS  # you fixed the tests by hand: they count as approved
        elif (self.st.reason or "").startswith("test review rounds spent"):
            back_to = State.WRITING_TESTS  # one more QA round with the last rejection, or as many as --budget
            self.st.test_budget_override = budget if budget is not None else self.st.test_revision + 1
            budget = None
        rec = EventRecord(at=datetime.now(timezone.utc), from_state=self.st.state, event=Event.HUMAN_RESUMED,
                          to_state=back_to, revision=self.st.revision, actor="human",
                          note=f"budget {budget}" if budget is not None else "")
        self.st.state, self.st.reason = back_to, None
        self._accept_manual = accept and back_to in (State.IMPLEMENTING, State.REPAIRING, State.REVIEWING_TESTS)
        self._resumed = not self._accept_manual
        if budget is not None:
            self.st.budget_override = budget
        self.store.append(rec)
        self.store.save(self.st)
        self.on_change(self.st)
        return self.st

    # ---- plumbing -----------------------------------------------------------------------

    @property
    def hd(self) -> Path:
        return self.store.handoff_dir

    def _prd(self) -> str:
        return (self.target / self.st.task_path).read_text()

    def _env(self) -> dict[str, str]:
        return {"ORCH_HANDOFF_DIR": str(self.hd), "ORCH_PROTECTED": ":".join(self.cfg.protected_paths),
                "ORCH_TARGET": str(self.target), "ORCH_TASK_PATH": str(self.target / self.st.task_path)}

    def _session(self, key: str) -> Session:
        """The Claude Code conversation for this agent role: its earlier one if Claude Code still has
        it (so a QA agent sent back, or an implementer repairing, keeps its reasoning), else a new one.
        Each round's feedback is also in the prompt and in handoffs/feedback/, so a new session
        loses nothing it needs."""
        sid = self.st.sessions.get(key)
        if sid and self.has_session(sid):
            return Session(sid, resume=True)
        self.st.sessions[key] = sid = str(uuid.uuid4())
        self.store.save(self.st)
        return Session(sid, resume=False)

    def _feedback_file(self, name: str, text: str) -> Path:
        """Write one round's feedback where any agent (or a fresh session) can read it later."""
        d = self.hd / "feedback"
        d.mkdir(exist_ok=True)
        path = d / f"{name}.md"
        path.write_text(text.strip() + "\n")
        return path

    def _agent(self, role, prompt: str, timeout_key: str, expect: Path, keep_turn: bool = False,
               stop_when: Callable[[], bool] | None = None, session_key: str | None = None,
               pane: str | None = None, label: str | None = None) -> AgentResult:
        """Run one agent turn. The turn lock is held for exactly this call (brainstorm keeps it until
        the plan is approved): before it, nothing; after it, the agent can no longer change anything,
        even though its pane stays open for the human."""
        session = self._session(session_key or role)
        stamp = int(time.time() * 1000)
        log = self.store.log_dir / f"{self.st.state.lower()}-r{self.st.revision}-{role}-{stamp}.log"
        turn = f"{role}-r{self.st.revision}-{stamp}"
        interactive = role == "brainstorm" or (self.cfg.interactive_agents and getattr(self.runner, "steerable", False))
        env = {**self._env(), "ORCH_TURN_FILE": str(self.store.turn_path), "ORCH_TURN_ID": turn,
               "ORCH_EXPECT": str(expect), "ORCH_STARTED": f"{time.time():.3f}", "ORCH_RUN": self.st.slug,
               "ORCH_LABEL": (label or (f"{role} r{self.st.revision}" if role != "brainstorm" else "brainstorm"))
               + (" (resumed)" if session.resume else "")}
        if pane:
            env["ORCH_PANE"] = pane
        human = lambda: self.store.has_request("replan") or self.store.has_request("cancel")  # noqa: E731
        self.store.set_turn(turn, role, self.st.state)
        ok = False
        try:
            res = self.runner.run(role, prompt, self.target, env, self.cfg.timeouts.get(timeout_key), log,
                                  interactive, stop_when or human, session=session)
            ok = True
        finally:
            if not (ok and keep_turn):
                self.store.set_turn(None, None, self.st.state)
        if res.stopped and human():
            self.runner.interrupt(f"{self.st.slug}:{pane or role}")
        self._log_steering(role, log)
        return res

    def _log_steering(self, role: str, log: Path) -> None:
        steer = Path(str(log) + ".steer")
        if not steer.exists():
            return
        for line in steer.read_text().splitlines():
            try:
                prompt = json.loads(line)["prompt"]
            except (ValueError, KeyError):
                continue
            short = " ".join(prompt.split())
            self.store.append(EventRecord(at=datetime.now(timezone.utc), from_state=self.st.state,
                                          event=Event.HUMAN_STEERED, to_state=self.st.state,
                                          revision=self.st.revision, actor="human",
                                          note=f"{role}: {short[:160]}"))

    def cancel(self, note: str = "") -> RunState:
        """Stop this run for good. The branch and PR are left as they are (orch cancel --clean
        removes them). A finished run can't be cancelled."""
        self.store.take_request("cancel")
        self.store.take_request("replan")
        self.store.take_request("approve")
        self.store.set_turn(None, None, self.st.state)
        self.st.reason = note or "cancelled by you"
        self._apply(Event.CANCEL, "human", self.st.reason)
        return self.st

    def _take_cancel(self) -> bool:
        if self.st.state in (State.COMPLETE, State.CANCELLED) or not self.store.has_request("cancel"):
            return False
        self.cancel()
        return True

    def _take_replan(self) -> bool:
        """Apply a pending replan request: back to brainstorming with a fresh budget. The branch and
        PR are kept; the next implementer round updates the existing work to the new plan."""
        if self.st.state in (State.COMPLETE, State.CANCELLED) or not self.store.take_request("replan"):
            return False
        self.store.take_request("approve")  # an old approval must never approve the new plan
        self.store.set_turn(None, None, self.st.state)
        archive = self.hd / f"plan-{self.st.replans}"
        for p in [*self.hd.glob("review-r*"), *self.hd.glob("tests-r*"), *self.hd.glob("test-review-r*"),
                  *self.hd.glob("qa-run-r*"), *self.hd.glob("feedback")]:
            archive.mkdir(exist_ok=True)
            p.replace(archive / p.name)
        self.st.replans += 1
        self.st.test_revision, self.st.test_budget_override = 0, None
        self.st.test_feedback = self.st.tests_head = None
        self.st.revision, self.st.plan_approved = 0, False
        self.st.reason = self.st.failed_from = self.st.last_test_failure = self.st.last_reviewed = None
        self.st.budget_override = None
        self._accept_manual = False
        self._apply(Event.REPLAN, "human", "plan reopened")
        return True

    def _apply(self, event: Event, actor: Actor, note: str) -> None:
        to = next_state(self.st.state, event)
        self.store.append(EventRecord(at=datetime.now(timezone.utc), from_state=self.st.state, event=event,
                                      to_state=to, revision=self.st.revision, actor=actor, note=note))
        self.st.state = to
        self.store.save(self.st)
        if self.st.pr_number and event not in (Event.PR_OPENED, Event.MERGED, Event.FAILED):
            self._refresh_pr_body()
        self.on_change(self.st)

    def _failing(self, reason: str) -> Outcome:
        self.st.failed_from, self.st.reason = self.st.state, reason
        self._write_attention()
        return Event.FAILED, "orchestrator", reason

    def _reviews(self) -> dict[int, ReviewHandoff]:
        out = {}
        for p in sorted(self.hd.glob("review-r*.json")):
            try:
                out[int(p.stem.removeprefix("review-r"))] = load_review(p)
            except (HandoffError, ValueError):
                continue
        return out

    def _write_attention(self) -> None:
        reviews = self._reviews()
        last = reviews[max(reviews)] if reviews else None
        pr_url = None
        if self.st.pr_number:
            try:
                pr_url = self.gh.pr_url(self.st.pr_number)
            except (CmdError, KeyError, ValueError):
                pr_url = None
        md = render_attention(self.st, self.store.events(), last, self.st.last_test_failure,
                              sorted(self.store.log_dir.glob("*.log")), pr_url, budget=self.budget)
        out = self.target / "orch-attention" / f"{self.st.slug}.md"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(md)

    def _guide(self, impl_md: str) -> str:
        since = None
        if self.st.last_reviewed and self.st.last_reviewed[1] != self.git.head():
            rev, head = self.st.last_reviewed
            since = (rev, self.git.changed_paths(head))
        task_doc = (f"docs/tasks/{self.st.doc_slug or self.st.slug}.md", "the approved task (PRD): what this PR must do")
        tests = [(p, f"acceptance tests, written by QA before the code: {why}".rstrip(": "))
                 for p, why in parse_test_files(self._tests_md())]
        order = [task_doc, *tests, *parse_reading_order(impl_md)]
        return render_reviewer_guide(order, self.git.numstat(self.cfg.base_branch), since)

    def _body_file(self) -> Path:
        impl = self.hd / "implementation.md"
        impl_md = impl.read_text() if impl.exists() else ""
        body = render_pr_body(self.st.title, impl_md, acceptance_from_prd(self._prd()), self.store.events(),
                              self._reviews(), guide=self._guide(impl_md), tests_md=self._tests_md())
        path = self.hd / "pr_body.md"
        path.write_text(body)
        return path

    def _refresh_pr_body(self) -> None:
        try:
            self.gh.edit_body(self.st.pr_number, self._body_file())
        except CmdError:
            pass  # a stale PR body is not worth stopping the run for

    def _scoped_dirty(self) -> list[str]:
        """Uncommitted changes that belong to this run. Other tasks' markdown files are left out
        (and remembered, so the next event notes them)."""
        dirty = self.git.dirty_paths()
        ignored = other_task_docs(self.target, self.st, dirty)
        self._ignored = sorted(set(self._ignored) | set(ignored))
        return [p for p in dirty if p not in ignored]

    def _dirty(self, role: str) -> str | None:
        dirty = self._scoped_dirty()
        if dirty:
            more = f" (+{len(dirty) - 5} more)" if len(dirty) > 5 else ""
            return f"uncommitted changes left by {role}: {', '.join(dirty[:5])}{more}"
        return None

    def _tests_md(self) -> str:
        """The QA handoff for the approved tests ('' when this run has no QA stage)."""
        p = self.hd / "tests.md"
        return p.read_text() if self.st.tests_head and p.exists() else ""

    def _protected_change(self) -> str | None:
        # Approved QA tests are on the branch already; from then on nothing under them may change.
        for path in self.git.changed_paths(self.st.tests_head or self.cfg.base_branch):
            if is_protected(path, self.cfg.protected_paths):
                return f"protected path changed: {path}"
        return None

    def _work_base(self) -> str:
        """Where the implementer's work on this branch starts: after QA's approved tests, else the
        base branch."""
        return self.st.tests_head or self.cfg.base_branch

    def _check_agent(self, res: AgentResult, since: str, label: str) -> str | None:
        if res.timed_out:
            return f"{label} timed out"
        if res.exit_code != 0:
            return f"agent exited {res.exit_code}"
        return self._check_work(since)

    def _check_work(self, since: str) -> str | None:
        """The implementer's work is done: committed since `since`, a clean tree (other tasks'
        files aside), no protected path touched, and a valid handoff."""
        if err := self._dirty("implementer"):
            return err
        # orch's own commit of the task doc is not the implementer's work
        if self.git.commit_count(since, exclude=(self.st.task_path, f"docs/tasks/{self.st.doc_slug or self.st.slug}.md")) == 0:
            return "no commits"
        if err := self._protected_change():
            return err
        try:
            load_implementation(self.hd / "implementation.md")
        except HandoffError as e:
            return f"invalid handoff: {e}"
        return None

    # ---- handlers -----------------------------------------------------------------------

    def _brainstorm(self) -> Outcome:
        note = ""
        if self.st.replans:
            pr = f", PR #{self.st.pr_number}" if self.st.pr_number else ""
            note = f"The work so far is on branch `{self.st.branch}`{pr}; `{self.st.task_path}` is the current plan."
        task = self.target / self.st.task_path
        res = self._agent("brainstorm", brainstorm_prompt(Path(self.st.task_path), note), "brainstorm",
                          expect=task, keep_turn=True,
                          stop_when=lambda: self.store.has_request("replan") or self.store.has_request("cancel") or (
                              self.store.has_request("approve") and task.exists()))
        if res.stopped and (self.store.has_request("replan") or self.store.has_request("cancel")):
            return None
        if not task.exists():
            self.store.set_turn(None, None, self.st.state)
            return self._failing("brainstorm did not write the task file")
        return Event.PLAN_WRITTEN, "human", ""

    def _await_plan(self) -> Outcome:
        # Until approval the brainstorm pane keeps its turn, so you can keep refining the plan there.
        if self.store.take_request("approve") or self.st.plan_approved:
            self.st.plan_approved = True
            self.store.set_turn(None, None, self.st.state)  # the plan is frozen from here
            self.st.title = next((l[2:].strip() for l in self._prd().splitlines() if l.startswith("# ")),
                                 self.st.title)
            return Event.PLAN_APPROVED, "human", ""
        self.sleep(2)
        return None

    def _branch(self) -> Outcome:
        note = ""
        if not self.git.branch_exists(self.st.branch):
            note = self.git.update_base(self.cfg.base_branch) or ""  # start from what's merged on GitHub
        self.git.ensure_branch(self.st.branch, self.cfg.base_branch)
        rel = f"docs/tasks/{self.st.doc_slug or self.st.slug}.md"
        dest, prd = self.target / rel, self._prd()
        # A brainstorm that rewrote a committed task file leaves it modified; commit it on the
        # branch so the post-agent dirty-tree checks don't blame the implementer for it.
        paths = [self.st.task_path] if self.st.task_path in self.git.dirty_paths() else []
        if (self.target / self.st.task_path).resolve() != dest.resolve() and (
                not dest.exists() or dest.read_text() != prd):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(prd)
            paths.append(rel)
        if paths:
            self.git.add_commit(paths, f"docs: task {self.st.slug}")
        if self.cfg.qa_agent:
            return Event.WRITE_TESTS, "orchestrator", note
        return Event.BRANCH_READY, "orchestrator", note

    def _run_suite(self) -> tuple[bool, str]:
        try:
            return self.run_tests(self.cfg.test_command, self.target, self.cfg.timeouts.get("validate"))
        except TimeoutError:
            return False, "orch: the test command timed out"

    def _write_tests(self) -> Outcome:
        rework = bool(self.st.test_feedback)
        round_no = self.st.test_revision + (1 if rework else 0)
        head = self.git.head()
        (self.hd / "tests.md").unlink(missing_ok=True)
        fb = self.hd / "feedback" / f"qa-r{round_no}.md"
        prompt = qa_prompt(self._prd(), self.hd, self.cfg.protected_paths, self.cfg.test_command,
                           feedback=self.st.test_feedback, feedback_file=fb if fb.exists() else None,
                           replanned=self.st.replans > 0 and not rework, round_no=round_no,
                           leftover=self._scoped_dirty())
        res = self._agent("qa", prompt, "write_tests", expect=self.hd / "tests.md", label=f"qa r{round_no}")
        if res.stopped:
            return None
        if res.timed_out:
            return self._failing("writing tests timed out")
        if res.exit_code != 0:
            return self._failing(f"agent exited {res.exit_code}")
        if err := self._dirty("qa"):
            return self._failing(err)
        for path in self.git.changed_paths(head):
            if not is_protected(path, self.cfg.protected_paths):
                return self._failing(f"QA changed a non-test file: {path}")
        on_branch = [p for p in self.git.changed_paths(self.cfg.base_branch) if is_protected(p, self.cfg.protected_paths)]
        if not on_branch:
            return self._failing("no tests committed")
        try:
            load_tests_handoff(self.hd / "tests.md")
        except HandoffError as e:
            return self._failing(f"invalid handoff: {e}")
        ok, output = self._run_suite()
        (self.hd / f"qa-run-r{round_no}.txt").write_text(_tail(output, 60))
        if rework:
            self.st.test_revision, self.st.test_feedback = round_no, None
        if no_tests_collected(output):
            note = "no tests collected"
        else:
            note = "tests already pass" if ok else "tests fail, as expected before implementation"
        return Event.TESTS_WRITTEN, "qa", note

    def _review_tests(self) -> Outcome:
        if self._accept_manual:  # you wrote or fixed the tests yourself
            self._accept_manual = False
            self.st.tests_head, self.st.test_feedback = self.git.head(), None
            if not (self.hd / "tests.md").exists():
                (self.hd / "tests.md").write_text("## Summary\nTests fixed by hand by the human.\n\n## Test files\n\n"
                                                  "## Criteria coverage\n\n## Interface\nSee the tests.\n")
            return Event.TESTS_APPROVED, "human", "accepted your tests"
        n = self.st.test_revision
        run_file = self.hd / f"qa-run-r{n}.txt"
        path = self.hd / "test-review.json"
        prompt = test_review_prompt(self._prd(), (self.hd / "tests.md").read_text(),
                                    run_file.read_text() if run_file.exists() else "", self.hd, n, self.test_budget)
        review = None
        for attempt in range(2):
            path.unlink(missing_ok=True)
            head = self.git.head()
            res = self._agent("test_review", prompt, "test_review", expect=path, session_key="brainstorm",
                              pane="brainstorm", label=f"brainstorm - test review r{n}")
            if res.stopped:
                return None
            if err := self._dirty("test review"):
                return self._failing(err)
            if self.git.head() != head:
                return self._failing("test review made commits")
            if res.timed_out:
                return self._failing("test review timed out")
            if res.exit_code != 0:
                return self._failing(f"agent exited {res.exit_code}")
            try:
                review = load_test_review(path)
                break
            except HandoffError as e:
                if attempt == 1:
                    return self._failing(f"invalid handoff: {e}")
                prompt += f"\n\nYour previous test-review.json was rejected: {e}\nWrite a valid one."
        shutil.copy(path, self.hd / f"test-review-r{n}.json")
        if review.verdict == "approve":
            self.st.tests_head, self.st.test_feedback = self.git.head(), None
            return Event.TESTS_APPROVED, "brainstorm", review.notes[:80]
        self.st.test_feedback = _test_feedback(review)
        self._feedback_file(f"qa-r{n + 1}", self.st.test_feedback)
        if n < self.test_budget:
            return Event.TESTS_REJECTED, "brainstorm", review.findings[0].summary
        return self._failing("test review rounds spent")

    def _accept(self) -> None:
        self._accept_manual = False
        impl = self.hd / "implementation.md"
        if not impl.exists():
            impl.write_text("## Summary\nFixed by hand by the human after the run stopped.\n\n"
                            "## Files changed\nSee the commits on this branch.\n\n## How to verify\nRun the tests.\n")

    def _note(self, note: str = "") -> str:
        """An event note, plus any other-task files that were left uncommitted (a warning only)."""
        if not self._ignored:
            return note
        warn = f"left alone (other tasks' files, uncommitted): {', '.join(self._ignored[:3])}"
        self._ignored = []
        return f"{note}; {warn}" if note else warn

    def _implement(self) -> Outcome:
        if self._accept_manual:
            self._accept()
            return Event.IMPLEMENTED, "human", "accepted manual fix"
        resumed, self._resumed = self._resumed, False
        # After a replan the branch already has the old plan's commits, so this round must add its own.
        since = self.git.head() if self.st.replans > 0 else self._work_base()
        if resumed and self._check_work(since) is None:
            # The run stopped after the implementer had finished (say, for a file it never touched).
            # Its commits and handoff are intact, so go on to the PR instead of redoing the work.
            return Event.IMPLEMENTED, "orchestrator", self._note("implementer's work was already on the branch")
        self._ignored = []
        (self.hd / "implementation.md").unlink(missing_ok=True)
        res = self._agent("implementer", implementer_prompt(self._prd(), self.hd, None,
                                                            protected=self.cfg.protected_paths,
                                                            replanned=self.st.replans > 0,
                                                            leftover=self._scoped_dirty(),
                                                            tests_md=self._tests_md()),
                          "implement", expect=self.hd / "implementation.md")
        if res.stopped:
            return None
        if err := self._check_agent(res, since, "implement"):
            return self._failing(err)
        return Event.IMPLEMENTED, "implementer", self._note()

    def _open_pr(self) -> Outcome:
        self.git.push(self.st.branch)
        if self.st.pr_number:  # after a replan: same branch, same PR
            self._refresh_pr_body()
            return Event.PR_OPENED, "orchestrator", f"PR #{self.st.pr_number} updated"
        if existing := self.gh.find_pr(self.st.branch):  # someone already opened one for this branch
            self.st.pr_number = existing
            self._refresh_pr_body()
            return Event.PR_OPENED, "orchestrator", f"PR #{existing} (already open for {self.st.branch})"
        self.st.pr_number = self.gh.create_draft_pr(self.st.branch, self.cfg.base_branch, self.st.title,
                                                    self._body_file())
        return Event.PR_OPENED, "orchestrator", f"PR #{self.st.pr_number}"

    def _post_review(self, review: ReviewHandoff) -> None:
        lines = [f"### Review, revision {self.st.revision}: **{review.verdict.upper()}**", ""]
        for f in review.findings:
            loc = f"{f.file}:{f.line}" if f.line is not None else f.file
            lines.append(f"- **{f.severity}** `{loc}`: {f.summary}" + (f"\n  Repro: {f.repro}" if f.repro else ""))
        if review.checks_run:
            lines += ["", "Checks run: " + ", ".join(f"`{c}`" for c in review.checks_run)]
        lines += ["", "_Posted by orch for the reviewer agent._"]
        path = self.hd / f"review-r{self.st.revision}.md"
        path.write_text("\n".join(lines) + "\n")
        self.gh.comment_review(self.st.pr_number, path)
        head = self.git.head()
        for f in review.findings:
            try:
                self.gh.inline_comment(self.st.pr_number, head, f)
            except CmdError:
                pass  # GitHub rejects lines outside the diff; the summary comment still has it

    def _review(self) -> Outcome:
        self.st.last_test_failure = None
        path = self.hd / "review.json"
        prompt = reviewer_prompt(self._prd(), self.st.pr_number, self.hd, self.st.revision,
                                 self.cfg.test_command, self.cfg.review_context, qa_tests=bool(self.st.tests_head))
        review = None
        for attempt in range(2):
            path.unlink(missing_ok=True)
            head = self.git.head()
            res = self._agent("reviewer", prompt, "review", expect=path)
            if res.stopped:
                return None
            if err := self._dirty("reviewer"):
                return self._failing(err)
            if self.git.head() != head:
                return self._failing("reviewer made commits")
            if res.timed_out:
                return self._failing("review timed out")
            if res.exit_code != 0:
                return self._failing(f"agent exited {res.exit_code}")
            try:
                review = load_review(path)
                break
            except HandoffError as e:
                if attempt == 1:
                    return self._failing(f"invalid handoff: {e}")
                prompt += f"\n\nYour previous review.json was rejected: {e}\nWrite a valid one."
        shutil.copy(path, self.hd / f"review-r{self.st.revision}.json")
        if review.verdict == "fail":  # the guide then shows what the repair changed in response
            self.st.last_reviewed = (self.st.revision, self.git.head())
        self._post_review(review)
        if review.verdict == "pass":
            return Event.REVIEW_PASSED, "reviewer", ""
        if self.st.revision < self.budget:
            return Event.REVIEW_FAILED, "reviewer", review.blocking[0].summary
        return self._failing("revision budget spent")

    def _repair(self) -> Outcome:
        if self._accept_manual:
            self._accept()
            self.st.revision += 1
            self.git.push(self.st.branch)
            return Event.REPAIRED, "human", "accepted manual fix"
        findings = None
        if not self.st.last_test_failure:
            reviews = self._reviews()
            past = [r for r in reviews if r <= self.st.revision]
            findings = reviews[max(past)].blocking if past else None
        head = self.git.head()
        (self.hd / "implementation.md").unlink(missing_ok=True)
        fb = self._feedback_file(f"implementer-r{self.st.revision + 1}", _repair_feedback(
            findings, self.st.last_test_failure))
        res = self._agent("implementer", implementer_prompt(
            self._prd(), self.hd, findings, test_failure=self.st.last_test_failure,
            protected=self.cfg.protected_paths, leftover=self._scoped_dirty(),
            tests_md=self._tests_md(), feedback_file=fb), "implement",
            expect=self.hd / "implementation.md")
        if res.stopped:
            return None
        if err := self._check_agent(res, head, "implement"):
            return self._failing(err)
        self.git.push(self.st.branch)
        self.st.revision += 1  # only a completed repair spends a round
        return Event.REPAIRED, "implementer", self._note()

    def _validate(self) -> Outcome:
        try:
            ok, output = self.run_tests(self.cfg.test_command, self.target, self.cfg.timeouts.get("validate"))
        except TimeoutError:
            return self._failing("validate timed out")
        if not ok and no_tests_collected(output):
            if self.st.tests_head:  # QA's approved tests should be there; something removed them
                return self._failing("no tests collected, but QA's approved tests should be on this branch")
            # A project without tests: nothing failed, so don't send the implementer to "fix" it.
            path = self.hd / "tests-none.md"
            path.write_text("### No tests ran\n\n`" + " ".join(self.cfg.test_command) + "` collected no tests, "
                            "so this PR is unverified by tests. Turn on `qa_agent` in orch.toml to have a QA "
                            "agent write them.\n")
            self.gh.comment(self.st.pr_number, path)
            self.st.last_test_failure = None
            self.gh.mark_ready(self.st.pr_number)
            return Event.TESTS_PASSED, "orchestrator", "no tests collected"
        if ok:
            self.st.last_test_failure = None
            self.gh.mark_ready(self.st.pr_number)
            return Event.TESTS_PASSED, "orchestrator", ""
        self.st.last_test_failure = _tail(output)
        if self.st.revision < self.budget:
            path = self.hd / f"tests-r{self.st.revision}.md"
            path.write_text(f"### Tests failed, revision {self.st.revision}\n\n```\n{self.st.last_test_failure}\n```\n"
                            "\nSending back to the implementer.\n")
            self.gh.comment(self.st.pr_number, path)
            return Event.TESTS_FAILED, "orchestrator", ""
        return self._failing("tests failed, budget spent")

    def _await_merge(self) -> Outcome:
        state = self.gh.pr_state(self.st.pr_number)
        if state == "MERGED":
            return Event.MERGED, "human", ""
        if state == "CLOSED":
            return self._failing("PR closed without merge")
        self.sleep(self.cfg.merge_poll_s)
        return None


def _test_feedback(review: TestReviewHandoff) -> str:
    lines = ["The plan's author rejected the tests:", ""]
    for f in review.findings:
        about = f" (criterion: {f.criterion})" if f.criterion else ""
        lines.append(f"- `{f.file}`{about}: {f.summary}")
    if review.notes:
        lines += ["", f"Notes: {review.notes}"]
    return "\n".join(lines)


def _repair_feedback(findings, test_failure: str | None) -> str:
    if findings:
        return "The reviewer's blocking findings:\n\n" + "\n".join(
            f"- `{f.file}" + (f":{f.line}" if f.line is not None else "") + f"`: {f.summary}"
            + (f" Repro: {f.repro}" if f.repro else "") for f in findings)
    if test_failure:
        return f"The test suite failed:\n\n```\n{test_failure}\n```"
    return "No feedback recorded for this round."
