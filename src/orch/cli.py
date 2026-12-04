"""`orch` command line. Runs against the git repo in the current folder unless --target is given."""

import argparse
import os
import re
import sys
import time
from pathlib import Path

from rich.console import Console, Group
from rich.panel import Panel
from rich.markdown import Markdown
from rich.table import Table

from orch import agentview, pretty
from orch import settings as user_settings
from orch.config import OrchConfig, load_config
from orch.engine import Engine, other_task_docs
from orch.gitops import CmdError, Git, GitHub
from orch.runners import SubprocessRunner, TmuxRunner
from orch.states import FINISHED, State
from orch.store import RunState, RunStore, all_runs, next_run_id, run_dir_for, slugify

console = Console()
err = Console(stderr=True)
EXCLUDES = (".orch/", "orch-attention/",
            # caches that running tests leaves behind; never part of a change, and they would
            # otherwise trip the "agent left uncommitted changes" check
            "__pycache__/", "*.py[cod]", ".pytest_cache/", ".mypy_cache/", ".ruff_cache/")
STYLE = {State.COMPLETE: "green", State.NEEDS_HUMAN_ATTENTION: "bold red",
         State.AWAITING_PLAN_APPROVAL: "bold blue", State.AWAITING_MERGE_APPROVAL: "bold blue",
         State.CANCELLED: "dim"}


def _fail(msg: str) -> int:
    err.print(f"[red]orch:[/] {msg}")
    return 1


def _repo_root(path: str) -> Path:
    """The top of the git repo containing `path` (falls back to the path itself)."""
    p = Path(path).resolve()
    try:
        return Path(Git(p).cmd(["git", "rev-parse", "--show-toplevel"], p).strip())
    except (CmdError, OSError):
        return p


def _ensure_excluded(target: Path, extra: tuple[str, ...] = ()) -> None:
    excl = Path(Git(target).cmd(["git", "rev-parse", "--git-path", "info/exclude"], target).strip())
    excl = excl if excl.is_absolute() else target / excl
    excl.parent.mkdir(parents=True, exist_ok=True)
    have = excl.read_text().splitlines() if excl.exists() else []
    missing = [e for e in (*EXCLUDES, *extra) if e not in have]
    if missing:
        with excl.open("a") as f:
            f.write(("\n" if have and have[-1] else "") + "\n".join(missing) + "\n")


PANEL_WIDTH = 76

TMUX_TIPS = """[bold]tmux[/] (press Ctrl-b, let go, then the key)
  Tab   next agent          ⇧Tab  previous agent
  ←↑→↓  move to a pane      z  zoom pane in/out    [  scroll (q quits)
  %  "  split side/below    c  new window          n  next window
  d     detach (back in: tmux attach)              x  close a pane"""

ORCH_KEYS = ("[bold]Type here[/] + Enter:  [bold]y[/] approve/continue · [bold]next[/] agent · [bold]replan[/] · "
             "[bold]cancel[/] · [bold]tips[/] show/hide tmux tips · [bold]help[/] · Ctrl-C pause")

# (command, one line) for `orch help` and `help` in the orch pane
SHELL_COMMANDS = [
    ("orch run <task.md> [--brainstorm] [--branch B]", "start a run (asks which branch; --brainstorm writes the task with you)"),
    ("orch approve <run>", "approve the plan"),
    ("orch status [run]", "list runs, or show one"),
    ("orch resume <run> [--budget N] [--accept]", "continue a paused or stopped run"),
    ("orch replan <run>", "go back to brainstorming, from any step"),
    ("orch cancel <run> [--clean]", "stop a run for good (--clean closes its PR, deletes its branch)"),
    ("orch rerun <run>", "start the task over as a new run"),
    ("orch revert <run>", "undo a merged run with a revert PR"),
    ("orch doctor", "check git, GitHub, Claude Code and orch.toml"),
    ("orch tips [on|off]", "show or hide the tmux tips in the orch pane (remembered)"),
    ("orch agents [next|prev|N]", "list the open agents, or show another one on the right (inside tmux)"),
    ("orch agents view one|all", "one agent at a time on the right (default), or all side by side (remembered)"),
    ("orch help", "this list"),
]
PANE_COMMANDS = [
    ("y", "approve the plan; or, when the run has stopped, continue it (orch resume)"),
    ("accept", "when stopped: accept your own committed fix (orch resume --accept)"),
    ("replan", "back to brainstorming"),
    ("cancel", "stop this run for good"),
    ("next / prev", "show the next / previous agent on the right (same as Ctrl-b Tab / Ctrl-b Shift-Tab)"),
    ("1, 2, 3 …", "show that agent from the Agents open list"),
    ("view all / view one", "all agents side by side, or back to one at a time (remembered)"),
    ("tips", "show/hide the tmux tips (remembered)"),
    ("help", "this list"),
    ("q", "when stopped: quit orch (resume later with orch resume <run>)"),
    ("Ctrl-C", "pause; resume later with orch resume <run>"),
]


def _help_panel(in_pane: bool = False) -> Panel:
    t = Table(box=None, show_header=False, padding=(0, 1))
    if in_pane:
        t.add_row("[bold cyan]Type in this pane[/]", "")
        for cmd, what in PANE_COMMANDS:
            t.add_row(f"  [bold]{cmd}[/]", what)
        t.add_row("", "")
        t.add_row("[bold cyan]From any terminal[/]", "")
    for cmd, what in SHELL_COMMANDS:
        t.add_row(f"  [bold]{cmd}[/]" if in_pane else f"[bold]{cmd}[/]", what)
    t.add_row("", "")
    t.add_row("[dim]<run>[/]", "[dim]a run name (see orch status) or its task file[/]")
    return Panel(t, title="orch commands", border_style="cyan", width=min(console.width, 120))

WORKING = {State.BRAINSTORMING: "brainstorm", State.IMPLEMENTING: "implementer", State.REPAIRING: "implementer",
           State.REVIEWING: "reviewer", State.WRITING_TESTS: "QA agent",
           State.REVIEWING_TESTS: "brainstorm agent (reviewing QA's tests)"}


def _hint(st: RunState, live: bool) -> str:
    here = "type [bold]y[/] here" if live else f"run [bold]orch approve {st.slug}[/]"
    if st.state == State.BRAINSTORMING:
        return f"[blue]Talk to the brainstorm agent in its pane. When the task looks right, {here}.[/]"
    if st.state == State.AWAITING_PLAN_APPROVAL:
        return (f"[blue]Review the plan in {st.task_path} (if a brainstorm pane is open you can keep refining "
                f"it there). To approve, {here}.[/]")
    if st.state in WORKING:
        return (f"[yellow]The {WORKING[st.state]} is working. Type into its pane to steer it; "
                f"orch logs what you say on the PR.[/]")
    if st.state == State.AWAITING_MERGE_APPROVAL:
        return "[blue]Ready for your review on GitHub. Merge when satisfied.[/]"
    if st.state == State.NEEDS_HUMAN_ATTENTION:
        if live:
            return (f"[red]See orch-attention/{st.slug}.md for what to decide.[/] When it's sorted, type "
                    f"[bold]y[/] here to continue ([bold]accept[/] if you committed a fix yourself). Or "
                    f"[bold]replan[/], [bold]cancel[/], or [bold]q[/] to quit orch.")
        return (f"[red]See orch-attention/{st.slug}.md for what to decide.[/] Then continue: "
                f"[bold]orch resume {st.slug}[/]. Or change the plan: "
                f"[bold]orch replan {st.slug}[/], or drop it: [bold]orch cancel {st.slug}[/]")
    if st.state == State.COMPLETE:
        return (f"[green]Merged.[/] Undo it: [bold]orch revert {st.slug}[/]. "
                f"Do the task again: [bold]orch run {st.task_path}[/]")
    if st.state == State.CANCELLED:
        return f"[dim]Cancelled.[/] Start the task over: [bold]orch rerun {st.slug}[/]"
    return ""


def _agents_table(ags: list) -> Group:
    """The "Agents open" list in the orch pane: which agents exist and which one is on the right."""
    t = Table(box=None, show_header=False, padding=(0, 1))
    for i, a in enumerate(ags, 1):
        mark = "[bold green]▶[/]" if a.shown else " "
        label = f"[bold]{a.label[:56]}[/]  [green](showing)[/]" if a.shown else a.label[:56]
        t.add_row(f"{mark} [bold]{i}[/]", label)
    tip = "[dim]Ctrl-b Tab, or type next or a number, to switch[/]" if len(ags) > 1 else ""
    return Group(f"[bold]Agents open[/] [dim]({len(ags) or 'none yet'})[/]", t, tip)


def _status_panel(st: RunState, store: RunStore, budget: int, live: bool = False,
                  test_budget: int | None = None, agents: list | None = None) -> Panel:
    head = Table.grid(padding=(0, 2))
    head.add_row("State", f"[{STYLE.get(st.state, 'bold yellow')}]{st.state}[/]")
    if test_budget is not None:
        approved = " (approved)" if st.tests_head else ""
        head.add_row("Test rounds", f"{st.test_revision} / {test_budget}{approved}")
    head.add_row("Revision", f"{st.revision} / {budget}")
    head.add_row("Branch", st.branch)
    head.add_row("PR", f"#{st.pr_number}" if st.pr_number else "-")
    if st.reason:
        head.add_row("Reason", f"[red]{st.reason}[/]")
    log = Table(box=None, show_header=False, padding=(0, 1))
    for e in store.events()[-8:]:
        what = f"→ {e.to_state}" if e.from_state != e.to_state else e.event.replace("_", " ").lower()
        log.add_row(f"{e.at:%H:%M:%S}", e.actor, what, e.note[:40])
    parts = [head, "", log, "", _hint(st, live)]
    if agents is not None:
        parts[1:1] = ["", _agents_table(agents)]
    if live:
        parts += ["", ORCH_KEYS]
        if user_settings.load()["tips"]:
            parts += ["", TMUX_TIPS]
    # Capped width: tmux re-wraps a full-width box into broken lines when an agent pane splits it.
    return Panel(Group(*parts), title=f"orch · {st.title}", border_style="cyan",
                 width=min(console.width, PANEL_WIDTH))


def _build_engine(target: Path, store: RunStore, cfg: OrchConfig, no_tmux: bool) -> RunState:
    runner = TmuxRunner() if (os.environ.get("TMUX") and not no_tmux) else SubprocessRunner()
    engine = Engine(target, store, cfg, runner, Git(target), GitHub(target))

    live = isinstance(runner, TmuxRunner)

    import threading
    lock = threading.Lock()  # redrawn from the engine and from the agent watcher in _drive

    def show(st: RunState) -> None:
        with lock:
            ags = _safe_agents(runner) if live else None
            if live:
                console.clear()
            console.print(_status_panel(st, store, engine.budget, live=live,
                                        test_budget=engine.test_budget if cfg.qa_agent else None, agents=ags))

    engine.on_change = show
    return engine


def _safe_agents(runner) -> list:
    try:
        return runner.agents()
    except Exception:  # the list is nice to have; never let it break a redraw
        return []


def _switch_agent(runner, word: str) -> str | None:
    """next / prev / N / view all / view one, typed in the orch pane. Returns a message, if any."""
    main = runner.main
    if word in ("view all", "all"):
        user_settings.set_value("agent_view", "all")
        agentview.show_all(main)
        return None
    if word in ("view one", "one"):
        user_settings.set_value("agent_view", "one")
        agentview.one(main)
        return None
    ags = runner.agents()
    if not ags:
        return "[yellow]No agents open yet.[/]"
    if word.isdigit():
        if not agentview.pick(main, int(word) - 1):
            return f"[yellow]No agent {word}.[/] There are {len(ags)} open."
        return None
    if len(ags) == 1 and any(a.shown for a in ags):
        return "[dim]Only one agent is open.[/]"
    agentview.cycle(main, -1 if word in ("prev", "p", "previous", "back") else 1)
    return None


def _request(store: RunStore, what: str) -> str:
    """Record a human request for the engine to act on between steps. Returns what to tell the user."""
    st = store.load()
    if st.state == State.NEEDS_HUMAN_ATTENTION and what in ("approve", "resume", "accept"):
        store.request("accept" if what == "accept" else "resume")
        return f"[green]Continuing[/] {st.slug}" + (" with your fix." if what == "accept" else ".")
    if what in ("resume", "accept", "quit"):
        if what == "quit" and st.state == State.NEEDS_HUMAN_ATTENTION:
            store.request("quit")
            return "Quitting orch."
        return f"[red]Nothing to {what}:[/] {st.slug} is in {st.state}. Ctrl-C pauses a working run."
    if what == "approve":
        if st.state not in (State.BRAINSTORMING, State.AWAITING_PLAN_APPROVAL):
            return f"[red]Nothing to approve:[/] {st.slug} is in {st.state}."
        target = store.run_dir.parents[2]  # <target>/.orch/runs/<slug>
        if not (target / st.task_path).exists():
            return f"[red]Nothing to approve yet:[/] {st.task_path} hasn't been written."
        store.request("approve")
        return f"[green]Approved[/] {st.slug}."
    if st.state in FINISHED:
        return f"[red]{st.slug} is {st.state.lower()};[/] start the task again with: orch run {st.task_path}"
    if what == "cancel":
        store.request("cancel")
        return f"[yellow]Cancelling {st.slug}[/]: orch stops the current step."
    store.request("replan")
    return f"[green]Replan requested.[/] orch stops the current step and reopens brainstorming for {st.slug}."


AGENT_WORDS = ("next", "n", "prev", "p", "previous", "back", "view all", "view one", "all", "one")


def _pane_command(store: RunStore, line: str, redraw, runner=None) -> None:
    """One line typed into the orch pane while it runs."""
    word = line.strip().lower().removeprefix("orch ").strip()
    word = word.removeprefix("agents ").strip() if word.startswith("agents ") else word
    if runner is not None and (word in AGENT_WORDS or word.isdigit()):
        if msg := _switch_agent(runner, word):
            console.print(msg)
        redraw()
    elif word in ("y", "yes", "approve"):
        console.print(_request(store, "approve"))
    elif word in ("resume", "continue", "c"):
        console.print(_request(store, "resume"))
    elif word == "accept":
        console.print(_request(store, "accept"))
    elif word in ("q", "quit", "exit"):
        console.print(_request(store, "quit"))
    elif word in ("replan", "cancel"):
        console.print(_request(store, word))
    elif word in ("tips", "tips on", "tips off"):
        on = {"tips on": True, "tips off": False}.get(word, not user_settings.load()["tips"])
        user_settings.set_value("tips", on)
        redraw()
    elif word in ("help", "?", "h"):
        console.print(_help_panel(in_pane=True))
    elif word:
        console.print(f"[yellow]Unknown here: {word!r}.[/] Type [bold]help[/] for the commands.")


def _listen(store: RunStore, redraw=lambda: None, runner=None) -> None:
    """The orch pane takes typed commands while it runs (see PANE_COMMANDS)."""
    import threading

    def loop() -> None:
        for line in sys.stdin:
            try:
                _pane_command(store, line, redraw, runner)
            except Exception as e:  # a typo must never take the driver down
                console.print(f"[red]{e}[/]")

    if sys.stdin and sys.stdin.isatty():
        threading.Thread(target=loop, daemon=True).start()


def _watch_agents(runner, redraw, poll_s: float = 1.0) -> None:
    """Redraw the orch pane when the agent list changes: a new agent, a label update, or a switch
    made with Ctrl-b Tab or from another terminal."""
    import threading

    def snap():
        return [(a.pane, a.label, a.shown) for a in _safe_agents(runner)]

    def loop() -> None:
        seen = snap()
        while True:
            time.sleep(poll_s)
            now = snap()
            if now != seen:
                seen = now
                try:
                    redraw()
                except Exception:
                    pass

    threading.Thread(target=loop, daemon=True).start()


def _drive(engine: Engine) -> int:
    store = engine.store
    store.pid_path.write_text(str(os.getpid()))
    for stale in ("resume", "accept", "quit"):  # only meant for an orch that was waiting in its pane
        store.take_request(stale)
    if isinstance(engine.runner, TmuxRunner):
        redraw = lambda: engine.on_change(store.load())
        _listen(store, redraw, engine.runner)
        _watch_agents(engine.runner, redraw)
    try:
        final = engine.run()
        while isinstance(engine.runner, TmuxRunner) and final.state == State.NEEDS_HUMAN_ATTENTION:
            final = _wait_for_human(engine)
            if final is None:
                break
    except KeyboardInterrupt:
        st = store.load()
        console.print(Panel(
            f"orch paused. The run stays in [bold]{st.state}[/]. Agents were interrupted and their panes kept.\n\n"
            f"Continue:       [bold]orch resume {st.slug}[/]\n"
            f"Change plan:    [bold]orch replan {st.slug}[/]\n"
            f"Stop for good:  [bold]orch cancel {st.slug}[/]", title="paused", border_style="yellow",
            width=min(console.width, PANEL_WIDTH)))
        return 130
    finally:
        store.pid_path.unlink(missing_ok=True)
    final = store.load()
    return 0 if final.state == State.COMPLETE else 1


def _wait_for_human(engine: Engine, poll_s: float = 0.5) -> RunState | None:
    """The run stopped for the human. Stay open in the orch pane so typing `y` (or `accept`)
    continues it right there, the same as `orch resume`. replan/cancel work as always; `q` quits.
    Returns the run's state after the next stretch of work, or None to quit."""
    store = engine.store
    while True:
        if store.has_request("cancel") or store.has_request("replan"):
            return engine.run()
        if store.take_request("quit"):
            return None
        accept = store.take_request("accept")
        if accept or store.take_request("resume"):
            st = store.load()
            target = store.run_dir.parents[2]
            if problem := _prepare_resume(target, st, engine.cfg, accept):
                console.print(f"[red]Can't continue yet:[/] {problem}")
                time.sleep(poll_s)
                continue
            engine.reopen(accept=accept)
            return engine.run()
        time.sleep(poll_s)


def _prepare_resume(target: Path, st: RunState, cfg: OrchConfig, accept: bool) -> str | None:
    """Get the repo ready to continue `st`: on its branch, and no stray changes where the next step
    would trip on them. Other tasks' markdown files (say, the next task's plan you're editing) are
    left alone. Returns what's in the way, or None."""
    resume_state = st.failed_from if st.state == State.NEEDS_HUMAN_ATTENTION else st.state
    if resume_state in (State.BRAINSTORMING, State.AWAITING_PLAN_APPROVAL, State.BRANCH_CREATED, None):
        return None
    git = Git(target)
    all_dirty = git.dirty_paths()
    others = other_task_docs(target, st, all_dirty)
    dirty = [p for p in all_dirty if p not in others]
    agent_step = resume_state in (State.IMPLEMENTING, State.REPAIRING, State.WRITING_TESTS) and not accept
    if dirty and not agent_step:
        return (f"the repo has uncommitted changes ({', '.join(dirty[:3])}); commit them "
                "(then continue with accept) or discard them")
    if git.current_branch() != st.branch:
        if all_dirty:
            return f"switch to {st.branch} before resuming (currently on {git.current_branch()})"
        git.switch(st.branch)
        console.print(f"Switched to {st.branch}.")
    if others:
        console.print(f"[dim]Leaving {', '.join(others[:3])} alone (another task's file).[/]")
    if dirty:
        console.print(f"[yellow]Keeping {len(dirty)} uncommitted change(s) from the interrupted round;[/] "
                      "the implementer is told to keep what fits and commit.")
    return None


def _title_of(path: Path) -> str | None:
    if not path.exists():
        return None
    return next((l[2:].strip() for l in path.read_text().splitlines() if l.startswith("# ")), None)


def _unique_branch(git: Git, name: str) -> str:
    n, out = 1, name
    while git.branch_exists(out):
        n += 1
        out = f"{name}-{n}"
    return out


def _pick_branch(git: Git, cfg: OrchConfig, suggested: str) -> str:
    """Interactive picker: Enter for a new branch, a number for an existing one, or type a name."""
    if not (sys.stdin and sys.stdin.isatty()):
        return suggested
    existing = [b for b in git.branches() if b[0] != cfg.base_branch]
    table = Table(box=None, show_header=False, padding=(0, 1))
    table.add_row("[bold]0[/]", f"[green]+ new branch {suggested}[/]", f"from an up-to-date {cfg.base_branch}", "")
    for i, (name, when, subject) in enumerate(existing[:15], 1):
        table.add_row(f"[bold]{i}[/]", name, when, subject[:40])
    console.print(Panel(table, title="Which branch should this run work on?", border_style="blue",
                        width=min(console.width, 110)))
    while True:
        answer = console.input("Branch [Enter = 0, a number, or a new branch name]: ").strip()
        if answer in ("", "0"):
            return suggested
        if answer.isdigit() and 1 <= int(answer) <= min(len(existing), 15):
            return existing[int(answer) - 1][0]
        try:
            git.cmd(["git", "check-ref-format", "--branch", answer], git.repo)
            return answer
        except CmdError:
            console.print(f"[red]{answer!r} isn't a valid branch name.[/]")


def cmd_run(args) -> int:
    target = _repo_root(args.target)
    cfg = load_config(target)
    git = Git(target)
    task = Path(args.task)
    base = Path.cwd() if args.target == "." else target  # relative to where you are, or to --target
    task = (task if task.is_absolute() else base / task).resolve()
    try:
        rel = task.relative_to(target)
    except ValueError:
        return _fail(f"the task file must be inside the repo ({target})")
    if not (target / rel).exists() and not args.brainstorm:
        return _fail(f"task file {rel} not found (use --brainstorm to write it with an agent)")
    try:
        if not git.is_clean():
            return _fail("target repo has uncommitted changes; commit or stash them first")
    except CmdError as e:
        return _fail(f"{target} is not a usable git repo: {e}")
    title = _title_of(target / rel)
    task_slug = slugify(title or rel.stem)
    if not task_slug:
        return _fail(f"can't make a run name from {title or rel.stem!r}; give the task a `# Title`")
    for other in all_runs(target):
        o = other.load()
        if o.task_path == rel.as_posix() and o.state not in FINISHED:
            return _fail(f"this task already has an open run, {o.slug} ({o.state}). Continue it with "
                         f"`orch resume {o.slug}`, or start over with `orch rerun {o.slug}`")
    slug = next_run_id(target, task_slug)
    branch = args.branch or _pick_branch(git, cfg, _unique_branch(git, f"feat/{slug}"))
    if branch == cfg.base_branch:
        return _fail(f"pick a branch other than {cfg.base_branch}; orch never commits to it")
    tracked = True
    try:
        git.cmd(["git", "ls-files", "--error-unmatch", rel.as_posix()], target)
    except CmdError:
        tracked = False
    _ensure_excluded(target, () if tracked else (rel.as_posix(),))
    state = State.BRAINSTORMING if args.brainstorm else State.AWAITING_PLAN_APPROVAL
    store = RunStore(run_dir_for(target, slug))
    store.save(RunState(slug=slug, task_path=rel.as_posix(), title=title or task_slug, state=state,
                        branch=branch, doc_slug=task_slug))
    console.print(f"[green]Run {slug}[/] on branch [bold]{branch}[/]"
                  + (" (existing)" if git.branch_exists(branch) else " (new)"))
    if not args.brainstorm:
        console.print(Panel(Markdown((target / rel).read_text()), title=f"PRD · {rel}", border_style="blue"))
        console.print(f"[blue]Approve with:[/] orch approve {slug}")
    engine = _build_engine(target, store, cfg, args.no_tmux)
    return _drive(engine) if isinstance(engine, Engine) else 0


def _find(args) -> tuple[Path, RunStore] | None:
    """A run by its name, or by its task file (the newest open run of that task, else the newest)."""
    target = _repo_root(args.target)
    store = RunStore(run_dir_for(target, args.slug))
    if store.exists():
        return target, store
    path = Path(args.slug)
    path = (path if path.is_absolute() else Path.cwd() / path).resolve()
    try:
        rel = path.relative_to(target).as_posix()
    except ValueError:
        return None
    runs = [r for r in all_runs(target) if r.load().task_path == rel]
    runs.sort(key=lambda r: (r.load().state not in FINISHED, r.state_mtime()))
    return (target, runs[-1]) if runs else None


_existing = _find


def cmd_approve(args) -> int:
    found = _existing(args)
    if not found:
        return _fail(f"no run named {args.slug}")
    _, store = found
    st = store.load()
    if st.state == State.NEEDS_HUMAN_ATTENTION and not store.orch_alive():
        return _fail(f"{st.slug} has stopped; continue it with: orch resume {st.slug}")
    msg = _request(store, "approve")
    console.print(msg)
    if msg.startswith("[red]"):
        return 1
    if not store.orch_alive():
        console.print(f"orch isn't running for this task; continue with: orch resume {store.load().slug}")
    return 0


def cmd_replan(args) -> int:
    found = _existing(args)
    if not found:
        return _fail(f"no run named {args.slug}")
    target, store = found
    msg = _request(store, "replan")
    console.print(msg)
    if msg.startswith("[red]"):
        return 1
    if store.orch_alive():
        return 0  # the running orch picks it up within a second or two
    _ensure_excluded(target)
    return _drive(_build_engine(target, store, load_config(target), args.no_tmux))


def _clean(target: Path, st: RunState, cfg: OrchConfig) -> None:
    git, gh = Git(target), GitHub(target)
    if st.pr_number:
        try:
            if gh.pr_state(st.pr_number) == "OPEN":
                gh.close_pr(st.pr_number, delete_branch=True)
                console.print(f"Closed PR #{st.pr_number} and deleted its remote branch.")
        except CmdError as e:
            console.print(f"[yellow]Couldn't close PR #{st.pr_number}:[/] {e}")
    if git.branch_exists(st.branch):
        if git.dirty_paths():
            console.print(f"[yellow]Kept branch {st.branch}:[/] the repo has uncommitted changes.")
            return
        if git.current_branch() == st.branch:
            git.switch(cfg.base_branch)
        git.delete_branch(st.branch)
        console.print(f"Deleted local branch {st.branch}; you're on {git.current_branch()}.")


def _cancel(target: Path, store: RunStore, cfg: OrchConfig) -> RunState | None:
    st = store.load()
    if st.state in FINISHED:
        return None
    if store.orch_alive():
        store.request("cancel")
        for _ in range(60):  # the running orch interrupts its agent and cancels within a few seconds
            if store.load().state == State.CANCELLED:
                break
            time.sleep(0.5)
        return store.load()
    return Engine(target, store, cfg, SubprocessRunner(), Git(target), GitHub(target)).cancel()


def cmd_cancel(args) -> int:
    found = _existing(args)
    if not found:
        return _fail(f"no run named {args.slug}")
    target, store = found
    _ensure_excluded(target)
    cfg = load_config(target)
    st = _cancel(target, store, cfg)
    if st is None:
        return _fail(f"{store.load().slug} is already {store.load().state}")
    console.print(f"[green]Cancelled[/] {st.slug}.")
    if args.clean:
        _clean(target, st, cfg)
    else:
        console.print(f"Its branch {st.branch}" + (f" and PR #{st.pr_number}" if st.pr_number else "")
                      + f" are untouched. Remove them with: orch cancel {st.slug} --clean")
    return 0


def cmd_rerun(args) -> int:
    found = _existing(args)
    if not found:
        return _fail(f"no run named {args.slug}")
    target, store = found
    st = store.load()
    if st.state not in FINISHED:
        _cancel(target, store, load_config(target))
        console.print(f"Cancelled {st.slug} ({st.state}); starting the task again.")
    args.task = str(target / st.task_path)
    args.target = str(target)
    return cmd_run(args)


def cmd_revert(args) -> int:
    """Undo a merged run: a revert of its merge commit on a new branch, as a PR for you to merge."""
    found = _existing(args)
    if not found:
        return _fail(f"no run named {args.slug}")
    target, store = found
    _ensure_excluded(target)
    st, cfg, git, gh = store.load(), load_config(target), Git(target), GitHub(target)
    if st.state != State.COMPLETE or not st.pr_number:
        return _fail(f"{st.slug} isn't merged ({st.state}); only a merged run can be reverted. "
                     f"To drop an unmerged one: orch cancel {st.slug} --clean")
    if git.dirty_paths():
        return _fail("the repo has uncommitted changes; commit or stash them first")
    try:
        sha = gh.merge_commit(st.pr_number)
        if not sha:
            return _fail(f"GitHub reports no merge commit for PR #{st.pr_number}")
        if warn := git.update_base(cfg.base_branch):
            console.print(f"[yellow]{warn}[/]")
        branch = _unique_branch(git, f"revert/{st.slug}")
        git.cmd(["git", "switch", "-c", branch, cfg.base_branch], target)
        parents = git.cmd(["git", "rev-list", "--parents", "-n", "1", sha], target).split()
        try:
            git.cmd(["git", "revert", "--no-edit", *(["-m", "1"] if len(parents) > 2 else []), sha], target)
        except CmdError as e:
            git.cmd(["git", "revert", "--abort"], target)
            git.switch(cfg.base_branch)
            git.delete_branch(branch)
            return _fail(f"the revert doesn't apply cleanly (later work depends on it): {e.stderr.strip()[:200]}")
        git.push(branch)
        body = store.handoff_dir / "revert_body.md"
        body.write_text(f"Reverts #{st.pr_number} ({st.title}), commit `{sha[:12]}`.\n\n"
                        f"Created by `orch revert {st.slug}`. Merging this PR undoes that change on "
                        f"`{cfg.base_branch}`; the original PR stays in history.\n")
        st.revert_pr = gh.create_pr(branch, cfg.base_branch, f"Revert: {st.title}", body)
        store.save(st)
        git.switch(cfg.base_branch)
    except CmdError as e:
        return _fail(f"revert failed: {e}")
    console.print(f"[green]Opened revert PR #{st.revert_pr}[/]: {gh.pr_url(st.revert_pr)}\nMerge it to undo {st.title}.")
    return 0


def cmd_resume(args) -> int:
    found = _existing(args)
    if not found:
        return _fail(f"no run named {args.slug}")
    target, store = found
    _ensure_excluded(target)
    st = store.load()
    if store.orch_alive():
        return _fail(f"orch is already running {st.slug} (look for its pane)")
    if st.state in FINISHED:
        return _fail(f"{st.slug} is {st.state}; to do the task again: orch rerun {st.slug}")
    if problem := _prepare_resume(target, st, load_config(target), args.accept):
        return _fail(problem)
    engine = _build_engine(target, store, load_config(target), args.no_tmux)
    if engine.st.state == State.NEEDS_HUMAN_ATTENTION:
        engine.reopen(args.budget, accept=args.accept)
    elif args.budget is not None:
        engine.st.budget_override = args.budget
        store.save(engine.st)
    return _drive(engine)


def cmd_help(args) -> int:
    console.print(_help_panel())
    return 0


def cmd_tips(args) -> int:
    if args.state:
        user_settings.set_value("tips", args.state == "on")
    on = user_settings.load()["tips"]
    console.print(f"tmux tips in the orch pane: [bold]{'on' if on else 'off'}[/]"
                  + ("" if args.state else f"  (change: orch tips {'off' if on else 'on'})"))
    return 0


def cmd_agents(args) -> int:
    """List the open agents, or switch which one shows on the right. Also what Ctrl-b Tab runs."""
    quiet = args.quiet
    if args.what and args.what[0] == "view":
        if len(args.what) != 2 or args.what[1] not in ("one", "all"):
            return 0 if quiet else _fail("use: orch agents view one|all")
        user_settings.set_value("agent_view", args.what[1])
    if not (os.environ.get("TMUX") or args.session):
        if args.what[:1] == ["view"]:
            console.print(f"Agent view: [bold]{args.what[1]}[/] (applies to the next run)")
            return 0
        return 0 if quiet else _fail("run this inside the tmux session where orch is running")
    main_pane = agentview.find_main(args.session)
    if not main_pane:
        if args.what[:1] == ["view"]:
            console.print(f"Agent view: [bold]{args.what[1]}[/] (applies to the next run)")
            return 0
        return 0 if quiet else _fail("no orch pane in this tmux session")
    what = " ".join(args.what)
    if what == "view one":
        agentview.one(main_pane)
    elif what == "view all":
        agentview.show_all(main_pane)
    elif what in ("next", "prev"):
        agentview.cycle(main_pane, 1 if what == "next" else -1, args.focus)
    elif what.isdigit():
        if not agentview.pick(main_pane, int(what) - 1, args.focus):
            return 0 if quiet else _fail(f"no agent {what}")
    elif what:
        return 0 if quiet else _fail(f"unknown: {what!r} (next, prev, a number, or view one|all)")
    if not quiet:
        ags = agentview.agents(main_pane)
        console.print(_agents_table(ags) if ags else "No agents open.")
    return 0


def cmd_doctor(args) -> int:
    from orch.doctor import run_checks
    target = _repo_root(args.target)
    table = Table(box=None, show_header=False, padding=(0, 1))
    checks = run_checks(target, bool(os.environ.get("TMUX")))
    for c in checks:
        mark = "[green]✓[/]" if c.ok else ("[yellow]![/]" if c.ok is None else "[red]✗[/]")
        table.add_row(mark, c.name, c.detail, f"[dim]{c.fix}[/]" if c.ok is not True and c.fix else "")
    console.print(Panel(table, title=f"orch doctor · {target}", border_style="cyan"))
    failed = [c for c in checks if c.ok is False]
    console.print("[green]Ready to run.[/]" if not failed else f"[red]{len(failed)} problem(s) to fix first.[/]")
    return 1 if failed else 0


def cmd_status(args) -> int:
    target = _repo_root(args.target)
    runs = target / ".orch" / "runs"
    if args.slug:
        found = _find(args)
        if not found:
            return _fail(f"no run named {args.slug}")
        store = found[1]
        st = store.load()
        cfg = load_config(target)
        budget = st.budget_override if st.budget_override is not None else cfg.revision_budget
        tb = st.test_budget_override if st.test_budget_override is not None else cfg.test_review_budget
        console.print(_status_panel(st, store, budget, test_budget=tb if cfg.qa_agent else None))
        return 0
    table = Table(title="orch runs")
    for col in ("run", "state", "branch", "revision", "PR", "reason"):
        table.add_column(col)
    for d in sorted(runs.iterdir()) if runs.exists() else []:
        store = RunStore(d)
        if store.exists():
            st = store.load()
            table.add_row(st.slug, f"[{STYLE.get(st.state, 'yellow')}]{st.state}[/]", st.branch, str(st.revision),
                          f"#{st.pr_number}" if st.pr_number else "-", st.reason or "")
    console.print(table)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="orch", description="Drive Claude Code agents from one approved task to one PR.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def with_target(p):
        p.add_argument("--target", default=".", help="git repo to work in (default: current folder)")
        return p

    p = with_target(sub.add_parser("run", help="start a run for a task file"))
    p.add_argument("task")
    p.add_argument("--brainstorm", action="store_true", help="have an agent interview you and write the task")
    p.add_argument("--no-tmux", action="store_true", help="run agents in this terminal instead of tmux panes")
    p.add_argument("--branch", help="work on this branch (existing or new) instead of picking from a list")
    p.set_defaults(fn=cmd_run)

    p = with_target(sub.add_parser("approve", help="approve a run's plan"))
    p.add_argument("slug")
    p.set_defaults(fn=cmd_approve)

    p = with_target(sub.add_parser("resume", help="continue a run, or reopen one that needs attention"))
    p.add_argument("slug")
    p.add_argument("--budget", type=int, default=None,
                   help="new total repair-round budget (or test-review rounds, if QA's rounds ran out)")
    p.add_argument("--accept", action="store_true",
                   help="you fixed the stopped step by hand and committed; continue without rerunning the agent "
                        "(for tests: your tests count as approved)")
    p.add_argument("--no-tmux", action="store_true")
    p.set_defaults(fn=cmd_resume)

    p = with_target(sub.add_parser("replan", help="send a run back to brainstorming, from any step"))
    p.add_argument("slug")
    p.add_argument("--no-tmux", action="store_true")
    p.set_defaults(fn=cmd_replan)

    p = with_target(sub.add_parser("cancel", help="stop a run for good"))
    p.add_argument("slug")
    p.add_argument("--clean", action="store_true", help="also close its PR and delete its branch")
    p.set_defaults(fn=cmd_cancel)

    p = with_target(sub.add_parser("rerun", help="start a task over as a new run (cancels the old one if open)"))
    p.add_argument("slug", help="a run name or its task file")
    p.add_argument("--brainstorm", action="store_true")
    p.add_argument("--branch")
    p.add_argument("--no-tmux", action="store_true")
    p.set_defaults(fn=cmd_rerun)

    p = with_target(sub.add_parser("revert", help="undo a merged run: opens a revert PR for you to merge"))
    p.add_argument("slug")
    p.set_defaults(fn=cmd_revert)

    p = with_target(sub.add_parser("doctor", help="check git, GitHub, Claude Code and orch.toml before a run"))
    p.set_defaults(fn=cmd_doctor)

    p = sub.add_parser("tips", help="show or hide the tmux tips in the orch pane (remembered)")
    p.add_argument("state", nargs="?", choices=["on", "off"])
    p.set_defaults(fn=cmd_tips)

    p = sub.add_parser("agents", help="list the open agents, or show another one on the right")
    p.add_argument("what", nargs="*", help="next, prev, a number, or view one|all")
    p.add_argument("--session", help=argparse.SUPPRESS)
    p.add_argument("--focus", help=argparse.SUPPRESS)
    p.add_argument("--quiet", action="store_true", help=argparse.SUPPRESS)
    p.set_defaults(fn=cmd_agents)

    p = sub.add_parser("help", help="list every command")
    p.set_defaults(fn=cmd_help)

    p = with_target(sub.add_parser("status", help="list runs, or show one"))
    p.add_argument("slug", nargs="?")
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("pretty", help=argparse.SUPPRESS)
    p.add_argument("--log", required=True)
    p.set_defaults(fn=lambda a: pretty.main(["--log", a.log]))

    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        return cmd_help(None)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
