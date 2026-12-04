"""One agent at a time: the orch pane stays on the left and a single agent pane shows on the right.

tmux has no stacked panes, so the other agents are parked in a background window of the same
session (named "agents") where they keep running. Showing another agent swaps it with the one on
the right (`swap-pane`), so its process, scrollback and size history move with it untouched.

Everything here talks to tmux by pane id and is safe to call from any process: the orch pane,
`orch agents next` in another terminal, or the Ctrl-b Tab key binding (which runs `orch agents`
through `run-shell`). `view all` puts every agent back side by side, like before."""

import shlex
import subprocess
import sys
from dataclasses import dataclass

PARK_NAME = "agents"


@dataclass
class Agent:
    pane: str
    key: str
    label: str
    shown: bool


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["tmux", *args], capture_output=True, text=True, check=False)


def _out(*args: str) -> str | None:
    r = _run(*args)
    return r.stdout.strip() if r.returncode == 0 else None


def _num(pane: str) -> int:
    try:
        return int(pane.lstrip("%"))
    except ValueError:
        return 0


def register_main(target: str) -> str | None:
    """Remember the orch pane on its session so key bindings and other terminals can find it."""
    pane = _out("display-message", "-p", "-t", target, "#{pane_id}")
    if pane:
        _run("set-option", "-t", pane, "@orch_main", pane)
    return pane


def find_main(session: str | None = None) -> str | None:
    """The orch pane of `session` (default: the session this process runs in)."""
    args = ["show-options", "-v"] + (["-t", session] if session else []) + ["@orch_main"]
    pane = _out(*args)
    if pane and _out("display-message", "-p", "-t", pane, "#{pane_id}") == pane:
        return pane
    return None


def _window(pane: str) -> str | None:
    return _out("display-message", "-p", "-t", pane, "#{window_id}")


def agents(main: str) -> list[Agent]:
    """Every agent pane in the orch pane's session, oldest first; `shown` = next to the orch pane."""
    win = _window(main)
    rows = _out("list-panes", "-s", "-t", main, "-F", "#{pane_id}\t#{window_id}\t#{@orch_pane}\t#{@orch_label}")
    out = []
    for row in (rows or "").splitlines():
        pane, w, key, label = (row.split("\t") + ["", "", "", ""])[:4]
        if key and pane != main:
            out.append(Agent(pane, key, label or key.partition(":")[2] or key, w == win))
    return sorted(out, key=lambda a: _num(a.pane))


def _park_window(main: str) -> str | None:
    rows = _out("list-windows", "-t", main, "-F", "#{window_id}\t#{@orch_park}")
    for row in (rows or "").splitlines():
        win, _, flag = row.partition("\t")
        if flag == "1":
            return win
    return None


def park(pane: str, main: str) -> None:
    """Move an agent pane off screen; it keeps running in the background "agents" window."""
    win = _park_window(main)
    if win and _run("join-pane", "-d", "-s", pane, "-t", win).returncode == 0:
        _run("select-layout", "-t", win, "tiled")
        return
    win = _out("break-pane", "-d", "-s", pane, "-n", PARK_NAME, "-P", "-F", "#{window_id}")
    if win:
        _run("set-option", "-w", "-t", win, "@orch_park", "1")
        _run("set-option", "-w", "-t", win, "automatic-rename", "off")


def _layout(main: str) -> None:
    _run("select-layout", "-t", main, "main-vertical")


def show(pane: str, main: str) -> None:
    """Put `pane` on the right of the orch pane, parking whatever agent was there."""
    shown = [a for a in agents(main) if a.shown]
    if any(a.pane == pane for a in shown):
        for a in shown:
            if a.pane != pane:
                park(a.pane, main)
        _layout(main)
        return
    if shown:
        _run("swap-pane", "-d", "-s", pane, "-t", shown[0].pane)
        for a in shown[1:]:
            park(a.pane, main)
    else:
        _run("join-pane", "-d", "-h", "-s", pane, "-t", main)
    _layout(main)


def one(main: str) -> None:
    """Keep only one agent next to the orch pane (the newest shown one)."""
    shown = [a for a in agents(main) if a.shown]
    for a in shown[:-1]:
        park(a.pane, main)
    _layout(main)


def show_all(main: str) -> None:
    """Every agent side by side next to the orch pane again."""
    for a in agents(main):
        if not a.shown:
            _run("join-pane", "-d", "-h", "-s", a.pane, "-t", main)
            _layout(main)
    _layout(main)


def cycle(main: str, step: int = 1, focus_from: str | None = None) -> Agent | None:
    """Show the next (or previous) agent. If the cursor was in the agent being swapped out
    (`focus_from`), it follows to the new one; if it was in the orch pane, it stays there."""
    ags = agents(main)
    if not ags:
        return None
    shown = [i for i, a in enumerate(ags) if a.shown]
    i = ((shown[0] + step) if shown else 0) % len(ags)
    return pick(main, i, focus_from, ags)


def pick(main: str, index: int, focus_from: str | None = None, ags: list[Agent] | None = None) -> Agent | None:
    ags = agents(main) if ags is None else ags
    if not 0 <= index < len(ags):
        return None
    target = ags[index]
    had_focus = focus_from is not None and any(a.shown and a.pane == focus_from for a in ags)
    show(target.pane, main)
    if had_focus:
        _run("select-pane", "-t", target.pane)
    return target


def bind_keys() -> None:
    """Ctrl-b Tab / Ctrl-b Shift-Tab cycle the agent on the right (server-wide; a harmless no-op
    in sessions without orch)."""
    base = f"{shlex.quote(sys.executable)} -m orch.cli agents"
    for key, step in (("Tab", "next"), ("BTab", "prev")):
        _run("bind-key", key, "run-shell", "-b",
             f"{base} {step} --session '#{{session_id}}' --focus '#{{pane_id}}' --quiet >/dev/null 2>&1")
