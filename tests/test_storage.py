"""Tests for the SQLite history storage (contract B §4.1).

Covered:
- save/load/list of task snapshots and runs (roundtrip through JSON blobs);
- persistence across "restart" (a new HistoryStore over the same file);
- upsert semantics (created_at preserved, status/updated_at refreshed);
- run updates (semantic field aliases, unknown field / unknown id errors);
- export md/json/txt: public fields only, NO secrets and NO connection
  internals even when hostile keys are present in the input dict;
- honest cost rendering (unknown cost is never rendered as $0);
- thread-safe concurrent use (API threads + run worker threads).
"""

from __future__ import annotations

import json
import threading

import pytest

from gepa_studio.storage import (
    HistoryCorruptedError,
    HistoryStore,
    UnsupportedExportFormat,
    export_run,
    make_request_preview,
)


def sample_state_dict(task_id: str = "task001", status: str = "ready") -> dict:
    """Hand-built serialized state (same shape as app.schemas.state_to_dict)."""
    return {
        "task_id": task_id,
        "status": status,
        "status_note": "Готова к следующему шагу.",
        "analysis_kind": "rule",
        "spec": {
            "raw_request": "Напиши продающий пост для Telegram-канала.\nВторая строка.",
            "fields": {
                "goal": {
                    "value": "записать людей на вебинар",
                    "origin": "user_fact",
                    "confirmed": True,
                },
                "audience": {"value": None, "origin": "none", "confirmed": False},
            },
            "user_facts": [
                {
                    "field": "goal",
                    "value": "записать людей на вебинар",
                    "origin": "request",
                    "evidence": "Цель: записать людей на вебинар",
                }
            ],
            "assumptions": [
                {
                    "field": "output_language",
                    "value": "русский",
                    "inferred_by": "rule",
                    "reason": "предположение анализатора",
                }
            ],
            "declined": [],
        },
        "classification": {
            "primary": "marketing",
            "selected": ["marketing"],
            "artifacts": ["text_prompt"],
            "is_ambiguous": False,
            "ambiguity_between": [],
            "confidence": "high",
            "category_resolved_by": "",
        },
        "questions": [],
        "answered_question_ids": [],
        "declined_fields": [],
        "blockers": [],
        "analysis_error": None,
    }


def sample_run_dict(run_id: str = "run001", task_id: str = "task001") -> dict:
    return {
        "run_id": run_id,
        "task_id": task_id,
        "mode": "PRO",
        "status": "queued",
        "demo": True,
        "params": {
            "mode": "PRO",
            "providers": {"task": "demo", "reflection": "demo"},
            "budget": {"max_cost_usd": 1.0, "max_calls": 100},
            "max_metric_calls": 4,
        },
        "seed_prompt_text": "Исходный промпт: сделай пост.",
        "best_prompt_text": None,
        "error": None,
        "created_at": "2026-12-24T10:00:00+00:00",
        "finished_at": None,
        "cost": None,
        "result": None,
    }


def finished_result_dict() -> dict:
    return {
        "run_id": "run001",
        "mode": "PRO",
        "status": "completed",
        "seed_prompt_text": "Исходный промпт: сделай пост.",
        "best_prompt_text": "Улучшенный промпт: сделай пост аккуратно.",
        "candidates": [
            {"iteration": 0, "text": "Исходный промпт: сделай пост.", "score": 0.5,
             "source": "seed"},
            {"iteration": 1, "text": "Улучшенный промпт: сделай пост аккуратно.",
             "score": 0.75, "source": "gepa"},
        ],
        "evaluations": [{"criterion": "goal_present", "value": 1.0}],
        "criteria": [{"name": "goal_present", "description": "есть цель",
                      "weight": 1.0, "check": "deterministic"}],
        "comparison": None,
        "claim_note": "Оценка текста промпта изменилась 0.5→0.75; улучшение результата не доказано.",
        "demo": True,
        "error": None,
        "calls_used": 3,
    }


def finished_cost_dict() -> dict:
    return {
        "calls": 3,
        "logical_calls": 3,
        "http_attempts_incl_retries": 3,
        "prompt_tokens": 120,
        "completion_tokens": 60,
        "total_cost_usd": 0.0,
        "confirmed_cost_usd": 0.0,
        "has_unknown_cost": False,
        "reserved_cost_usd": 0.0,
        "in_flight_calls": 0,
        "auxiliary_calls": 0,
        "cost_states": {"confirmed": 3, "estimated": 0, "unknown": 0},
    }


# ============================================================================
# Task snapshots
# ============================================================================

class TestTaskSnapshots:
    def test_save_and_get_roundtrip(self, tmp_path):
        store = HistoryStore(tmp_path / "studio.db")
        state = sample_state_dict()
        store.save_task_snapshot(state)
        loaded = store.get_task("task001")
        assert loaded is not None
        assert loaded["status"] == "ready"
        assert loaded["state"] == state
        assert loaded["raw_request"] == state["spec"]["raw_request"]
        assert "продающий пост" in loaded["request_preview"]

    def test_get_task_unknown_returns_none(self, tmp_path):
        store = HistoryStore(tmp_path)
        assert store.get_task("missing") is None

    def test_upsert_keeps_created_at_and_updates(self, tmp_path):
        store = HistoryStore(tmp_path)
        store.save_task_snapshot(sample_state_dict(status="needs_clarification"))
        first = store.get_task("task001")
        updated = sample_state_dict(status="ready")
        updated["status_note"] = "Готова к следующему шагу."
        store.save_task_snapshot(updated)
        second = store.get_task("task001")
        assert second["created_at"] == first["created_at"]
        assert second["updated_at"] >= first["updated_at"]
        assert second["status"] == "ready"
        assert second["state"]["status"] == "ready"
        assert store.list_tasks()[0]["status"] == "ready"

    def test_list_tasks_brief_and_order(self, tmp_path):
        store = HistoryStore(tmp_path)
        for i in ("a", "b", "c"):
            store.save_task_snapshot(sample_state_dict(task_id=f"task-{i}"))
        tasks = store.list_tasks()
        assert [t["task_id"] for t in tasks] == ["task-c", "task-b", "task-a"]
        assert set(tasks[0]) == {
            "task_id", "created_at", "updated_at", "status", "request_preview",
        }

    def test_request_preview_truncation(self, tmp_path):
        store = HistoryStore(tmp_path)
        state = sample_state_dict()
        state["spec"]["raw_request"] = "длинный " * 100
        store.save_task_snapshot(state)
        preview = store.list_tasks()[0]["request_preview"]
        assert len(preview) <= 140
        assert preview.endswith("…")
        assert "\n" not in preview

    def test_save_task_requires_task_id(self, tmp_path):
        store = HistoryStore(tmp_path)
        with pytest.raises(ValueError):
            store.save_task_snapshot({"status": "ready"})

    def test_corrupted_state_json_raises(self, tmp_path):
        import sqlite3

        store = HistoryStore(tmp_path)
        store.save_task_snapshot(sample_state_dict())
        store.close()
        # External tampering: break the JSON blob directly in the file.
        conn = sqlite3.connect(str(store.path))
        conn.execute(
            "UPDATE tasks SET state_json = '{broken' WHERE task_id = 'task001'"
        )
        conn.commit()
        conn.close()
        store2 = HistoryStore(store.path)
        with pytest.raises(HistoryCorruptedError):
            store2.get_task("task001")


# ============================================================================
# Runs
# ============================================================================

class TestRuns:
    def test_save_and_get_roundtrip(self, tmp_path):
        store = HistoryStore(tmp_path)
        store.save_run(sample_run_dict())
        loaded = store.get_run("run001")
        assert loaded is not None
        assert loaded["mode"] == "PRO"
        assert loaded["status"] == "queued"
        assert loaded["demo"] is True
        assert loaded["params"]["budget"]["max_calls"] == 100
        assert loaded["seed_prompt_text"] == "Исходный промпт: сделай пост."
        assert loaded["result"] is None
        assert loaded["cost"] is None

    def test_get_run_unknown_returns_none(self, tmp_path):
        store = HistoryStore(tmp_path)
        assert store.get_run("missing") is None

    def test_update_run_fields(self, tmp_path):
        store = HistoryStore(tmp_path)
        store.save_run(sample_run_dict())
        store.update_run(
            "run001",
            status="completed",
            result=finished_result_dict(),
            cost=finished_cost_dict(),
            best_prompt_text="Улучшенный промпт.",
            error=None,
            finished_at="2026-12-24T10:05:00+00:00",
        )
        loaded = store.get_run("run001")
        assert loaded["status"] == "completed"
        assert loaded["result"]["best_prompt_text"].startswith("Улучшенный")
        assert loaded["cost"]["has_unknown_cost"] is False
        assert loaded["finished_at"] == "2026-12-24T10:05:00+00:00"
        # created_at untouched by update
        assert loaded["created_at"] == "2026-12-24T10:00:00+00:00"

    def test_update_run_demo_flag_as_bool(self, tmp_path):
        store = HistoryStore(tmp_path)
        store.save_run(sample_run_dict())
        store.update_run("run001", demo=False)
        assert store.get_run("run001")["demo"] is False

    def test_update_run_unknown_field_raises(self, tmp_path):
        store = HistoryStore(tmp_path)
        store.save_run(sample_run_dict())
        with pytest.raises(ValueError):
            store.update_run("run001", api_key="sk-evil")

    def test_update_run_unknown_id_raises(self, tmp_path):
        store = HistoryStore(tmp_path)
        with pytest.raises(KeyError):
            store.update_run("missing", status="completed")

    def test_list_runs_brief_and_filter(self, tmp_path):
        store = HistoryStore(tmp_path)
        store.save_run(sample_run_dict("run-a", "task1"))
        store.save_run(sample_run_dict("run-b", "task2"))
        store.save_run(sample_run_dict("run-c", "task1"))
        all_runs = store.list_runs()
        assert [r["run_id"] for r in all_runs] == ["run-c", "run-b", "run-a"]
        assert set(all_runs[0]) == {
            "run_id", "task_id", "mode", "status", "demo", "created_at", "finished_at",
        }
        filtered = store.list_runs(task_id="task1")
        assert [r["run_id"] for r in filtered] == ["run-c", "run-a"]

    def test_corrupted_result_json_raises(self, tmp_path):
        import sqlite3

        store = HistoryStore(tmp_path)
        store.save_run(sample_run_dict())
        store.update_run("run001", result=finished_result_dict())
        store.close()
        conn = sqlite3.connect(str(store.path))
        conn.execute(
            "UPDATE runs SET result_json = '{oops' WHERE run_id = 'run001'"
        )
        conn.commit()
        conn.close()
        store2 = HistoryStore(store.path)
        with pytest.raises(HistoryCorruptedError):
            store2.get_run("run001")
        # Brief list does not parse JSON blobs and still works.
        assert store2.list_runs()[0]["run_id"] == "run001"


# ============================================================================
# Persistence across restart
# ============================================================================

class TestPersistence:
    def test_tasks_and_runs_survive_restart(self, tmp_path):
        db_path = tmp_path / "studio.db"
        store1 = HistoryStore(db_path)
        store1.save_task_snapshot(sample_state_dict())
        store1.save_run(sample_run_dict())
        store1.close()

        store2 = HistoryStore(db_path)
        assert [t["task_id"] for t in store2.list_tasks()] == ["task001"]
        assert store2.get_task("task001")["state"]["status"] == "ready"
        assert store2.get_run("run001")["mode"] == "PRO"
        assert store2.list_runs()[0]["demo"] is True

    def test_data_dir_path_form(self, tmp_path):
        """HistoryStore(data_dir) creates <data_dir>/studio.db."""
        data_dir = tmp_path / ".gepa_studio"
        store = HistoryStore(data_dir)
        assert store.path == data_dir / "studio.db"
        store.save_run(sample_run_dict())
        assert (data_dir / "studio.db").exists()


# ============================================================================
# Export
# ============================================================================

class TestExport:
    def _finished_run(self) -> dict:
        run = sample_run_dict()
        run["status"] = "completed"
        run["result"] = finished_result_dict()
        run["cost"] = finished_cost_dict()
        run["finished_at"] = "2026-12-24T10:05:00+00:00"
        return run

    def test_md_contains_public_fields(self, tmp_path):
        run = self._finished_run()
        text = export_run(run, "md")
        assert "# Отчёт об эксперименте" in text
        assert "Исходный промпт: сделай пост." in text
        assert "Улучшенный промпт: сделай пост аккуратно." in text
        assert "0.5→0.75" in text
        assert "completed" in text

    def test_md_unknown_cost_is_honest(self):
        run = sample_run_dict()
        run["result"] = finished_result_dict()
        run["cost"] = {
            "calls": 2, "total_cost_usd": None, "has_unknown_cost": True,
            "reserved_cost_usd": 0.0, "http_attempts_incl_retries": 2,
        }
        text = export_run(run, "md")
        assert "неизвестна" in text
        assert "не имеет подтверждённой стоимости" in text

    def test_json_roundtrip(self, tmp_path):
        run = self._finished_run()
        data = json.loads(export_run(run, "json"))
        assert data["run_id"] == "run001"
        assert data["status"] == "completed"
        assert len(data["candidates"]) == 2
        assert data["cost"]["has_unknown_cost"] is False
        # params are internal and must NOT be exported
        assert "params" not in data

    def test_txt_rendering(self, tmp_path):
        text = export_run(self._finished_run(), "txt")
        assert "ОТЧЁТ ОБ ЭКСПЕРИМЕНТЕ" in text
        assert "Исходный промпт: сделай пост." in text

    def test_no_secrets_and_no_connection_internals(self, tmp_path):
        """Hostile/secret fields in the stored dict never reach the export."""
        run = self._finished_run()
        run["api_key"] = "sk-TOP-SECRET-9999"
        run["secret_header"] = "Bearer leaked-token-value"
        run["params"] = {
            "providers": {"task": "conn-123"},
            "base_url": "https://secret-gateway.example.com/v1",
        }
        run["result"]["connection_config"] = {"base_url": "https://secret-gateway.example.com/v1"}
        for fmt in ("md", "json", "txt"):
            out = export_run(run, fmt)
            assert "sk-TOP-SECRET-9999" not in out
            assert "leaked-token-value" not in out
            assert "secret-gateway.example.com" not in out
            assert "conn-123" not in out

    def test_unsupported_format_raises(self, tmp_path):
        with pytest.raises(UnsupportedExportFormat):
            export_run(sample_run_dict(), "xml")

    def test_demo_marker_in_export(self, tmp_path):
        run = self._finished_run()
        run["demo"] = True
        md = export_run(run, "md")
        assert "ДЕМОНСТРАЦИОННЫЙ РЕЖИМ" in md
        txt = export_run(run, "txt")
        assert "Демонстрационный режим: да" in txt


# ============================================================================
# Thread safety
# ============================================================================

class TestConcurrency:
    def test_concurrent_updates_are_applied_atomically(self, tmp_path):
        store = HistoryStore(tmp_path)
        for i in range(8):
            run = sample_run_dict(run_id=f"run-{i}")
            run["status"] = "queued"
            store.save_run(run)

        errors: list[Exception] = []

        def worker(index: int) -> None:
            try:
                for step in range(10):
                    run_id = f"run-{(index + step) % 8}"
                    store.update_run(run_id, status="running")
                    loaded = store.get_run(run_id)
                    assert loaded is not None
                    store.update_run(run_id, status="queued")
            except Exception as exc:  # pragma: no cover - reported via list
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == []
        assert all(r["status"] == "queued" for r in store.list_runs())
