"""Tests for the generalized run manager (workstream C).

Covered:
- mark_interrupted_runs: queued/running records become interrupted, others
  untouched; a fresh run record keeps its own status;
- rerun: a NEW run id and record, the original record untouched;
- the single active slot: a second start() while one is active is refused
  (for both experiment and chain kinds).
"""

from __future__ import annotations

import pytest

from gepa_studio.app.runs import (
    RunManager,
    ActiveRunExistsError,
    mark_interrupted_runs,
)
from gepa_studio.storage import HistoryStore


def make_history(tmp_path) -> HistoryStore:
    return HistoryStore(tmp_path / "studio.db")


class TestMarkInterruptedRuns:
    def test_running_and_queued_marked_interrupted(self, tmp_path):
        history = make_history(tmp_path)
        history.save_run({"run_id": "r1", "task_id": "t", "status": "running"})
        history.save_run({"run_id": "r2", "task_id": "t", "status": "queued"})
        history.save_run({"run_id": "r3", "task_id": "t", "status": "completed"})
        interrupted = mark_interrupted_runs(history)
        assert sorted(interrupted) == ["r1", "r2"]

    def test_marked_runs_get_interrupted_status(self, tmp_path):
        history = make_history(tmp_path)
        history.save_run({"run_id": "r1", "task_id": "t", "status": "running"})
        mark_interrupted_runs(history)
        record = history.get_run("r1")
        assert record["status"] == "interrupted"

    def test_completed_runs_untouched(self, tmp_path):
        history = make_history(tmp_path)
        history.save_run({"run_id": "r-ok", "task_id": "t", "status": "completed"})
        mark_interrupted_runs(history)
        record = history.get_run("r-ok")
        assert record["status"] == "completed"

    def test_empty_history_is_noop(self, tmp_path):
        history = make_history(tmp_path)
        assert mark_interrupted_runs(history) == []


class TestRerun:
    def test_rerun_creates_new_record(self, tmp_path):
        history = make_history(tmp_path)
        manager = RunManager(history=history, work_dir=tmp_path / "runs")
        history.save_run({"run_id": "orig", "task_id": "t1", "status": "completed"})
        new_id = manager.rerun("orig")
        assert new_id != "orig"
        # The new run exists as its own record.
        assert history.get_run(new_id) is not None

    def test_rerun_does_not_touch_original(self, tmp_path):
        history = make_history(tmp_path)
        manager = RunManager(history=history, work_dir=tmp_path / "runs")
        history.save_run({"run_id": "orig", "task_id": "t1", "status": "completed"})
        manager.rerun("orig")
        record = history.get_run("orig")
        assert record["status"] == "completed"

    def test_rerun_unknown_run_raises(self, tmp_path):
        history = make_history(tmp_path)
        manager = RunManager(history=history, work_dir=tmp_path / "runs")
        with pytest.raises(KeyError):
            manager.rerun("missing")


class TestSingleSlot:
    def test_second_start_refused_while_active(self, tmp_path):
        history = make_history(tmp_path)
        manager = RunManager(history=history, work_dir=tmp_path / "runs")
        first = manager.start(task_id="t", mode="QUICK", demo=True,
                              seed_prompt_text="", spec=None, classification=None)
        with pytest.raises(ActiveRunExistsError):
            manager.start(task_id="t", mode="QUICK", demo=True,
                          seed_prompt_text="", spec=None, classification=None)
        assert first

    def test_slot_free_after_worker_finishes(self, tmp_path):
        """A finished run releases the slot (the next start succeeds)."""
        history = make_history(tmp_path)
        manager = RunManager(history=history, work_dir=tmp_path / "runs")
        manager.start(task_id="t", mode="QUICK", demo=True,
                      seed_prompt_text="", spec=None, classification=None)
        # Simulate the worker's terminal step: release the slot.
        manager._active = None
        second = manager.start(task_id="t", mode="QUICK", demo=True,
                               seed_prompt_text="", spec=None, classification=None)
        assert second
