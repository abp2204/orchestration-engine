# orch

**Give it one approved task. Get back one tested, reviewed pull request.**

`orch` is a Python CLI that runs a small team of Claude Code agents (QA, implementer, reviewer) through a state machine that only the orchestrator controls. Agents write code and tests. The orchestrator moves the work forward, git holds the history, and a person makes exactly two calls, approving the plan and merging the PR.

**[Replay a real run in the browser](https://abp2204.github.io/orchestration-engine/)** · **[See a PR orch produced](https://github.com/abp2204/orch-test/pull/2)** · **[Usage guide](docs/usage.md)**

[![Replay of a real orch run, showing the run state on the left and the agent at work on the right](docs/demo.png)](https://abp2204.github.io/orchestration-engine/)

## Why I built it

Coding agents are good at writing code and bad at knowing when they are done. Left alone they rewrite the tests to pass, merge their own work, or drift away from what you asked for. I wanted the speed of agents with the controls of a normal engineering team, where tests come before code, review is independent, and nobody approves their own PR.

So orch treats the agents as workers and keeps every workflow decision in plain Python.

- **Tests first, written by someone else.** A QA agent turns each acceptance criterion into tests before any code exists. The agent that wrote the plan with you checks those tests against what you meant. The implementer then has to make them pass and is blocked from editing them.
- **Independent review.** The reviewer runs in its own Claude Code conversation, reads `gh pr diff`, runs the tests and posts a structured review on the PR. A failed review sends the work back for repair within a set budget.
- **Hard guardrails, not prompt instructions.** A `PreToolUse` hook (`orch.guard`) blocks `gh pr merge`, `git push`, `rebase`, `reset --hard`, edits to protected paths and writes to orchestrator state for every agent, including inside `bash -c`, `$( … )` and chained commands. After each step a git diff check catches anything that slipped through the shell.
- **A PR a human can review fast.** Every PR opens with a reviewer guide that lists the files in reading order, why each one matters and how big the change is.
- **Stops loudly.** Timeouts, a spent budget, a touched protected file or a `gh` failure all land the run in `NEEDS_HUMAN_ATTENTION` with a written report of what happened and the exact commands to continue.

## What a run looks like

```mermaid
flowchart LR
    A[Task file] --> B[Brainstorm plan]
    B -->|you approve| C[Branch]
    C --> D[QA writes tests]
    D --> E{Planner reviews tests}
    E -->|rejected| D
    E -->|approved| F[Implementer]
    F --> G[Draft PR]
    G --> H{Reviewer}
    H -->|fail| I[Repair]
    I --> H
    H -->|pass| J{Test command}
    J -->|fail| I
    J -->|pass| K[PR ready]
    K -->|you merge| L[Done]
```

In tmux every agent is a live Claude Code session in its own pane. You can watch it work, type to steer it, and scroll back afterward. Once orch moves on, a turn lock stops that pane from running commands or editing files, so nothing said to an old agent can change the branch behind orch's back.

## Proof from a real run

[orch-test PR #2](https://github.com/abp2204/orch-test/pull/2) added an animated wave to a small terminal program. From the approved task to a merged PR took about 28 minutes.

| Step | Result |
|---|---|
| QA agent | 8 test files and helpers, including a terminal emulator to check ANSI output, written before any code |
| Implementer | 92 lines added to `ascii_art.py`, with the QA tests untouched |
| Reviewer | Passed on the first round after running 256 tests and 1,530 subtests |
| Human | Approved the plan and merged the PR |

## Quick start

```bash
uv tool install git+https://github.com/abp2204/orchestration-engine
cd ~/some/project            # any git repo with a clean working tree
orch doctor                  # checks git, gh login, claude login and config
tmux new -s orch
orch run tasks/my-task.md    # or add --brainstorm to shape the plan with an agent first
```

Needs `git`, `gh` (logged in), `tmux`, and `claude` (Claude Code) on PATH. Per-project settings, every command and the tmux controls are in the [usage guide](docs/usage.md).

## How the code is organised

| Module | Job |
|---|---|
| `states.py` | The state machine. 14 states, one transition table, and the only place a run can change state |
| `engine.py` | Drives a run from one state to the next and decides what each failure means |
| `runners.py` | Starts Claude Code headless or in tmux panes and resumes each role's own conversation across rounds |
| `guard.py` | The `PreToolUse` hook that decides what each role may run or edit |
| `handoffs.py`, `signals.py` | The files agents hand back (`implementation.md`, `review.json`) and how orch knows a turn is over |
| `pr_body.py` | Builds the reviewer guide and acceptance checklist on every PR |
| `gitops.py` | Branches, pushes, PRs and reverts, all through `git` and `gh` |
| `attention.py` | Writes the stop report with evidence and next commands |

About 3,500 lines of source and 3,000 lines of tests. `uv sync && uv run pytest -q` runs 316 tests with fake agents, so no API key is needed.

## Next improvements

- **Parallel runs.** Run several independent tasks at once in separate git worktrees, with one orch pane showing all of them.
- **Cost and token reporting.** Record what each role spent per round and print it on the PR, so a team can see what a feature cost.
- **More agent backends.** The runner talks to Claude Code today. A small adapter layer would let the same state machine drive other coding agents.
- **Issue tracker intake.** Start a run from a GitHub or Linear issue and post progress back to it.
- **Hosted mode.** Run the same loop in CI from a label on an issue, with the human approvals done in the PR.

## Develop

```bash
uv sync && uv run pytest -q
```
