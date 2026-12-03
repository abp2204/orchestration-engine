"""`orch` command line. Runs against the git repo in the current folder unless --target is given."""

import argparse
import os
import re
import sys
from pathlib import Path

from rich.console import Console, Group
from rich.panel import Panel
from rich.markdown import Markdown
from rich.table import Table

from orch import pretty
from orch.config import OrchConfig, load_config
from orch.engine import Engine
from orch.gitops import CmdError, Git, GitHub
from orch.runners import SubprocessRunner, TmuxRunner
from orch.states import State
from orch.store import RunState, RunStore, run_dir_for

console = Console()
err = Console(stderr=True)
EXCLUDES = (".orch/", "orch-attention/",
            # caches that running tests leaves behind; never part of a change, and they would
            # otherwise trip the "agent left uncommitted changes" check
            "__pycache__/", "*.py[cod]", ".pytest_cache/", ".mypy_cache/", ".ruff_cache/")
STYLE = {State.COMPLETE: "green", State.NEEDS_HUMAN_ATTENTION: "bold red",
         State.AWAITING_PLAN_APPROVAL: "bold blue", State.AWAITING_MERGE_APPROVAL: "bold blue"}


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
  ←↑→↓  move to a pane      z  zoom pane in/out    [  scroll (q quits)
  %  "  split side/below    c  new window          n  next window
  d     detach (back in: tmux attach)              x  close a pane"""

ORCH_KEYS = "[bold]Type here[/] + Enter:  [bold]y[/] approve the plan · [bold]replan[/] back to brainstorm"

WORKING = {State.BRAINSTORMING: "brainstorm", State.IMPLEMENTING: "implementer", State.REPAIRING: "implementer",
           State.REVIEWING: "reviewer"}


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
        return f"[red]See orch-attention/{st.slug}.md for what to decide.[/]"
    return ""


def _status_panel(st: RunState, store: RunStore, budget: int, live: bool = False) -> Panel:
    head = Table.grid(padding=(0, 2))
    head.add_row("State", f"[{STYLE.get(st.state, 'bold yellow')}]{st.state}[/]")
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
    if live:
        parts += ["", ORCH_KEYS, "", TMUX_TIPS]
    # Capped width: tmux re-wraps a full-width box into broken lines when an agent pane splits it.
    return Panel(Group(*parts), title=f"orch · {st.title}", border_style="cyan",
                 width=min(console.width, PANEL_WIDTH))


def _build_engine(target: Path, store: RunStore, cfg: OrchConfig, no_tmux: bool) -> RunState:
    runner = TmuxRunner() if (os.environ.get("TMUX") and not no_tmux) else SubprocessRunner()
    engine = Engine(target, store, cfg, runner, Git(target), GitHub(target))

    live = isinstance(runner, TmuxRunner)

    def show(st: RunState) -> None:
        if live:
            console.clear()
        console.print(_status_panel(st, store, engine.budget, live=live))

    engine.on_change = show
    return engine


def _request(store: RunStore, what: str) -> str:
    """Record a human request for the engine to act on between steps. Returns what to tell the user."""
    st = store.load()
    if what == "approve":
        if st.state not in (State.BRAINSTORMING, State.AWAITING_PLAN_APPROVAL):
            return f"[red]Nothing to approve:[/] {st.slug} is in {st.state}."
        target = store.run_dir.parents[2]  # <target>/.orch/runs/<slug>
        if not (target / st.task_path).exists():
            return f"[red]Nothing to approve yet:[/] {st.task_path} hasn't been written."
        store.request("approve")
        return f"[green]Approved[/] {st.slug}."
    if st.state == State.COMPLETE:
        return f"[red]{st.slug} is merged and complete;[/] start a new run instead."
    store.request("replan")
    return f"[green]Replan requested.[/] orch stops the current step and reopens brainstorming for {st.slug}."


def _listen(store: RunStore) -> None:
    """The orch pane takes typed commands while it runs: y / approve, replan."""
    import threading

    def loop() -> None:
        for line in sys.stdin:
            word = line.strip().lower()
            if word in ("y", "yes", "approve"):
                console.print(_request(store, "approve"))
            elif word == "replan":
                console.print(_request(store, "replan"))
            elif word:
                console.print("Commands here: [bold]y[/] approve the plan · [bold]replan[/] back to brainstorm")

    if sys.stdin and sys.stdin.isatty():
        threading.Thread(target=loop, daemon=True).start()


def _drive(engine: Engine) -> int:
    store = engine.store
    store.pid_path.write_text(str(os.getpid()))
    if isinstance(engine.runner, TmuxRunner):
        _listen(store)
    try:
        final = engine.run()
    finally:
        store.pid_path.unlink(missing_ok=True)
    return 0 if final.state == State.COMPLETE else 1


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
    slug = rel.stem.lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug):
        return _fail(f"task file name {rel.name!r} must be lowercase letters, digits and dashes")
    if not (target / rel).exists() and not args.brainstorm:
        return _fail(f"task file {rel} not found (use --brainstorm to write it with an agent)")
    try:
        if not git.is_clean():
            return _fail("target repo has uncommitted changes; commit or stash them first")
        if git.current_branch() != cfg.base_branch:
            return _fail(f"start from {cfg.base_branch} (currently on {git.current_branch()})")
    except CmdError as e:
        return _fail(f"{target} is not a usable git repo: {e}")
    store = RunStore(run_dir_for(target, slug))
    if store.exists():
        return _fail(f"a run for {slug} already exists; use `orch resume {slug}`")
    tracked = True
    try:
        git.cmd(["git", "ls-files", "--error-unmatch", rel.as_posix()], target)
    except CmdError:
        tracked = False
    _ensure_excluded(target, () if tracked else (rel.as_posix(),))
    title = slug
    if (target / rel).exists():
        title = next((l[2:].strip() for l in (target / rel).read_text().splitlines() if l.startswith("# ")), slug)
    state = State.BRAINSTORMING if args.brainstorm else State.AWAITING_PLAN_APPROVAL
    store.save(RunState(slug=slug, task_path=rel.as_posix(), title=title, state=state, branch=f"feat/{slug}"))
    if not args.brainstorm:
        console.print(Panel(Markdown((target / rel).read_text()), title=f"PRD · {rel}", border_style="blue"))
        console.print(f"[blue]Approve with:[/] orch approve {slug}")
    engine = _build_engine(target, store, cfg, args.no_tmux)
    return _drive(engine) if isinstance(engine, Engine) else 0


def _existing(args) -> tuple[Path, RunStore] | None:
    target = _repo_root(args.target)
    store = RunStore(run_dir_for(target, args.slug))
    return (target, store) if store.exists() else None


def cmd_approve(args) -> int:
    found = _existing(args)
    if not found:
        return _fail(f"no run named {args.slug}")
    _, store = found
    msg = _request(store, "approve")
    console.print(msg)
    if msg.startswith("[red]"):
        return 1
    if not store.orch_alive():
        console.print(f"orch isn't running for this task; continue with: orch resume {args.slug}")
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


def cmd_resume(args) -> int:
    found = _existing(args)
    if not found:
        return _fail(f"no run named {args.slug}")
    target, store = found
    _ensure_excluded(target)
    st = store.load()
    resume_state = st.failed_from if st.state == State.NEEDS_HUMAN_ATTENTION else st.state
    if resume_state not in (State.BRAINSTORMING, State.AWAITING_PLAN_APPROVAL, State.BRANCH_CREATED, None):
        git = Git(target)
        if git.current_branch() != st.branch:
            return _fail(f"switch to {st.branch} before resuming (currently on {git.current_branch()})")
        if git.dirty_paths():
            return _fail("the repo has uncommitted changes; commit them (then use --accept) or discard them")
    engine = _build_engine(target, store, load_config(target), args.no_tmux)
    if engine.st.state == State.NEEDS_HUMAN_ATTENTION:
        engine.reopen(args.budget, accept=args.accept)
    elif args.budget is not None:
        engine.st.budget_override = args.budget
        store.save(engine.st)
    return _drive(engine)


def cmd_status(args) -> int:
    target = _repo_root(args.target)
    runs = target / ".orch" / "runs"
    if args.slug:
        store = RunStore(run_dir_for(target, args.slug))
        if not store.exists():
            return _fail(f"no run named {args.slug}")
        st = store.load()
        budget = st.budget_override if st.budget_override is not None else load_config(target).revision_budget
        console.print(_status_panel(st, store, budget))
        return 0
    table = Table(title="orch runs")
    for col in ("slug", "state", "revision", "PR", "reason"):
        table.add_column(col)
    for d in sorted(runs.iterdir()) if runs.exists() else []:
        store = RunStore(d)
        if store.exists():
            st = store.load()
            table.add_row(st.slug, f"[{STYLE.get(st.state, 'yellow')}]{st.state}[/]", str(st.revision),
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
    p.set_defaults(fn=cmd_run)

    p = with_target(sub.add_parser("approve", help="approve a run's plan"))
    p.add_argument("slug")
    p.set_defaults(fn=cmd_approve)

    p = with_target(sub.add_parser("resume", help="continue a run, or reopen one that needs attention"))
    p.add_argument("slug")
    p.add_argument("--budget", type=int, default=None, help="new total repair-round budget")
    p.add_argument("--accept", action="store_true",
                   help="you fixed the stopped step by hand and committed; continue without rerunning the agent")
    p.add_argument("--no-tmux", action="store_true")
    p.set_defaults(fn=cmd_resume)

    p = with_target(sub.add_parser("replan", help="send a run back to brainstorming, from any step"))
    p.add_argument("slug")
    p.add_argument("--no-tmux", action="store_true")
    p.set_defaults(fn=cmd_replan)

    p = with_target(sub.add_parser("status", help="list runs, or show one"))
    p.add_argument("slug", nargs="?")
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("pretty", help=argparse.SUPPRESS)
    p.add_argument("--log", required=True)
    p.set_defaults(fn=lambda a: pretty.main(["--log", a.log]))

    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
