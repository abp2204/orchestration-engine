import os
from datetime import datetime, timezone

import pytest

from orch.states import Event, State
from orch.store import EventRecord, RunState, RunStore, run_dir_for


def _state(**kw):
    base = dict(slug="t", task_path="tasks/t.md", title="T", state=State.REVIEWING, branch="feat/t")
    base.update(kw)
    return RunState(**base)


def _rec(event=Event.PR_OPENED, note=""):
    return EventRecord(at=datetime.now(timezone.utc), from_state=State.DRAFT_PR_CREATED, event=event,
                       to_state=State.REVIEWING, revision=0, actor="orchestrator", note=note)


def test_save_then_load_roundtrip(tmp_path):
    store = RunStore(tmp_path / "run")
    st = _state(pr_number=4, failed_from=State.REVIEWING, budget_override=3, last_test_failure="boom")
    store.save(st)
    assert store.exists()
    assert store.load() == st


def test_save_is_atomic(tmp_path, monkeypatch):
    store = RunStore(tmp_path / "run")
    store.save(_state(revision=0))

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        store.save(_state(revision=1))
    monkeypatch.undo()
    assert store.load().revision == 0


def test_events_append_in_order(tmp_path):
    store = RunStore(tmp_path / "run")
    recs = [_rec(note=str(i)) for i in range(3)]
    for r in recs:
        store.append(r)
    assert store.events() == recs


def test_events_empty_when_no_file(tmp_path):
    assert RunStore(tmp_path / "run").events() == []


def test_handoff_dir_created(tmp_path):
    store = RunStore(tmp_path / "run")
    assert store.handoff_dir.is_dir()
    assert store.log_dir.is_dir()


def test_run_dir_for(tmp_path):
    assert run_dir_for(tmp_path, "x") == tmp_path / ".orch" / "runs" / "x"
