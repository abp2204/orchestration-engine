"""Persisted run state (state.json) and the append-only event log (events.jsonl)."""

import os
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from orch.states import Event, State

Actor = Literal["orchestrator", "implementer", "reviewer", "human"]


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


class EventRecord(BaseModel):
    at: datetime
    from_state: State
    event: Event
    to_state: State
    revision: int
    actor: Actor
    note: str = ""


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
