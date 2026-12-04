"""Persisted run state (state.json) and the append-only event log (events.jsonl)."""

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from orch.states import Event, State

Actor = Literal["orchestrator", "implementer", "reviewer", "human", "qa", "brainstorm"]


class RunState(BaseModel):
    slug: str
    task_path: str
    title: str
    state: State
    revision: int = 0
    branch: str
    pr_number: int | None = None
    plan_approved: bool = False
    reason: str | None = None
    failed_from: State | None = None
    budget_override: int | None = None
    last_test_failure: str | None = None
    last_reviewed: tuple[int, str] | None = None  # (revision, head) of the last failed review
    replans: int = 0  # how many times the human sent the run back to brainstorming
    doc_slug: str | None = None  # docs/tasks/<doc_slug>.md; shared by every run of the same task
    revert_pr: int | None = None  # set by `orch revert`
    # The QA stage: rounds of test review spent, the brainstormer's last rejection (sent back to QA),
    # and the commit the approved tests are at (the implementer may change nothing in them after it).
    test_revision: int = 0
    test_budget_override: int | None = None
    test_feedback: str | None = None
    tests_head: str | None = None
    # One Claude Code session per agent role, resumed whenever that role works again, so an agent
    # sent back for rework keeps its own reasoning. The test review runs in the brainstorm session.
    sessions: dict[str, str] = {}


class EventRecord(BaseModel):
    at: datetime
    from_state: State
    event: Event
    to_state: State
    revision: int
    actor: Actor
    note: str = ""


def slugify(text: str) -> str:
    """'# Row-level validation (v2)!' -> 'row-level-validation-v2'. Safe for branch and folder names."""
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:50].rstrip("-")


def run_dir_for(target: Path, slug: str) -> Path:
    return target / ".orch" / "runs" / slug


class RunStore:
    def __init__(self, run_dir: Path):
        self.run_dir = Path(run_dir)

    @property
    def _state_path(self) -> Path:
        return self.run_dir / "state.json"

    @property
    def _events_path(self) -> Path:
        return self.run_dir / "events.jsonl"

    def state_mtime(self) -> float:
        return self._state_path.stat().st_mtime

    def exists(self) -> bool:
        return self._state_path.exists()

    def load(self) -> RunState:
        return RunState.model_validate_json(self._state_path.read_text())

    def save(self, state: RunState) -> None:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        tmp = self._state_path.with_suffix(".json.tmp")
        tmp.write_text(state.model_dump_json(indent=2))
        os.replace(tmp, self._state_path)

    def append(self, rec: EventRecord) -> None:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        with self._events_path.open("a") as f:
            f.write(rec.model_dump_json() + "\n")

    def events(self) -> list[EventRecord]:
        if not self._events_path.exists():
            return []
        return [EventRecord.model_validate_json(line)
                for line in self._events_path.read_text().splitlines() if line.strip()]

    def _subdir(self, name: str) -> Path:
        d = self.run_dir / name
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def handoff_dir(self) -> Path:
        return self._subdir("handoffs")

    @property
    def log_dir(self) -> Path:
        return self._subdir("logs")


    # ---- human requests (approve, replan) -----------------------------------------------
    # Requests are files, so any shell (or the orch pane) can make one while the engine runs;
    # only the engine acts on them, between steps, so they never race a transition.

    def request(self, name: str) -> None:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        (self.run_dir / f"{name}.request").write_text(datetime.now(timezone.utc).isoformat())

    def has_request(self, name: str) -> bool:
        return (self.run_dir / f"{name}.request").exists()

    def take_request(self, name: str) -> bool:
        try:
            (self.run_dir / f"{name}.request").unlink()
            return True
        except FileNotFoundError:
            return False

    # ---- turn lock: which agent may change things right now ------------------------------

    @property
    def turn_path(self) -> Path:
        return self.run_dir / "turn.json"

    def set_turn(self, turn_id: str | None, role: str | None, state: str) -> None:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.turn_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"turn": turn_id, "role": role, "state": state}))
        os.replace(tmp, self.turn_path)

    @property
    def pid_path(self) -> Path:
        return self.run_dir / "orch.pid"

    def orch_alive(self) -> bool:
        """True while an orch process is driving this run."""
        try:
            pid = int(self.pid_path.read_text().strip())
            os.kill(pid, 0)
            return True
        except (FileNotFoundError, ValueError, ProcessLookupError):
            return False
        except PermissionError:
            return True


def all_runs(target: Path) -> list[RunStore]:
    runs = Path(target) / ".orch" / "runs"
    return [RunStore(d) for d in sorted(runs.iterdir()) if (d / "state.json").exists()] if runs.exists() else []


def next_run_id(target: Path, base: str) -> str:
    """`base` if free, else base-2, base-3, ...: rerunning a finished task never needs a rename."""
    n, rid = 1, base
    while run_dir_for(target, rid).exists():
        n += 1
        rid = f"{base}-{n}"
    return rid
