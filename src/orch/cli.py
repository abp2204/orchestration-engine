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
EXCLUDES = (".orch/", "orch-attention/")
STYLE = {State.COMPLETE: "green", State.NEEDS_HUMAN_ATTENTION: "bold red",
         State.AWAITING_PLAN_APPROVAL: "bold blue", State.AWAITING_MERGE_APPROVAL: "bold blue"}


def _fail(msg: str) -> int:
    err.print(f"[red]orch:[/] {msg}")
    return 1


def _ensure_excluded(target: Path) -> None:
    excl = target / ".git" / "info" / "exclude"
    excl.parent.mkdir(parents=True, exist_ok=True)
    have = excl.read_text().splitlines() if excl.exists() else []
    missing = [e for e in EXCLUDES if e not in have]
    if missing:
        with excl.open("a") as f:
            f.write(("\n" if have and have[-1] else "") + "\n".join(missing) + "\n")


def _status_panel(st: RunState, store: RunStore, budget: int) -> Panel:
    head = Table.grid(padding=(0, 2))
    head.add_row("State", f"[{STYLE.get(st.state, 'bold yellow')}]{st.state}[/]")
    head.add_row("Revision", f"{st.revision} / {budget}")
    head.add_row("Branch", st.branch)
    head.add_row("PR", f"#{st.pr_number}" if st.pr_number else "-")
    if st.reason:
        head.add_row("Reason", f"[red]{st.reason}[/]")
    log = Table(box=None, show_header=False, padding=(0, 1))
    for e in store.events()[-8:]:
        log.add_row(f"{e.at:%H:%M:%S}", e.actor, f"{e.from_state} → {e.to_state}", e.note[:50])
    hint = ""
    if st.state == State.AWAITING_PLAN_APPROVAL:
        hint = f"\n[blue]Approve the plan with:[/] orch approve {st.slug}"
    elif st.state == State.AWAITING_MERGE_APPROVAL:
        hint = "\n[blue]Ready for your review on GitHub. Merge when satisfied.[/]"
    elif st.state == State.NEEDS_HUMAN_ATTENTION:
        hint = f"\n[red]See orch-attention/{st.slug}.md for what to decide.[/]"
    return Panel(Group(head, "", log, hint), title=f"orch · {st.title}", border_style="cyan")


def _build_engine(target: Path, store: RunStore, cfg: OrchConfig, no_tmux: bool) -> RunState:
    runner = TmuxRunner() if (os.environ.get("TMUX") and not no_tmux) else SubprocessRunner()
    engine = Engine(target, store, cfg, runner, Git(target), GitHub(target))

    def show(st: RunState) -> None:
        if isinstance(runner, TmuxRunner):
            console.clear()
        console.print(_status_panel(st, store, engine.budget))

    engine.on_change = show
    return engine


def _drive(engine: Engine) -> int:
    final = engine.run()
    return 0 if final.state == State.COMPLETE else 1


def cmd_run(args) -> int:
    target = Path(args.target).resolve()
    cfg = load_config(target)
    git = Git(target)
    task = Path(args.task)
    rel = task if not task.is_absolute() else task.relative_to(target)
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
    _ensure_excluded(target)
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
    target = Path(args.target).resolve()
    store = RunStore(run_dir_for(target, args.slug))
    return (target, store) if store.exists() else None


def cmd_approve(args) -> int:
    found = _existing(args)
    if not found:
        return _fail(f"no run named {args.slug}")
    _, store = found
    st = store.load()
    if st.state != State.AWAITING_PLAN_APPROVAL:
        return _fail(f"{args.slug} is in {st.state}, not awaiting plan approval")
    st.plan_approved = True
    store.save(st)
    console.print(f"[green]Approved[/] {args.slug}")
    return 0


def cmd_resume(args) -> int:
    found = _existing(args)
    if not found:
        return _fail(f"no run named {args.slug}")
    target, store = found
    engine = _build_engine(target, store, load_config(target), args.no_tmux)
    if engine.st.state == State.NEEDS_HUMAN_ATTENTION:
        engine.reopen(args.budget)
    elif args.budget is not None:
        engine.st.budget_override = args.budget
        store.save(engine.st)
    return _drive(engine)


def cmd_status(args) -> int:
    target = Path(args.target).resolve()
    runs = target / ".orch" / "runs"
    if args.slug:
        store = RunStore(run_dir_for(target, args.slug))
        if not store.exists():
            return _fail(f"no run named {args.slug}")
        st = store.load()
        console.print(_status_panel(st, store, st.budget_override or load_config(target).revision_budget))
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
    p.add_argument("--no-tmux", action="store_true")
    p.set_defaults(fn=cmd_resume)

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
