# orchestration-engine

`orch` takes one approved task to one documented pull request. It runs Claude Code agents (an
implementer and an independent reviewer) through a state machine that only the orchestrator
controls. In tmux, every agent is a live Claude Code session in its own pane that you can watch
and type into. Agents reason and edit. The orchestrator moves the state, git holds the
history, and you make the decisions: approving the plan and merging.

## Install (once, works from any folder)

```bash
uv tool install git+https://github.com/abp2204/orchestration-engine
```

Needs `git`, `gh` (logged in), `tmux`, and `claude` (Claude Code) on PATH.

## Use it in any repo

```bash
cd ~/some/project            # any git repo with a clean working tree
orch doctor                  # preflight: git, remote, gh login, claude login, orch.toml
tmux new -s orch             # recommended: every agent gets a live pane you can type into
orch run tasks/my-task.md    # pick a branch (Enter = new one), or: orch run tasks/idea.md --brainstorm
y                            # typed in the orch pane: approve the plan (or: orch approve my-task)
```

The run is named after the task's `# Title` (`# Row-level validation` becomes `row-level-validation`,
branch `feat/row-level-validation`). Running the same task file again after its run is merged or
cancelled just works: the new run is `row-level-validation-2` and its branch starts from an
up-to-date `main` (orch fast-forwards it from GitHub first). Anywhere a command takes a run name
you can also pass the task file.

`orch run` asks which branch to work on: Enter for a new branch, a number for an existing branch
(most recent first), or type a new name. `--branch NAME` skips the question.

The run then goes through these steps:

1. It creates the branch `feat/my-task`.
2. A QA agent writes tests for every acceptance criterion, before any code exists, and commits
   them under `protected_paths`. orch runs them (they should fail: nothing is built yet).
3. The brainstorm agent, which wrote the plan with you, reviews those tests in its own pane and
   conversation, so it judges them against what you meant, not just what was written. If it
   rejects them, QA rewrites them with its findings, up to `test_review_budget` (2) times.
4. The implementer agent makes the approved tests pass and commits. It can't change them.
5. The orchestrator pushes and opens a draft PR.
6. The reviewer agent reads `gh pr diff`, runs the tests, and writes `review.json`. The orchestrator posts that review on the PR.
7. If the review fails, the implementer repairs on the same branch, up to the revision budget.
8. Your test command runs. If the tests fail, the run goes back to repair while budget remains.
9. The PR is marked ready, and you review and merge it on GitHub.

You approve twice: the plan, and the merge. Everything between is agents, each in its own pane.
Set `qa_agent = false` in `orch.toml` to skip steps 2 and 3 (for a repo whose tests you write
yourself). If the test command collects no tests at all, a run without QA still passes, with a
"no tests ran" comment on the PR; with QA it stops, because QA's tests should be there.

### Agents keep their context across rounds

Each role has one Claude Code conversation per run, stored in the run's `state.json`. When a role
works again (QA after its tests were rejected, the implementer repairing, the reviewer re-reviewing,
brainstorm after a replan or to review tests), orch resumes that conversation (`claude --resume`),
so the agent remembers what it tried and why. The round's instructions arrive as a new message in
it, and its pane label says `(resumed)`. The reviewer keeps its own conversation, separate from the
implementer's, so its review stays independent. Each round's feedback is also written to
`.orch/runs/<task>/handoffs/feedback/` and put in the prompt, so if Claude Code no longer has the
conversation, a fresh one starts with everything it needs.

If anything goes wrong (a timeout, a bad handoff, no commits, a protected file touched, the
budget spent, a `gh` failure), the run stops in `NEEDS_HUMAN_ATTENTION`. It writes
`orch-attention/<task>.md` with what happened, the evidence, and the commands for each decision,
such as `orch resume my-task --budget 3`.
In tmux, orch stays open in its pane after stopping: type `y` there to continue (the same as
`orch resume`), `accept` to accept a fix you committed yourself, or `q` to quit. On resume, if the
implementer had already committed its work and written its handoff (it stopped for something
else, like a stray file), orch goes straight on to the PR instead of running the implementer again.
Uncommitted edits to other tasks' markdown files (the next task's plan, say) never stop a run;
orch leaves them alone and notes them in the timeline.

Every PR body opens with a **Reviewer guide**. It lists the files to read in order, with why and the size
of each change, from the implementer's required `## Reading order`. After a repair, it also shows what changed
since the failed review. Read it next to the VS Code GitHub Pull Requests extension and mark each file
viewed as you go.

| Command | What it does |
|---|---|
| `orch status [run]` | All runs, or one run's panel |
| `orch resume <run>` | Continue a paused or stopped run (switches to its branch for you) |
| `orch replan <run>` | Back to brainstorming, from any step |
| `orch cancel <run> [--clean]` | Stop a run for good; `--clean` also closes its PR and deletes its branch |
| `orch rerun <run>` | Start the task over as a new run (cancels the old one if it's still open) |
| `orch revert <run>` | Undo a merged run: opens a PR that reverts its merge commit, for you to merge |
| `orch doctor` | Check everything a run needs before you start |
| `orch agents [next\|prev\|N]` | List the open agents, or show another one on the right (`view one\|all` switches layout) |
| `orch tips [on\|off]` | Show or hide the tmux tips in the orch pane; remembered across runs (`~/.config/orch/settings.json`) |
| `orch help` | Every command with one line each (also: type `help` in the orch pane, or run bare `orch`) |

**Ctrl-C** in the orch pane pauses the run: agents are interrupted (their panes stay), the run
keeps its state, and orch prints the resume, replan and cancel commands. A paused implementer's
uncommitted changes are kept, and the next implementer round is told to keep what fits and commit.

## Watching and steering agents (tmux)

The orch pane on the left shows the state, the recent events, and a tmux cheat sheet. Each agent
gets its own pane on the right, labelled on its border (`implementer r0 - working`, `reviewer r1 -
done (pane stays open)`). One pane per role: a new round of the same role restarts that pane.

**One agent at a time.** The orch pane stays on the left and one agent shows on the right; the
agent that starts working comes to the front. The others keep running in a background tmux window
called `agents`. The orch pane's **Agents open** list shows every agent and which one is showing
(`▶`). To switch:

- **Ctrl-b Tab** next agent, **Ctrl-b Shift-Tab** previous (if your cursor is in the agent pane,
  it follows the new agent; from the orch pane it stays put)
- type `next`, `prev`, or a number from the list in the orch pane
- `orch agents [next|prev|N]` from another terminal in the same tmux session

`view all` (in the orch pane) or `orch agents view all` puts every agent side by side again;
`view one` goes back. The choice is remembered.

- **Steer** an agent by typing into its pane while it works. What you type is logged and shows on
  the PR ("Human steered the implementer: …"), and it resets that step's timeout.
- **Done** means the agent wrote its handoff file (`implementation.md`, `review.json`) during its
  turn and then stopped (Claude Code's `Stop` hook). Typing to an agent never ends its step, and an
  agent that stops without a handoff is asked once to finish or to ask you its question plainly.
- **Turn lock.** Panes stay open after the agent is done so you can scroll back and ask it
  questions, but once orch moves on, that agent can't run commands or edit files (the `PreToolUse`
  hook checks `.orch/runs/<task>/turn.json`). It can still read and answer. Nothing you say to an
  old pane can change the branch behind orch's back.
- **Approve** by typing `y` in the orch pane. During `--brainstorm`, the brainstorm pane stays open
  and editable until you approve, so you can keep refining the plan.
- **Cancel** by typing `cancel` in the orch pane, or `orch cancel <task>`.
- **Tips and help**: type `tips` in the orch pane to hide or show the tmux tip sheet (it stays that
  way for later runs), and `help` to list every command.
- **Replan** by typing `replan` in the orch pane, or `orch replan <task>` from any terminal (it also
  reopens a run that stopped in `NEEDS_HUMAN_ATTENTION`). orch interrupts the working agent, locks
  it, and reopens the brainstorm pane with the current plan. After you approve again, the
  implementer updates the existing work on the same branch and PR, with a fresh revision budget.
  The previous plan's reviews are archived under `.orch/runs/<task>/handoffs/plan-N/`.

The first time Claude Code opens a folder it asks whether you trust it. If that dialog appears in
an agent pane, pick "Yes, I trust this folder"; orch waits. Running `claude` in the repo once
beforehand avoids it.

Without tmux (`--no-tmux`), the implementer and reviewer run headless (`claude -p`) and print to
the terminal. Set `interactive_agents = false` in `orch.toml` to get headless panes in tmux too.

## Enforcement

Agents never control workflow transitions. Each agent runs with a Claude Code `PreToolUse` hook
(`orch.guard`) that blocks the following, no matter what the prompt says:

- `gh pr merge`, `gh pr ready`, `gh pr close`, `gh pr review --approve`, and merges through `gh api`
- `git push`, `checkout`, `switch`, `rebase`, and `reset --hard`
- commits by the reviewer, and edits to protected paths or orchestrator state
- any command or edit by an agent whose turn is over (the turn lock above)

The check also catches compound commands such as `cd x && gh pr merge`, `bash -c '…'` and
`$( … )`. After every agent step, a git diff check catches protected files changed through the shell.

## Per-project config: `orch.toml` (optional)

```toml
base_branch = "main"
test_command = ["uv", "run", "pytest", "-q"]
protected_paths = ["tests/"]          # the implementer may not change these
review_context = []                   # reference files the reviewer checks the diff against
revision_budget = 2
qa_agent = true                       # a QA agent writes the tests first; brainstorm approves them
test_review_budget = 2                # times QA may rewrite rejected tests before orch asks you
interactive_agents = true             # in tmux: live sessions you can type into

[timeouts]                            # seconds
implement = 1200
review = 600
validate = 300
write_tests = 1200
test_review = 900
```

With `qa_agent` on, `protected_paths` is where QA writes its tests: QA may write only there, and
the implementer may write anywhere but there.

State, logs and handoffs live in `.orch/` inside the target repo. That folder and
`orch-attention/` are added to `.git/info/exclude`, so they never land in a PR. So are test caches
(`__pycache__/`, `.pytest_cache/`, …), so a reviewer that runs the tests doesn't leave the tree dirty.

## Develop

```bash
uv sync && uv run pytest -q
```
