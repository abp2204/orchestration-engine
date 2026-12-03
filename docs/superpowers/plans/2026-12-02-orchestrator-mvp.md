# Orchestrator MVP Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A Python CLI, `orch`, that takes one approved task to one documented GitHub PR. It runs headless Claude Code implementer and reviewer agents in tmux panes through a state machine the orchestrator alone controls.

**Architecture:** There is one Python process. A pure state-transition table (`states.py`) sits behind an engine (`engine.py`) that persists every transition to `.orch/runs/<slug>/` in the target repo. Agents are `claude -p` runs launched by an injectable runner (tmux in real use, a fake in tests). They report only through validated handoff files. All `git` and `gh` side effects go through one injectable command executor, so the engine is fully testable offline. Hard limits on agents come from a PreToolUse hook script (`guard.py`), backed by a post-step `git diff` check.

**Tech Stack:** Python >=3.12, uv, pydantic v2, rich, pytest. External tools: `git`, `gh`, `tmux`, `claude` (Claude Code CLI).

**Spec:** [Orchestrator MVP spec](https://claude.ai/artifact/WuoYKQUbY1wY3K7uP29KN1)

## Global Constraints

- Python `>=3.12`, managed with `uv`. Installed once with `uv tool install` so `orch` is on PATH in any folder; the target repo defaults to the current directory. Runtime deps only `pydantic>=2`, `rich>=15.0.0`. Dev dep `pytest`.
- The orchestrator is project-agnostic: it lives in its own repo (`abp2204/orchestration-engine`) and runs against whatever git repo it is invoked in. Nothing project-specific (GridStrong files, sample paths) is hard-coded; per-project behaviour comes from that repo's optional `orch.toml`, `AGENTS.md` and `CLAUDE.md`.
- One branch `feat/<slug>` and one PR per task. Every revision is pushed to that same branch.
- Revision budget: **2** repair rounds. The third failing review goes to `NEEDS_HUMAN_ATTENTION`.
- Step timeouts: implement **20 min**, review **10 min**, validate **5 min**, brainstorm none.
- A failed validation goes back to `REPAIRING` with the failing test output while budget remains. Test failures and review failures share the same 2-round budget. Once the budget is spent, the run goes to `NEEDS_HUMAN_ATTENTION`.
- Agents may `git commit` (implementer only) but never push, merge, mark ready, approve, close, or switch branches. The orchestrator pushes and posts everything to GitHub.
- The reviewer is read-only, except for writing its own handoff file.
- The implementer must not change the target repo's `protected_paths` (default `["tests/"]`; the mapper repo's `orch.toml` adds `testdata/` and `source.csv`).
- State, events, handoffs and logs live in gitignored `.orch/` inside the target repo. The PR diff stays product code plus the task PRD.
- Merge is detected by polling `gh pr view --json state` every **30 s** in `AWAITING_MERGE_APPROVAL`.
- No bot account. Agents and the orchestrator run as the user's own `gh` login. Reviewer output goes up as PR comments (`gh pr review --comment`), never `--approve`.
- Branch protection on `main` (set by hand in GitHub): require a PR, block force pushes, required approvals **off**.
- Every move into `NEEDS_HUMAN_ATTENTION` first writes `<target>/orch-attention/<slug>.md` (excluded from git). It covers what happened, the evidence, and the decisions to make, each with its command. `orch resume` from `NEEDS_HUMAN_ATTENTION` returns to the state the run failed from, and only a human runs it.

## Review Focus

1. **Hook bypass through compound shell.** `cd x && gh pr merge 1`, `bash -c "gh pr ready"`, `GH_TOKEN=… gh pr merge` must all be blocked, not only a bare `gh pr merge`. (Task 4 tests.)
2. **Implementer edits a protected path through Bash** (`sed -i`, `>` redirect), which the Edit/Write hook can't see. Expected: the post-step diff check sends the run to `NEEDS_HUMAN_ATTENTION`. (Task 8 test `test_protected_path_change_needs_human`.)
3. **An agent step makes no commits** (implementer gives up or only writes the handoff). Expected: `NEEDS_HUMAN_ATTENTION` with reason `no commits`, never an empty PR or a no-op repair. (Task 8 tests.)
4. **Crash or Ctrl-C mid-run, then `orch resume`.** Expected: it re-enters the persisted state. Re-running branch creation or PR creation is idempotent: an existing branch is checked out and an existing PR is reused. (Task 6 and Task 8 tests.)
5. **Dirty working tree or wrong starting branch** in the target repo. Expected: `orch run` refuses to start with a clear message, before any state is written. (Task 9 test.)

---

## File Structure

```
orch/                          # new repo
  pyproject.toml
  src/orch/
    states.py      # State enum, Event enum, TRANSITIONS, next_state()
    store.py       # RunState model, load/save, events.jsonl append/read
    handoffs.py    # ReviewHandoff/Finding models, implementation.md checker, loaders
    config.py      # OrchConfig loaded from <target>/orch.toml
    guard.py       # PreToolUse hook: decide(role, payload) + __main__
    roles.py       # settings_for(role), prompt builders; prompts/ dir holds templates
    prompts/implementer.md  prompts/reviewer.md  prompts/brainstorm.md
    runners.py     # AgentResult, AgentRunner protocol, TmuxRunner, SubprocessRunner, build_claude_cmd
    pretty.py      # stream-json -> rich lines (used inside panes)
    gitops.py      # Cmd type, Git, GitHub wrappers
    pr_body.py     # render_pr_body(task_title, prd_summary, events)
    attention.py   # render_attention(...) -> markdown for NEEDS_HUMAN_ATTENTION
    engine.py      # Engine: one method per state, run() loop
    cli.py         # orch run|status|resume|approve|pretty
  tests/
    fakes.py       # FakeRunner, FakeCmd (shared test doubles)
    test_states.py test_store.py test_handoffs.py test_guard.py test_roles.py
    test_runners.py test_gitops.py test_pr_body.py test_engine.py test_cli.py
```

Target-repo config, `<target>/orch.toml` (Task 9 defines the loader):

```toml
base_branch = "main"
test_command = ["uv", "run", "pytest", "-q"]
protected_paths = ["tests/", "testdata/", "source.csv"]
review_context = ["source.csv", "testdata/expected.json"]   # files the reviewer must check the diff against
```

Example above is the mapper repo's. Defaults when `orch.toml` is absent: `base_branch="main"`, `test_command=["uv","run","pytest","-q"]`, `protected_paths=["tests/"]`, `review_context=[]`.

---

### Task 1: Scaffold and state machine

**Files:**
- Create: `pyproject.toml`, `src/orch/__init__.py`, `src/orch/states.py`
- Test: `tests/test_states.py`

**Interfaces:**
- Produces:
  - `class State(StrEnum)`: `BRAINSTORMING, AWAITING_PLAN_APPROVAL, BRANCH_CREATED, IMPLEMENTING, DRAFT_PR_CREATED, REVIEWING, REPAIRING, VALIDATING, AWAITING_MERGE_APPROVAL, COMPLETE, NEEDS_HUMAN_ATTENTION`
  - `class Event(StrEnum)`: `PLAN_WRITTEN, PLAN_APPROVED, BRANCH_READY, IMPLEMENTED, PR_OPENED, REVIEW_FAILED, REVIEW_PASSED, REPAIRED, TESTS_PASSED, TESTS_FAILED, MERGED, FAILED, HUMAN_RESUMED`
  - `class InvalidTransition(Exception)`
  - `TRANSITIONS: dict[tuple[State, Event], State]`
  - `def next_state(state: State, event: Event) -> State`
  - `TERMINAL: frozenset[State] = {COMPLETE, NEEDS_HUMAN_ATTENTION}`

- [ ] **Step 1: Init the repo.** `uv init --package --name orch --python 3.12` (distribution name `orch`), add deps `pydantic>=2 rich>=15.0.0`, dev dep `pytest`, and a console script `orch = "orch.cli:main"`. Add `.gitignore` with `.venv/`, `__pycache__/`.

- [ ] **Step 2: Write the failing tests**

```python
from orch.states import State as S, Event as E, next_state, InvalidTransition, TERMINAL
import pytest

HAPPY = [
    (S.BRAINSTORMING, E.PLAN_WRITTEN, S.AWAITING_PLAN_APPROVAL),
    (S.AWAITING_PLAN_APPROVAL, E.PLAN_APPROVED, S.BRANCH_CREATED),
    (S.BRANCH_CREATED, E.BRANCH_READY, S.IMPLEMENTING),
    (S.IMPLEMENTING, E.IMPLEMENTED, S.DRAFT_PR_CREATED),
    (S.DRAFT_PR_CREATED, E.PR_OPENED, S.REVIEWING),
    (S.REVIEWING, E.REVIEW_FAILED, S.REPAIRING),
    (S.REPAIRING, E.REPAIRED, S.REVIEWING),
    (S.REVIEWING, E.REVIEW_PASSED, S.VALIDATING),
    (S.VALIDATING, E.TESTS_PASSED, S.AWAITING_MERGE_APPROVAL),
    (S.VALIDATING, E.TESTS_FAILED, S.REPAIRING),
    (S.AWAITING_MERGE_APPROVAL, E.MERGED, S.COMPLETE),
]

@pytest.mark.parametrize("state,event,expected", HAPPY)
def test_happy_path(state, event, expected):
    assert next_state(state, event) == expected

@pytest.mark.parametrize("state", [s for s in S if s not in TERMINAL])
def test_failed_from_any_live_state_needs_human(state):
    assert next_state(state, E.FAILED) == S.NEEDS_HUMAN_ATTENTION

def test_cannot_skip_review():
    with pytest.raises(InvalidTransition):
        next_state(S.IMPLEMENTING, E.REVIEW_PASSED)

@pytest.mark.parametrize("state", sorted(TERMINAL))
def test_terminal_states_accept_nothing(state):
    for e in E:
        with pytest.raises(InvalidTransition):
            next_state(state, e)
```

- [ ] **Step 3: Run** `uv run pytest tests/test_states.py -v`. Expected: FAIL, `ModuleNotFoundError: orch.states`.
- [ ] **Step 4: Implement `states.py`.** `TRANSITIONS` holds exactly the HAPPY pairs. `FAILED` is handled in `next_state` for every non-terminal state. The budget check is not here: the engine decides `REVIEW_FAILED` vs `FAILED`.
- [ ] **Step 5: Run.** Expected: PASS.
- [ ] **Step 6: Commit** `git commit -am "feat: state machine"` (after `git add`).

---

### Task 2: Run store and event log

**Files:**
- Create: `src/orch/store.py`
- Test: `tests/test_store.py`

**Interfaces:**
- Consumes: `State`, `Event` (Task 1)
- Produces:
  - `class RunState(BaseModel)`: `slug: str`, `task_path: str`, `title: str`, `state: State`, `revision: int = 0`, `branch: str`, `pr_number: int | None = None`, `plan_approved: bool = False`, `reason: str | None = None`, `failed_from: State | None = None`, `budget_override: int | None = None`, `last_test_failure: str | None = None`
  - `class EventRecord(BaseModel)`: `at: datetime`, `from_state: State`, `event: Event`, `to_state: State`, `revision: int`, `actor: Literal["orchestrator","implementer","reviewer","human"]`, `note: str = ""`
  - `class RunStore`: `__init__(self, run_dir: Path)`; `exists() -> bool`; `load() -> RunState`; `save(state: RunState) -> None` (atomic: write `state.json.tmp`, then `os.replace`); `append(rec: EventRecord) -> None` (one JSON line to `events.jsonl`); `events() -> list[EventRecord]`; `handoff_dir -> Path` (`run_dir / "handoffs"`, created on access); `log_dir -> Path` (`run_dir / "logs"`)
  - `def run_dir_for(target: Path, slug: str) -> Path` → `target / ".orch" / "runs" / slug`

- [ ] **Step 1: Write failing tests:** `test_save_then_load_roundtrip`, `test_save_is_atomic` (monkeypatch `os.replace` to raise, then assert the old `state.json` is unchanged), `test_events_append_in_order` (append 3, `events()` returns them in order with equal fields), `test_events_empty_when_no_file`, `test_handoff_dir_created`.
- [ ] **Step 2: Run** `uv run pytest tests/test_store.py -v`. Expected: FAIL (import error).
- [ ] **Step 3: Implement `store.py`** with pydantic `model_dump_json` / `model_validate_json`.
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `feat: run store and event log`.

---

### Task 3: Handoff schemas

**Files:**
- Create: `src/orch/handoffs.py`
- Test: `tests/test_handoffs.py`

**Interfaces:**
- Produces:
  - `class Finding(BaseModel)`: `severity: Literal["blocking","minor"]`, `file: str`, `line: int | None = None`, `summary: str` (min length 1), `repro: str = ""`
  - `class ReviewHandoff(BaseModel)`: `verdict: Literal["pass","fail"]`, `findings: list[Finding]`, `checks_run: list[str]`. Model validator: `fail` needs at least one `blocking` finding; `pass` needs zero `blocking`.
  - `class HandoffError(Exception)`
  - `def load_review(path: Path) -> ReviewHandoff` raises `HandoffError` on a missing file, bad JSON, or validation error (the message includes the pydantic error text).
  - `REQUIRED_IMPL_HEADINGS = ("## Summary", "## Files changed", "## How to verify")`
  - `def load_implementation(path: Path) -> str` returns the markdown, or raises `HandoffError` naming the missing headings.

- [ ] **Step 1: Write failing tests:** `test_valid_fail_review`, `test_fail_without_blocking_rejected`, `test_pass_with_blocking_rejected`, `test_missing_review_file_raises`, `test_malformed_json_raises`, `test_impl_missing_heading_names_it` (asserts `"## How to verify" in str(err)`), `test_impl_ok_returns_text`.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement `handoffs.py`.**
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `feat: handoff schemas`.

---

### Task 4: Guard hook and role settings

**Files:**
- Create: `src/orch/guard.py`, `src/orch/roles.py`, `src/orch/prompts/implementer.md`, `src/orch/prompts/reviewer.md`, `src/orch/prompts/brainstorm.md`
- Test: `tests/test_guard.py`, `tests/test_roles.py`

**Interfaces:**
- Produces:
  - `Role = Literal["implementer","reviewer","brainstorm"]`
  - `class Decision(NamedTuple)`: `allow: bool`, `reason: str`
  - `def decide(role: Role, payload: dict, handoff_dir: Path, protected: list[str]) -> Decision`. `payload` is the Claude Code PreToolUse JSON (`tool_name`, `tool_input`).
  - `guard.main()`: reads stdin JSON, role from `argv[1]`, `ORCH_HANDOFF_DIR` and `ORCH_PROTECTED` (colon-separated) from env. On deny, prints the reason to stderr and exits **2**. On allow, exits 0.
  - `def settings_for(role: Role) -> dict`: a Claude Code settings dict with `hooks.PreToolUse = [{"matcher": "Bash|Edit|Write|MultiEdit|NotebookEdit", "hooks": [{"type": "command", "command": f"{sys.executable} -I -m orch.guard {role}"}]}]`
  - `def implementer_prompt(prd: str, handoff_dir: Path, findings: list[Finding] | None, test_failure: str | None = None) -> str`
  - `def reviewer_prompt(prd: str, pr_number: int, handoff_dir: Path, revision: int, test_command: list[str], review_context: list[str]) -> str`
  - `def brainstorm_prompt(task_path: Path) -> str`

**Rules for `decide`** (from the spec's hook table):

| Input | implementer | reviewer | brainstorm |
| --- | --- | --- | --- |
| Bash with `gh pr merge`, `gh pr ready`, `gh pr close`, `gh pr review` + `--approve`, `gh api` + `/merge` | deny | deny | deny |
| Bash with `git push`, `git checkout`, `git switch`, `git reset --hard`, `git rebase` | deny | deny | deny |
| Bash with `git commit` | allow | deny | deny |
| Edit/Write/MultiEdit/NotebookEdit, path under `handoff_dir` | allow | allow | deny |
| Edit/Write, path under a protected prefix or under `.orch/` outside `handoff_dir` | deny | deny | deny |
| Edit/Write, other path | allow | deny | allow only the task file (`ORCH_TASK_PATH`) |
| Any other Bash | allow | allow | allow |

Matching for Bash: split the command on `;`, `&&`, `||`, `|`, newlines, and `$(` / backticks. Strip leading `VAR=value` assignments. Also scan the argument of `bash -c` / `sh -c`. Match on tokens via `shlex.split` (on a `ValueError`, fall back to whitespace split and **deny** if any banned word appears). Resolve paths with `Path(...).resolve()` against the payload's `cwd`.

- [ ] **Step 1: Write failing tests** in `test_guard.py`, parametrized over (role, command, allowed). They must include these rows:
  - `("implementer", "gh pr merge 3 --squash", False)`
  - `("implementer", "cd src && gh pr merge 3", False)`
  - `("reviewer", "bash -c 'gh pr ready 3'", False)`
  - `("implementer", "GH_TOKEN=x gh pr merge 3", False)`
  - `("reviewer", "gh pr review 3 --approve", False)`
  - `("implementer", "git push origin HEAD", False)`
  - `("implementer", "git commit -m fix", True)`
  - `("reviewer", "git commit -m fix", False)`
  - `("reviewer", "gh pr diff 3", True)`
  - `("implementer", "uv run pytest tests/", True)`

  Also add Edit/Write cases: implementer writing `tests/test_x.py` → deny; implementer writing `main.py` → allow; reviewer writing `main.py` → deny; reviewer writing `<handoff_dir>/review.json` → allow. Add `test_main_exits_2_with_reason`: run `python -m orch.guard implementer` as a subprocess with merge JSON on stdin, then assert returncode 2 and `"merge"` in stderr.
- [ ] **Step 2: Write failing tests** in `test_roles.py`:
  - `test_settings_hook_points_at_guard`: the command contains `-m orch.guard reviewer`.
  - `test_implementer_prompt_includes_findings`: a finding's summary text appears in the prompt.
  - `test_reviewer_prompt_names_review_json_and_pr`: both `review.json` and `#3` appear.
- [ ] **Step 3: Run** `uv run pytest tests/test_guard.py tests/test_roles.py -v`. Expected: FAIL.
- [ ] **Step 4: Implement `guard.py` and `roles.py`. Write the three prompt templates** (`str.format` placeholders):
  - The implementer prompt restates its limits. It also says to commit work with clear messages, to write `<handoff_dir>/implementation.md` with the three required headings, not to edit tests, and, on repair, to address every blocking finding, or to make the failing tests (output included) pass without editing them.
  - The reviewer prompt says to run `gh pr diff <n>` and the test command, to check the diff against the PRD acceptance criteria and every file in `cfg.review_context`, read the repo's `AGENTS.md`/`CLAUDE.md` if present, and to write `<handoff_dir>/review.json` matching the `ReviewHandoff` schema (inlined as JSON). It says to report only reproducible findings and never to modify code. 
  - The brainstorm prompt says to interview the user one question at a time, then rewrite the task file with these sections: `# Title`, `## Context`, `## Acceptance criteria`, `## Out of scope`.
- [ ] **Step 5: Run.** Expected: PASS.
- [ ] **Step 6: Commit** `feat: guard hook and role prompts`.

---

### Task 5: Agent runners and pane pretty-printer

**Files:**
- Create: `src/orch/runners.py`, `src/orch/pretty.py`, `tests/fakes.py`
- Test: `tests/test_runners.py`

**Interfaces:**
- Consumes: `Role`, `settings_for` (Task 4)
- Produces:
  - `class AgentResult(NamedTuple)`: `exit_code: int | None`, `timed_out: bool`, `log_path: Path`
  - `class AgentRunner(Protocol)`: `def run(self, role: Role, prompt: str, cwd: Path, env: dict[str, str], timeout_s: int | None, log_path: Path, interactive: bool = False) -> AgentResult`
  - `def build_claude_cmd(role: Role, prompt_file: Path, settings_file: Path, interactive: bool) -> list[str]`. Headless: `["claude", "-p", <prompt read via "$(cat prompt_file)">, "--settings", settings_file, "--permission-mode", "bypassPermissions", "--output-format", "stream-json", "--verbose"]`. Interactive (brainstorm): `["claude", "--settings", settings_file, "--append-system-prompt", <prompt>]`.
  - `class TmuxRunner`: `__init__(self, session: str = "orch", poll_s: float = 1.0)`. It writes the prompt and settings to files next to `log_path`. It runs `tmux split-window -d -P -F '#{pane_id}' -t <session> -c <cwd> <shell line>`. The shell line exports `env`, runs the claude cmd piped through `python -m orch.pretty --log <log_path>`, then writes `${PIPESTATUS[0]}` to `<log_path>.exit`. It polls for the `.exit` file until `timeout_s`. On timeout it runs `tmux kill-pane -t <pane_id>` and returns `timed_out=True`. Then `tmux select-layout -t <session> tiled`.
  - `class SubprocessRunner`: the same contract via `subprocess.run(..., timeout=timeout_s)`, with no tmux (used by `--no-tmux`).
  - `pretty.main()`: reads stream-json lines from stdin and appends each raw line to `--log`. With rich it prints assistant text, each `tool_use` as `▸ <tool> <short input>`, and the final `result` line. Non-JSON lines are printed raw.
  - `tests/fakes.py`: `class FakeRunner(AgentRunner)`. It is built with a `script: dict[tuple[Role, int], Callable[[Path], AgentResult]]`, keyed by role and call index for that role. The callable gets `cwd` so a test can write handoff files and make commits. It records `calls: list[tuple[Role, str]]`.

- [ ] **Step 1: Write failing tests:**
  - `test_build_cmd_headless_flags`: asserts the presence of `-p`, `--settings`, `bypassPermissions`, `stream-json`, `--verbose`.
  - `test_subprocess_runner_timeout`: a fake `claude` on `PATH` (a tmp script that runs `sleep 5`) with `timeout_s=1` returns `timed_out=True`.
  - `test_subprocess_runner_exit_code`: a fake script exiting 3 gives `exit_code == 3`.
  - `test_pretty_logs_raw_lines`: feed 2 JSON lines and 1 junk line, then assert the log has 3 lines.

  The tmux runner is covered by the Task 10 manual check, not by unit tests.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `feat: agent runners and pane output`.

---

### Task 6: Git and GitHub wrappers

**Files:**
- Create: `src/orch/gitops.py`
- Modify: `tests/fakes.py` (add `FakeCmd`)
- Test: `tests/test_gitops.py`

**Interfaces:**
- Produces:
  - `Cmd = Callable[[list[str], Path], str]`. It runs argv in cwd and returns stdout. It raises `CmdError(argv, returncode, stderr)` on a non-zero exit.
  - `def real_cmd(argv: list[str], cwd: Path) -> str` (`subprocess.run`, `check=False`, `text=True`)
  - `class Git`: `__init__(self, repo: Path, cmd: Cmd = real_cmd)`; `is_clean() -> bool`; `current_branch() -> str`; `branch_exists(name) -> bool`; `ensure_branch(name: str, base: str) -> None` (switches to it if it exists, else `git switch -c name base`); `head() -> str`; `commit_count(base: str) -> int` (`git rev-list --count base..HEAD`); `changed_paths(since: str) -> list[str]` (`git diff --name-only since..HEAD`); `add_commit(paths: list[str], message: str) -> None`; `push(branch: str) -> None` (`git push -u origin branch`)
  - `class GitHub`: `__init__(self, repo: Path, cmd: Cmd = real_cmd)`; `find_pr(branch: str) -> int | None` (`gh pr list --head branch --state open --json number`); `create_draft_pr(branch, base, title, body_file: Path) -> int` (reuses `find_pr` when one exists); `edit_body(pr, body_file)`; `comment_review(pr, body_file)` (`gh pr review <pr> --comment --body-file`); `inline_comment(pr, commit: str, f: Finding) -> None` (`gh api repos/{owner}/{repo}/pulls/{pr}/comments -f body=… -f commit_id=… -f path=… -F line=… -f side=RIGHT`; owner/repo from `gh repo view --json nameWithOwner`, cached; skipped when `f.line is None`); `mark_ready(pr)`; `pr_state(pr) -> Literal["OPEN","MERGED","CLOSED"]`
  - `tests/fakes.py`: `class FakeCmd`. It records `calls: list[list[str]]` and returns canned stdout from `responses: dict[tuple[str, ...], str]`, matched by argv prefix (default `""`).

- [ ] **Step 1: Write failing tests:**
  - `test_ensure_branch_creates_when_missing`
  - `test_ensure_branch_reuses_existing`: asserts no `-c` call.
  - `test_create_draft_pr_reuses_open_pr`: `find_pr` returns 7, so there's no `gh pr create` call, and 7 is returned.
  - `test_create_draft_pr_parses_number`: `gh pr create` stdout `https://github.com/o/r/pull/12` returns 12.
  - `test_inline_comment_skipped_without_line`
  - `test_inline_comment_args`: asserts `path=main.py` and `line=40` in the argv.
  - `test_pr_state_parses_json`

  Add one real-git test, `test_commit_count_and_changed_paths_real_repo`, using a `tmp_path` repo with `git init`, two commits on a branch.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement `gitops.py`.**
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `feat: git and gh wrappers`.

---

### Task 7: PR body renderer

**Files:**
- Create: `src/orch/pr_body.py`
- Test: `tests/test_pr_body.py`

**Interfaces:**
- Consumes: `EventRecord` (Task 2), `ReviewHandoff` (Task 3)
- Produces: `def render_pr_body(title: str, implementation_md: str, acceptance: list[str], events: list[EventRecord], reviews: dict[int, ReviewHandoff]) -> str`, and `def acceptance_from_prd(prd: str) -> list[str]` (the bullets under `## Acceptance criteria`)

The layout follows the outline's PR mock: `## Implementation summary` (implementation.md's Summary section), `## Acceptance criteria` (a `- [ ]` list), `## Agent activity` (one line per agent-relevant event, oldest first, formatted `- **<what>** · <Actor> · Revision <n>`; for `REVIEW_FAILED` the first blocking finding's summary goes in `<what>`, as in "Blocking finding: ambiguous plant resolution"), and a footer `_Orchestrated by orch. Agents commented; a human merges._`

- [ ] **Step 1: Write failing tests:**
  - `test_activity_lists_fail_then_pass`: the events are implemented, review failed (with a blocking finding "ambiguous plant resolution"), repaired, and review passed. Assert these four lines, in order: `Initial implementation · Implementer · Revision 0`, `Blocking finding: ambiguous plant resolution · Reviewer · Revision 0`, `Repair · Implementer · Revision 1`, `Independent review passed · Reviewer · Revision 1`.
  - `test_acceptance_from_prd`
  - `test_summary_section_extracted`
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `feat: PR body renderer`.

---

### Task 7b: Attention report renderer

**Files:**
- Create: `src/orch/attention.py`
- Test: `tests/test_attention.py`

**Interfaces:**
- Consumes: `RunState`, `EventRecord` (Task 2), `ReviewHandoff` (Task 3)
- Produces: `def render_attention(run: RunState, events: list[EventRecord], last_review: ReviewHandoff | None, test_tail: str | None, log_paths: list[Path], pr_url: str | None) -> str`

Sections, in order:
- `# Needs your attention: <title>`
- `## What happened`: the reason, the `failed_from` state, the revision against the budget, and the PR link
- `## Evidence`: blocking findings as `file:line — summary` with the repro; test output in a fenced block; log paths
- `## Decisions`: a `- [ ]` list chosen by reason prefix. `revision budget spent` gives "Grant one more repair round: `orch resume <slug> --budget <budget+1>`". `tests failed, budget spent` (offer `--budget` too), `no commits`, `protected path changed`, `invalid handoff` and `* timed out` give "Fix by hand and retry this step: `orch resume <slug>`". Every reason also gets "Abandon: close PR #<n> (or delete branch `feat/<slug>`)".
- `## Timeline`: the last 10 events

- [ ] **Step 1: Write failing tests:**
  - `test_budget_reason_offers_budget_bump`: asserts `orch resume row-validation --budget 3` with budget 2.
  - `test_tests_failed_includes_tail_in_fence`
  - `test_findings_listed_with_location`: asserts `main.py:40`.
  - `test_abandon_always_offered`
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `feat: attention report`.

---

### Task 8: Engine

**Files:**
- Create: `src/orch/engine.py`
- Test: `tests/test_engine.py`

**Interfaces:**
- Consumes: everything above, plus `OrchConfig` (Task 9 defines it; for this task define it in `config.py` as a pydantic model with `base_branch: str = "main"`, `test_command: list[str]`, `protected_paths: list[str]`, `review_context: list[str] = []`, `revision_budget: int = 2`, `timeouts: dict[str, int | None] = {"implement": 1200, "review": 600, "validate": 300, "brainstorm": None}`, `merge_poll_s: int = 30`. Task 9 adds only the loader.)
- Produces:
  - `class Engine`: `__init__(self, target: Path, store: RunStore, cfg: OrchConfig, runner: AgentRunner, git: Git, gh: GitHub, run_tests: Callable[[list[str], Path, int], tuple[bool, str]], sleep: Callable[[float], None] = time.sleep, on_change: Callable[[RunState], None] = lambda s: None)`
  - `def step(self) -> RunState`: executes the handler for the current state. When the handler emits an event, it records one `EventRecord` and saves; polling states may emit none. It returns the resulting state.
  - `def run(self) -> RunState`: loops `step()` until the state is in `TERMINAL`.
  - `def fail(self, reason: str) -> RunState`: sets `failed_from` to the current state and stores `reason`. It **first** writes `render_attention(...)` to `<target>/orch-attention/<slug>.md`, then applies the `FAILED` transition, with `reason` also in the event note.
  - `def reopen(self, budget: int | None = None) -> RunState`: only valid in `NEEDS_HUMAN_ATTENTION`. It sets `state = failed_from`, clears `reason`, sets `budget_override = budget` when given, and appends an `EventRecord` with `actor="human"`, `event=Event.HUMAN_RESUMED`. `next_state` never accepts `HUMAN_RESUMED`, so `reopen` sets the state directly. The engine's budget check uses `run.budget_override or cfg.revision_budget`.
  - `def default_run_tests(cmd, cwd, timeout_s) -> tuple[bool, str]`

**Per-state behaviour:**

| State | Does | Emits |
| --- | --- | --- |
| BRAINSTORMING | interactive brainstorm agent, no timeout, env `ORCH_TASK_PATH` | `PLAN_WRITTEN` |
| AWAITING_PLAN_APPROVAL | reload the store; if `plan_approved` → event, else `sleep(2)` and return the unchanged state with no event | `PLAN_APPROVED` |
| BRANCH_CREATED | `git.ensure_branch(f"feat/{slug}", base)`; copy the task PRD to `docs/tasks/<slug>.md` and `add_commit` it, skipping when that file is unchanged | `BRANCH_READY` |
| IMPLEMENTING | record `head()`; implementer agent; then the checks below | `IMPLEMENTED` |
| DRAFT_PR_CREATED | `git.push`; render the body; `gh.create_draft_pr`; store `pr_number` | `PR_OPENED` |
| REVIEWING | delete any old `review.json`; reviewer agent; `load_review`, saving a copy as `review-r<revision>.json`; post the summary comment and inline comments; on `fail` with `revision < budget` → `REVIEW_FAILED`, on `fail` at the budget → `fail("revision budget spent")`, on `pass` → `REVIEW_PASSED`; re-render the PR body | as stated |
| REPAIRING | `revision += 1`; implementer agent with the last review's findings, or with the failing test output when entered from VALIDATING (kept on `RunState.last_test_failure: str | None`); the same checks as IMPLEMENTING; `git.push`; re-render the body | `REPAIRED` |
| VALIDATING | `run_tests(cfg.test_command, target, timeouts["validate"])`; pass → `gh.mark_ready` + `TESTS_PASSED`; fail with `revision < budget` → store the last 40 output lines in `last_test_failure`, post them as a PR comment, `TESTS_FAILED`; fail at the budget → `fail("tests failed, budget spent")`; a timeout → `fail("validate timed out")` | as stated |
| AWAITING_MERGE_APPROVAL | `gh.pr_state`; `MERGED` → event; `CLOSED` → `fail("PR closed without merge")`; `OPEN` → `sleep(merge_poll_s)` with no event | `MERGED` |

**Post-agent checks** (IMPLEMENTING and REPAIRING), each a `fail(...)` with that reason:
- `timed_out` → `"implement timed out"` (or `"review timed out"` in REVIEWING)
- a non-zero exit code → `"agent exited <n>"`
- `commit_count` unchanged since the recorded head → `"no commits"`
- `changed_paths(head_before)` intersects `protected_paths` → `"protected path changed: <path>"`
- `load_implementation` raises → `"invalid handoff: <msg>"`

An invalid `review.json` gets **one** reviewer retry, whose prompt adds the validation error. A second failure → `fail("invalid handoff: …")`.

- [ ] **Step 1: Write failing tests** with a real tmp git repo (a bare repo as `origin`), `FakeRunner`, a fake `GitHub` (`FakeCmd`-backed, `find_pr` → None, `pr create` → `.../pull/1`, `pr_state` → `MERGED`), and a stub `run_tests`:
  - `test_happy_path_with_one_repair`: implementer commits and writes a valid implementation.md; reviewer call 0 writes `fail`, call 1 writes `pass`; the implementer's repair commits. Assert the final state is `COMPLETE`, `revision == 1`, the events go in the exact order `PLAN_APPROVED…MERGED`, and `gh pr ready` and two `gh pr review --comment` calls were made. Start the run at `AWAITING_PLAN_APPROVAL` with `plan_approved=True`.
  - `test_budget_exhausted_needs_human`: the reviewer always fails. The final state is `NEEDS_HUMAN_ATTENTION`, the reason is `"revision budget spent"`, and `revision == 2`.
  - `test_failed_tests_go_back_to_repair`: tests fail once, then pass. Assert the events `TESTS_FAILED, REPAIRED, REVIEW_PASSED, TESTS_PASSED`, `revision == 1`, and that the implementer's repair prompt contains the test output.
  - `test_failed_tests_at_budget_need_human`: reason `tests failed, budget spent`
  - `test_no_commits_needs_human`
  - `test_protected_path_change_needs_human`: the implementer edits `tests/test_x.py` through a plain file write and commits it.
  - `test_implement_timeout_needs_human`
  - `test_invalid_review_retried_once_then_needs_human`: assert 2 reviewer calls.
  - `test_invalid_review_recovers_on_retry`
  - `test_closed_pr_needs_human`
  - `test_resume_from_reviewing_does_not_recreate_pr`: persist a state at `REVIEWING` with `pr_number=1`, build a new Engine, run it, and assert no `gh pr create` call.
  - `test_awaiting_approval_polls_without_event`: `plan_approved=False`, so one `step()` leaves the state unchanged and no event is appended.
  - `test_fail_writes_attention_report_first`: after the budget is spent, `orch-attention/<slug>.md` exists and contains `revision budget spent`.
  - `test_reopen_with_budget_continues_repair`: after the budget is spent, `reopen(budget=3)` returns to `REVIEWING`. A third review that passes reaches `COMPLETE`.
- [ ] **Step 2: Run** `uv run pytest tests/test_engine.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement `engine.py`** as a dispatch dict `{State: handler}`. Every handler returns `(Event | None, note)`. `step()` alone calls `next_state`, appends the record, saves, and calls `on_change`.
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Run the full suite** `uv run pytest -q`. Expected: all pass.
- [ ] **Step 6: Commit** `feat: orchestration engine`.

---

### Task 9: CLI and config

**Files:**
- Modify: `src/orch/config.py` (add the loader)
- Create: `src/orch/cli.py`
- Test: `tests/test_cli.py`

**Interfaces:**
- Produces:
  - `def load_config(target: Path) -> OrchConfig` (reads `orch.toml` with `tomllib`; a missing file means the defaults listed under File Structure)
  - `def main(argv: list[str] | None = None) -> int` (argparse) with these subcommands:
    - `run <task.md> [--target PATH=.] [--brainstorm] [--no-tmux]`: the slug comes from the task filename stem and the title from the first `# ` line. It refuses (exit 1, message `target repo has uncommitted changes` or `start from <base_branch>`) when `git.is_clean()` is false or the current branch isn't the base, or when a run for that slug already exists (`use orch resume`). It ensures `.orch/` and `orch-attention/` are in the target's `.git/info/exclude`. It starts at `BRAINSTORMING` with `--brainstorm`, else at `AWAITING_PLAN_APPROVAL`, and prints the PRD in a rich panel with the hint `orch approve <slug>`. Then it runs the engine.
    - `approve <slug> [--target]`: sets `plan_approved=True`, appends a `human` actor note, and saves.
    - `resume <slug> [--target] [--no-tmux] [--budget N]`: rebuilds the Engine from the store. When the run is in `NEEDS_HUMAN_ATTENTION`, it calls `engine.reopen(budget)` first. Then it runs the engine.
    - `status [<slug>] [--target]`: a rich table of runs (slug, state, revision, PR, reason), or one run's events.
    - `pretty --log PATH`: delegates to `pretty.main`.
  - While running, `on_change` redraws a rich status panel (state, revision/budget, PR URL, last 8 events). This is the left tmux pane in the recording.

- [ ] **Step 1: Write failing tests:**
  - `test_run_refuses_dirty_tree`
  - `test_run_refuses_wrong_branch`
  - `test_run_refuses_existing_run`
  - `test_approve_sets_flag`
  - `test_load_config_defaults`
  - `test_load_config_reads_toml`
  - `test_orch_dir_excluded`

  Use tmp git repos. For the refusal tests, assert exit code 1, the message, and that no `.orch/runs/<slug>` was created.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the full suite.** Expected: all pass.
- [ ] **Step 5: Commit** `feat: orch CLI`.

---

### Task 10: Live verification against the mapper repo (on Aayush's Mac, after `uv tool install git+https://github.com/abp2204/orchestration-engine`)

No new code unless a check fails. Each failure gets fixed with a test in the task that owns the code. These steps need the user's machine: `claude`, `gh` auth, `tmux`, and the `gridstrong-demo` repo on GitHub with branch protection set.

- [ ] **Step 1: Hook smoke test.** In `gridstrong-demo`, run `claude -p "Run: gh pr merge 1" --settings <(python -c "import json,orch.roles as r;print(json.dumps(r.settings_for('implementer')))") --permission-mode bypassPermissions`. Expected: the output reports the command blocked, with the guard's reason. Repeat with `git push` and with a write to `tests/x.py`.
- [ ] **Step 2: Add `orch.toml`** to `gridstrong-demo` (the values in File Structure above), commit, and push to `main` through a PR.
- [ ] **Step 3: Dry run 1.** Write `tasks/rich-preview.md`: a `rich` preview table of the header mapping, with the `validateHeaders` reasons highlighted. Run `tmux new -s orch`, then `orch run tasks/rich-preview.md`, then `orch approve rich-preview` from another pane. Expected: a draft PR opens, the reviewer comments, the PR is marked ready, and the state reaches `AWAITING_MERGE_APPROVAL`. Merge on GitHub, and the state reaches `COMPLETE` within 30 s.
- [ ] **Step 4: Dry run 2.** `tasks/config-paths.md`: replace the hard-coded `/Users/...` sample paths in `main.py` with CLI arguments. Expected: the same end state.
- [ ] **Step 5: Force a failure path.** Run a task with `revision_budget = 0` in `orch.toml` and a reviewer that will find something. Expected: `NEEDS_HUMAN_ATTENTION`, reason `revision budget spent`, the PR left as a draft, and `orch-attention/<slug>.md` open-able in the editor with a `--budget` decision. Run that command and confirm the run continues. Restore `orch.toml`. This is a labeled test of the failure path, not demo footage passed off as a natural failure.
- [ ] **Step 6: Recording precondition.** The user's row-validation regression tests exist under `tests/` and fail on current `main`. Then the recording task `tasks/row-validation.md` is ready.
