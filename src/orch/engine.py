"""The engine: one handler per state. Only the engine moves the state, and only on evidence
(exit codes, commits, validated handoff files, test results, PR state)."""

import json
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from orch.attention import render_attention
from orch.config import OrchConfig
from orch.gitops import CmdError, Git, GitHub
from orch.guard import is_protected
from orch.handoffs import HandoffError, ReviewHandoff, load_implementation, load_review, parse_reading_order
from orch.pr_body import acceptance_from_prd, render_pr_body, render_reviewer_guide
from orch.roles import brainstorm_prompt, implementer_prompt, reviewer_prompt
from orch.runners import AgentResult, AgentRunner
from orch.states import TERMINAL, Event, State, next_state
from orch.store import Actor, EventRecord, RunState, RunStore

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


class Engine:
    def __init__(self, target: Path, store: RunStore, cfg: OrchConfig, runner: AgentRunner, git: Git, gh: GitHub,
                 run_tests: RunTests = default_run_tests, sleep: Callable[[float], None] = time.sleep,
                 on_change: Callable[[RunState], None] = lambda s: None):
        self.target = Path(target)
        self.store, self.cfg, self.runner, self.git, self.gh = store, cfg, runner, git, gh
        self.run_tests, self.sleep, self.on_change = run_tests, sleep, on_change
        self.st = store.load()
        self._accept_manual = False
        self._handlers: dict[State, Callable[[], Outcome]] = {
            State.BRAINSTORMING: self._brainstorm,
            State.AWAITING_PLAN_APPROVAL: self._await_plan,
            State.BRANCH_CREATED: self._branch,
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
        rec = EventRecord(at=datetime.now(timezone.utc), from_state=self.st.state, event=Event.HUMAN_RESUMED,
                          to_state=back_to, revision=self.st.revision, actor="human",
                          note=f"budget {budget}" if budget is not None else "")
        self.st.state, self.st.reason = back_to, None
        self._accept_manual = accept and back_to in (State.IMPLEMENTING, State.REPAIRING)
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

    def _agent(self, role, prompt: str, timeout_key: str, expect: Path, keep_turn: bool = False,
               stop_when: Callable[[], bool] | None = None) -> AgentResult:
        """Run one agent turn. The turn lock is held for exactly this call (brainstorm keeps it until
        the plan is approved): before it, nothing; after it, the agent can no longer change anything,
        even though its pane stays open for the human."""
        stamp = int(time.time() * 1000)
        log = self.store.log_dir / f"{self.st.state.lower()}-r{self.st.revision}-{role}-{stamp}.log"
        turn = f"{role}-r{self.st.revision}-{stamp}"
        interactive = role == "brainstorm" or (self.cfg.interactive_agents and getattr(self.runner, "steerable", False))
        env = {**self._env(), "ORCH_TURN_FILE": str(self.store.turn_path), "ORCH_TURN_ID": turn,
               "ORCH_EXPECT": str(expect), "ORCH_STARTED": f"{time.time():.3f}", "ORCH_RUN": self.st.slug,
               "ORCH_LABEL": f"{role} r{self.st.revision}" if role != "brainstorm" else "brainstorm"}
        human = lambda: self.store.has_request("replan") or self.store.has_request("cancel")  # noqa: E731
        self.store.set_turn(turn, role, self.st.state)
        ok = False
        try:
            res = self.runner.run(role, prompt, self.target, env, self.cfg.timeouts.get(timeout_key), log,
                                  interactive, stop_when or human)
            ok = True
        finally:
            if not (ok and keep_turn):
                self.store.set_turn(None, None, self.st.state)
        if res.stopped and human():
            self.runner.interrupt(f"{self.st.slug}:{role}")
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
        for p in [*self.hd.glob("review-r*"), *self.hd.glob("tests-r*")]:
            archive.mkdir(exist_ok=True)
            p.replace(archive / p.name)
        self.st.replans += 1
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
        order = [task_doc, *parse_reading_order(impl_md)]
        return render_reviewer_guide(order, self.git.numstat(self.cfg.base_branch), since)

    def _body_file(self) -> Path:
        impl = self.hd / "implementation.md"
        impl_md = impl.read_text() if impl.exists() else ""
        body = render_pr_body(self.st.title, impl_md, acceptance_from_prd(self._prd()), self.store.events(),
                              self._reviews(), guide=self._guide(impl_md))
        path = self.hd / "pr_body.md"
        path.write_text(body)
        return path

    def _refresh_pr_body(self) -> None:
        try:
            self.gh.edit_body(self.st.pr_number, self._body_file())
        except CmdError:
            pass  # a stale PR body is not worth stopping the run for

    def _dirty(self, role: str) -> str | None:
        dirty = self.git.dirty_paths()
        if dirty:
            more = f" (+{len(dirty) - 5} more)" if len(dirty) > 5 else ""
            return f"uncommitted changes left by {role}: {', '.join(dirty[:5])}{more}"
        return None

    def _protected_change(self) -> str | None:
        for path in self.git.changed_paths(self.cfg.base_branch):
            if is_protected(path, self.cfg.protected_paths):
                return f"protected path changed: {path}"
        return None

    def _check_agent(self, res: AgentResult, head_before: str, label: str) -> str | None:
        if res.timed_out:
            return f"{label} timed out"
        if res.exit_code != 0:
            return f"agent exited {res.exit_code}"
        if err := self._dirty("implementer"):
            return err
        if self.git.commit_count(head_before) == 0:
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
        return Event.BRANCH_READY, "orchestrator", note

    def _accept(self) -> None:
        self._accept_manual = False
        impl = self.hd / "implementation.md"
        if not impl.exists():
            impl.write_text("## Summary\nFixed by hand by the human after the run stopped.\n\n"
                            "## Files changed\nSee the commits on this branch.\n\n## How to verify\nRun the tests.\n")

    def _implement(self) -> Outcome:
        if self._accept_manual:
            self._accept()
            return Event.IMPLEMENTED, "human", "accepted manual fix"
        head = self.git.head()
        (self.hd / "implementation.md").unlink(missing_ok=True)
        res = self._agent("implementer", implementer_prompt(self._prd(), self.hd, None,
                                                            protected=self.cfg.protected_paths,
                                                            replanned=self.st.replans > 0,
                                                            leftover=self.git.dirty_paths()),
                          "implement", expect=self.hd / "implementation.md")
        if res.stopped:
            return None
        if err := self._check_agent(res, head, "implement"):
            return self._failing(err)
        return Event.IMPLEMENTED, "implementer", ""

    def _open_pr(self) -> Outcome:
        self.git.push(self.st.branch)
        if self.st.pr_number:  # after a replan: same branch, same PR
            self._refresh_pr_body()
            return Event.PR_OPENED, "orchestrator", f"PR #{self.st.pr_number} updated"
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
                                 self.cfg.test_command, self.cfg.review_context)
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
        res = self._agent("implementer", implementer_prompt(
            self._prd(), self.hd, findings, test_failure=self.st.last_test_failure,
            protected=self.cfg.protected_paths, leftover=self.git.dirty_paths()), "implement",
            expect=self.hd / "implementation.md")
        if res.stopped:
            return None
        if err := self._check_agent(res, head, "implement"):
            return self._failing(err)
        self.git.push(self.st.branch)
        self.st.revision += 1  # only a completed repair spends a round
        return Event.REPAIRED, "implementer", ""

    def _validate(self) -> Outcome:
        try:
            ok, output = self.run_tests(self.cfg.test_command, self.target, self.cfg.timeouts.get("validate"))
        except TimeoutError:
            return self._failing("validate timed out")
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
