# orchestration-engine

`orch` takes one approved task to one documented pull request. It runs headless Claude Code
agents (an implementer and an independent reviewer) through a state machine that only the
orchestrator controls. Agents reason and edit. The orchestrator moves the state, git holds the
history, and you make the decisions: approving the plan and merging.

## Install (once, works from any folder)

```bash
uv tool install git+https://github.com/abp2204/orchestration-engine
```

Needs `git`, `gh` (logged in), `tmux`, and `claude` (Claude Code) on PATH.

## Use it in any repo

```bash
cd ~/some/project            # any git repo, clean, on its base branch
tmux new -s orch             # optional: agents get their own live panes
orch run tasks/my-task.md    # or: orch run tasks/idea.md --brainstorm
orch approve my-task         # from another pane, once you've read the plan
```

The run then goes through these steps:

1. It creates the branch `feat/my-task`.
2. The implementer agent works and commits.
3. The orchestrator pushes and opens a draft PR.
4. The reviewer agent reads `gh pr diff`, runs the tests, and writes `review.json`. The orchestrator posts that review on the PR.
5. If the review fails, the implementer repairs on the same branch, up to the revision budget.
6. Your test command runs. If the tests fail, the run goes back to repair while budget remains.
7. The PR is marked ready, and you review and merge it on GitHub.

If anything goes wrong (a timeout, a bad handoff, no commits, a protected file touched, the
budget spent, a `gh` failure), the run stops in `NEEDS_HUMAN_ATTENTION`. It writes
`orch-attention/<task>.md` with what happened, the evidence, and the commands for each decision,
such as `orch resume my-task --budget 3`.

Every PR body opens with a **Reviewer guide**. It lists the files to read in order, with why and the size
of each change, from the implementer's required `## Reading order`. After a repair, it also shows what changed
since the failed review. Read it next to the VS Code GitHub Pull Requests extension and mark each file
viewed as you go.

Other commands: `orch status [task]`, `orch resume <task>`.

## Enforcement

Agents never control workflow transitions. Each agent runs with a Claude Code `PreToolUse` hook
(`orch.guard`) that blocks the following, no matter what the prompt says:

- `gh pr merge`, `gh pr ready`, `gh pr close`, `gh pr review --approve`, and merges through `gh api`
- `git push`, `checkout`, `switch`, `rebase`, and `reset --hard`
- commits by the reviewer, and edits to protected paths or orchestrator state

The check also catches compound commands such as `cd x && gh pr merge`, `bash -c '…'` and
`$( … )`. After every agent step, a git diff check catches protected files changed through the shell.

## Per-project config: `orch.toml` (optional)

```toml
base_branch = "main"
test_command = ["uv", "run", "pytest", "-q"]
protected_paths = ["tests/"]          # the implementer may not change these
review_context = []                   # reference files the reviewer checks the diff against
revision_budget = 2

[timeouts]                            # seconds
implement = 1200
review = 600
validate = 300
```

State, logs and handoffs live in `.orch/` inside the target repo. That folder and
`orch-attention/` are added to `.git/info/exclude`, so they never land in a PR.

## Develop

```bash
uv sync && uv run pytest -q
```
