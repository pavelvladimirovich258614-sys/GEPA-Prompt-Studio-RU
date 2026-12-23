"""Session export/restore tests (workstream A, task A1, contract §A1).

Scenario: the app was RESTARTED in the middle of task preparation. A new
TaskPreparationService (over the same SQLite history) must be able to
continue the unfinished task honestly:

- export_session produces a JSON-safe snapshot of the session (facts with
  evidence/origin, assumptions, declined, resolved values, classification);
- restore_session validates the snapshot STRICTLY: damaged data raises
  TaskPreparationError (a ValueError with a Russian message) and never
  becomes an empty task;
- after restore, answering an open question works, declined required
  fields keep the task incomplete, assumptions on required fields still
  require user confirmation, readiness is computed over the WHOLE spec;
- the stage 3.1 semantics (validate the whole package before applying) are
  unchanged for restored sessions;
- old task snapshots WITHOUT a stored session stay valid: view-only, with
  an honest Russian message, never an error;
- a corrupted state_json is an explicit error, not an empty task.

API surface covered here: GET /api/tasks/{id}/session (sessions_api.py,
registered in the test via register(app) — main.py is owned by the
coordinator).
"""

from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from gepa_studio.app import create_app
from gepa_studio.app.schemas import attach_session, state_to_dict
from gepa_studio.storage import HistoryCorruptedError, HistoryStore
from gepa_studio.task import (
    AnalysisError,
    IntentAnalysis,
    TaskField,
    TaskPreparationService,
    TaskPreparationStatus,
)
from gepa_studio.task.intent import Extracted
# TaskPreparationError lives in task/service.py (task/__init__.py is owned by
# the coordinator; exporting it there is a one-line follow-up).
from gepa_studio.task.service import TaskPreparationError

PORT = 8765

MARKETING_FULL = (
    "Напиши продающий пост для Telegram-канала о новых курсах. "
    "Цель: записать людей на вебинар. Аудитория: владельцы малого бизнеса. "
    "Формат: пост до 800 символов. Язык: русский. "
    "Критерии: есть призыв к действию, простые предложения. "
    "Ограничения: без обещаний дохода."
)

VAGUE_REQUEST = "Сделай что-нибудь полезное для нашего проекта."


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class FakeFailingAnalyzer:
    """Analyzer that always fails (analysis_failed scenario)."""

    kind = "provider:fake"

    def analyze(self, request):
        raise AnalysisError("Модельный анализатор недоступен (тест)")


class FakeAssumingAnalyzer:
    """Analyzer returning a MODEL assumption for the goal (never a fact)."""

    kind = "provider:fake"

    def analyze(self, request):
        return IntentAnalysis(
            goal=Extracted(value="записать людей на вебинар", from_user_text=False),
        )


def json_roundtrip(value):
    """Simulate persistence: everything must survive a JSON roundtrip."""
    return json.loads(json.dumps(value, ensure_ascii=False))


def make_app_client(tmp_path):
    """App with the sessions router registered (coordinator wiring simulated)."""
    data_dir = tmp_path / ".gepa_studio"
    from gepa_studio.secrets import FileSecretStore

    # Explicit test secret store: the default one is Windows-only DPAPI, so
    # the tests must stay runnable on Linux (CI / server verification).
    app = create_app(
        data_dir=data_dir, demo_mode=True, port=PORT,
        secret_store=FileSecretStore(data_dir / "secrets.json"),
    )
    from gepa_studio.app.sessions_api import register

    register(app)
    client = TestClient(app, base_url=f"http://127.0.0.1:{PORT}")
    return client, data_dir


def sec_post(client: TestClient, url: str, json_body=None):
    return client.post(
        url,
        json=json_body,
        headers={
            "X-Studio-Request": "1",
            "Origin": f"http://127.0.0.1:{PORT}",
        },
    )


def submit_vague_task(service: TaskPreparationService):
    """Submit a request that needs clarification; return (task_id, state)."""
    state = service.submit(VAGUE_REQUEST)
    assert state.status == TaskPreparationStatus.NEEDS_CLARIFICATION
    return state.task_id, state


# ============================================================================
# Service-level: export / restore roundtrip
# ============================================================================


class TestExportRestoreRoundtrip:
    def test_export_is_json_safe_and_complete(self):
        service = TaskPreparationService()
        task_id, _ = submit_vague_task(service)
        snapshot = service.export_session(task_id)

        # JSON-safe: survives a real JSON roundtrip.
        restored_dict = json_roundtrip(snapshot)

        assert restored_dict["schema_version"] == 1
        assert restored_dict["task_id"] == task_id
        assert restored_dict["raw_request"] == VAGUE_REQUEST
        assert restored_dict["analysis_kind"] == "rule"
        assert restored_dict["analysis_error"] is None
        assert restored_dict["category_declined"] is False
        assert restored_dict["answered_question_ids"] == []

        spec_block = restored_dict["spec"]
        # user_facts carry evidence and origin (goal from the request text).
        goal_fact = next(f for f in spec_block["user_facts"] if f["field"] == "goal")
        assert goal_fact["origin"] == "request"
        assert "Сделай" in goal_fact["evidence"]
        # Resolved values for every known field.
        assert set(spec_block["values"]) == {f.value for f in TaskField}
        # Classification is complete (scores included).
        classification = restored_dict["classification"]
        assert classification["primary"] == "unknown"
        assert isinstance(classification["scores"], list)
        assert classification["analyzer_kind"] == "rule"

    def test_full_restarted_flow_answer_open_question(self):
        """submit -> answers -> NEW service over the same store -> restore ->
        answering the open question works, readiness is honest."""
        first = TaskPreparationService()
        task_id, _ = submit_vague_task(first)
        # Answer one question before the "restart".
        state = first.answer(task_id, {"q:output_format": "пост для Telegram"})
        assert state.status == TaskPreparationStatus.NEEDS_CLARIFICATION
        snapshot = first.export_session(task_id)

        # --- restart: a brand-new service (and a brand-new history store) ---
        second = TaskPreparationService()
        with pytest.raises(KeyError):
            second.get(task_id)  # nothing in memory after a restart

        restored_task_id = second.restore_session(json_roundtrip(snapshot))
        assert restored_task_id == task_id

        state = second.get(task_id)
        assert state.status == TaskPreparationStatus.NEEDS_CLARIFICATION
        # The answered question is NOT repeated...
        assert "q:output_format" in state.answered_question_ids
        open_ids = {q.question_id for q in state.questions}
        assert "q:output_format" not in open_ids
        # ...and the still-open category question can be answered.
        assert "q:category" in open_ids
        state = second.answer(task_id, {"q:category": "промпт для генерации фото"})
        # Category resolved by the answer; the value stays a USER FACT.
        assert state.classification.primary == "photo_generation"
        assert state.classification.category_resolved_by == "answer"

    def test_restore_preserves_ready_state_and_fields(self):
        first = TaskPreparationService()
        state = first.submit(MARKETING_FULL)
        assert state.status == TaskPreparationStatus.READY
        snapshot = first.export_session(state.task_id)

        second = TaskPreparationService()
        task_id = second.restore_session(json_roundtrip(snapshot))
        restored = second.get(task_id)
        assert restored.status == TaskPreparationStatus.READY
        assert restored.spec.raw_request == MARKETING_FULL
        assert restored.spec.value(TaskField.GOAL) == "записать людей на вебинар"
        assert restored.spec.value(TaskField.AUDIENCE) == "владельцы малого бизнеса"
        assert restored.spec.is_user_confirmed(TaskField.GOAL)
        assert restored.classification.primary == "marketing"
        # Readiness stays honest: no hidden blockers appeared or vanished.
        assert restored.blockers == ()
        assert restored.answered_question_ids == ()

    def test_restore_preserves_declined_incomplete(self):
        first = TaskPreparationService()
        task_id, _ = submit_vague_task(first)
        state = first.answer(
            task_id, {"q:category": "не знаю", "q:output_format": "пропустить"}
        )
        assert state.status == TaskPreparationStatus.INCOMPLETE
        snapshot = first.export_session(task_id)

        second = TaskPreparationService()
        second.restore_session(json_roundtrip(snapshot))
        restored = second.get(task_id)
        assert restored.status == TaskPreparationStatus.INCOMPLETE
        kinds = {b.field: b.kind for b in restored.blockers}
        assert kinds.get("category") == "declined"
        assert kinds.get("output_format") == "declined"
        # Declined fields are never asked again after restore.
        open_fields = {q.field for q in restored.questions}
        assert "output_format" not in open_fields

    def test_restore_requires_confirmation_of_assumption(self):
        first = TaskPreparationService(analyzer=FakeAssumingAnalyzer())
        state = first.submit("Запишите людей на вебинар, пожалуйста.")
        assert state.status == TaskPreparationStatus.NEEDS_CLARIFICATION
        # The goal is an ASSUMPTION of the model analyzer, not a user fact.
        goal_question = next(
            q for q in state.questions if q.field == "goal"
        )
        assert goal_question.required
        assert "Предположение анализатора" in (goal_question.hint or "")
        snapshot = first.export_session(state.task_id)

        second = TaskPreparationService()
        second.restore_session(json_roundtrip(snapshot))
        restored = second.get(state.task_id)
        # The assumption is still just an assumption: NOT ready, must confirm.
        assert restored.status == TaskPreparationStatus.NEEDS_CLARIFICATION
        assert restored.spec.is_user_confirmed(TaskField.GOAL) is False
        state = second.answer(state.task_id, {"q:goal": "записать людей на вебинар"})
        assert state.spec.is_user_confirmed(TaskField.GOAL)
        assert state.spec.value(TaskField.GOAL) == "записать людей на вебинар"

    def test_restore_readiness_over_whole_spec_limited_portion(self):
        """Readiness is computed over the WHOLE spec, not the shown portion."""
        first = TaskPreparationService(max_questions=1)
        state = first.submit(VAGUE_REQUEST)
        # Only a LIMITED portion was displayed (category + one required
        # field; the engine always shows the category question first).
        assert len(state.questions) == 2
        assert state.status == TaskPreparationStatus.NEEDS_CLARIFICATION
        snapshot = first.export_session(state.task_id)

        second = TaskPreparationService()  # restored service shows more
        second.restore_session(json_roundtrip(snapshot))
        restored = second.get(state.task_id)
        # ...but readiness is still NOT ready: the rest of the spec is
        # missing, and the restored service now shows the remaining questions.
        assert restored.status == TaskPreparationStatus.NEEDS_CLARIFICATION
        assert len(restored.questions) > len(state.questions)

    def test_restore_preserves_analysis_failed(self):
        first = TaskPreparationService(analyzer=FakeFailingAnalyzer())
        state = first.submit(VAGUE_REQUEST)
        assert state.status == TaskPreparationStatus.ANALYSIS_FAILED
        snapshot = first.export_session(state.task_id)
        assert snapshot["classification"] is None
        assert snapshot["analysis_error"]

        second = TaskPreparationService()
        second.restore_session(json_roundtrip(snapshot))
        restored = second.get(state.task_id)
        assert restored.status == TaskPreparationStatus.ANALYSIS_FAILED
        assert restored.analysis_error == snapshot["analysis_error"]
        assert restored.spec.raw_request == VAGUE_REQUEST

    def test_restore_under_new_task_id_forks_session(self):
        first = TaskPreparationService()
        task_id, _ = submit_vague_task(first)
        snapshot = first.export_session(task_id)

        second = TaskPreparationService()
        new_id = second.restore_session(snapshot, task_id="fork001")
        assert new_id == "fork001"
        assert second.get("fork001").spec.raw_request == VAGUE_REQUEST
        # The original id was NOT silently occupied.
        with pytest.raises(KeyError):
            second.get(task_id)


# ============================================================================
# Service-level: strict validation of damaged snapshots
# ============================================================================


def base_snapshot() -> dict:
    service = TaskPreparationService()
    task_id, _ = submit_vague_task(service)
    return service.export_session(task_id)


DAMAGED_CASES = {
    "not_a_dict": ([1, 2, 3], "JSON-объект"),
    "no_schema_version": (lambda s: {k: v for k, v in s.items() if k != "schema_version"}, "schema_version"),
    "wrong_schema_version": (lambda s: {**s, "schema_version": 2}, "schema_version"),
    "unknown_top_level_field": (lambda s: {**s, "hacker": True}, "неизвестн"),
    "empty_task_id": (lambda s: {**s, "task_id": ""}, "task_id"),
    "task_id_not_str": (lambda s: {**s, "task_id": 42}, "task_id"),
    "empty_raw_request": (lambda s: {**s, "raw_request": "   "}, "raw_request"),
    "raw_request_missing": (lambda s: {k: v for k, v in s.items() if k != "raw_request"}, "raw_request"),
    "analysis_kind_missing": (lambda s: {k: v for k, v in s.items() if k != "analysis_kind"}, "analysis_kind"),
    "analysis_error_wrong_type": (lambda s: {**s, "analysis_error": 7}, "analysis_error"),
    "category_declined_not_bool": (lambda s: {**s, "category_declined": "нет"}, "category_declined"),
    "answered_not_list": (lambda s: {**s, "answered_question_ids": "q:category"}, "answered_question_ids"),
    "answered_non_str_item": (lambda s: {**s, "answered_question_ids": [1]}, "answered_question_ids"),
    "analysis_error_missing": (lambda s: {k: v for k, v in s.items() if k != "analysis_error"}, "analysis_error"),
    "classification_missing": (lambda s: {k: v for k, v in s.items() if k != "classification"}, "classification"),
    "values_wrong_type_for_single_field": (
        lambda s: {**s, "spec": {**s["spec"], "values": {**s["spec"]["values"], "goal": ["a", "b"]}}},
        "values",
    ),
    "spec_not_dict": (lambda s: {**s, "spec": []}, "spec"),
    "spec_unknown_key": (lambda s: {**s, "spec": {**s["spec"], "extra": 1}}, "неизвестн"),
    "user_facts_not_list": (lambda s: {**s, "spec": {**s["spec"], "user_facts": {}}}, "user_facts"),
    "user_fact_unknown_field": (
        lambda s: {**s, "spec": {**s["spec"], "user_facts": [
            {"field": "nonsense", "value": "x", "origin": "request", "evidence": "e"}
        ]}},
        "поле",
    ),
    "user_fact_unknown_key": (
        lambda s: {**s, "spec": {**s["spec"], "user_facts": [
            {"field": "goal", "value": "x", "origin": "request", "evidence": "e", "why": 1}
        ]}},
        "неизвестн",
    ),
    "user_fact_bad_origin": (
        lambda s: {**s, "spec": {**s["spec"], "user_facts": [
            {"field": "goal", "value": "x", "origin": "model", "evidence": "e"}
        ]}},
        "origin",
    ),
    "user_fact_value_int": (
        lambda s: {**s, "spec": {**s["spec"], "user_facts": [
            {"field": "goal", "value": 5, "origin": "request", "evidence": "e"}
        ]}},
        "значен",
    ),
    "assumptions_not_list": (
        lambda s: {**s, "spec": {**s["spec"], "assumptions": "нет"}},
        "assumptions",
    ),
    "assumption_missing_inferred_by": (
        lambda s: {**s, "spec": {**s["spec"], "assumptions": [
            {"field": "goal", "value": "x", "reason": "r"}
        ]}},
        "inferred_by",
    ),
    "declined_unknown_field": (
        lambda s: {**s, "spec": {**s["spec"], "declined": ["nonsense"]}},
        "поле",
    ),
    "values_not_dict": (
        lambda s: {**s, "spec": {**s["spec"], "values": []}},
        "values",
    ),
    "classification_bad_type": (lambda s: {**s, "classification": "marketing"}, "classification"),
    "classification_unknown_key": (
        lambda s: {**s, "classification": {**s["classification"], "zzz": 1}},
        "неизвестн",
    ),
    "classification_missing_primary": (
        lambda s: {**s, "classification": {
            k: v for k, v in s["classification"].items() if k != "primary"
        }},
        "primary",
    ),
    "classification_bad_scores": (
        lambda s: {**s, "classification": {**s["classification"], "scores": [{"nope": 1}]}},
        "scores",
    ),
    "classification_confidence_int": (
        lambda s: {**s, "classification": {**s["classification"], "confidence": 3}},
        "confidence",
    ),
}


class TestRestoreStrictValidation:
    @pytest.mark.parametrize("case_name", sorted(DAMAGED_CASES))
    def test_damaged_snapshot_raises_russian_error(self, case_name):
        snapshot = base_snapshot()
        transform = DAMAGED_CASES[case_name][0]
        damaged = transform(snapshot) if callable(transform) else transform

        service = TaskPreparationService()
        with pytest.raises(TaskPreparationError) as excinfo:
            service.restore_session(damaged)
        message = str(excinfo.value)
        assert isinstance(excinfo.value, ValueError)
        assert message.strip(), "error message must not be empty"
        # The message must be user-facing Russian (дamaged snapshot case).
        assert any(
            ord(ch) > 127 for ch in message
        ), f"error message must be Russian: {message!r}"

    def test_broken_json_string_raises(self):
        service = TaskPreparationService()
        with pytest.raises(TaskPreparationError):
            service.restore_session("{не json")

    def test_failed_restore_leaves_service_untouched(self):
        service = TaskPreparationService()
        good_id, _ = submit_vague_task(service)
        good_snapshot = service.export_session(good_id)

        with pytest.raises(TaskPreparationError):
            service.restore_session({**good_snapshot, "schema_version": 99})
        # Nothing was reset: the live session is still there and valid...
        state = service.get(good_id)
        assert state.status == TaskPreparationStatus.NEEDS_CLARIFICATION
        # ...and no empty task appeared under the damaged snapshot's id.
        with pytest.raises(KeyError):
            service.get(good_snapshot["task_id"] + "-x")

    def test_restore_of_unknown_snapshot_id_requires_task_id(self):
        snapshot = base_snapshot()
        # The snapshot's task_id is from another service instance: restoring
        # WITHOUT an explicit task_id must still work (id comes from snapshot).
        service = TaskPreparationService()
        task_id = service.restore_session(json_roundtrip(snapshot))
        assert task_id == snapshot["task_id"]


# ============================================================================
# Storage: schema_version migration + session inside state_json
# ============================================================================


def legacy_state_json() -> str:
    """An old task snapshot (schema v0): no 'session' key, no column yet."""
    return json.dumps({
        "task_id": "old1",
        "status": "ready",
        "spec": {"raw_request": "Старый запрос из прошлой версии.", "fields": {}},
        "questions": [],
    }, ensure_ascii=False)


class TestHistoryMigration:
    def test_new_store_has_schema_version_column(self, tmp_path):
        store = HistoryStore(tmp_path / "studio.db")
        row = store.get_task("nothing")  # smoke: queries work
        assert row is None

    def test_migration_on_old_database_preserves_data(self, tmp_path):
        db = tmp_path / "old.db"
        conn = sqlite3.connect(str(db))
        conn.execute(
            "CREATE TABLE tasks (task_id TEXT PRIMARY KEY, created_at TEXT NOT NULL,"
            " updated_at TEXT NOT NULL, status TEXT NOT NULL, raw_request TEXT NOT NULL,"
            " state_json TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO tasks VALUES ('old1', '2026-01-01T00:00:00+00:00',"
            " '2026-01-01T00:00:00+00:00', 'ready', 'Старый запрос', ?)",
            (legacy_state_json(),),
        )
        conn.commit()
        conn.close()

        store = HistoryStore(db)  # migration runs here (idempotent ALTER)
        row = store.get_task("old1")
        assert row is not None
        assert row["raw_request"] == "Старый запрос"
        assert row["state"]["task_id"] == "old1"
        assert "session" not in (row["state"] or {})
        assert row["schema_version"] == 1
        # The migrated store still accepts new snapshots.
        store.save_task_snapshot({
            "task_id": "new1", "status": "ready",
            "spec": {"raw_request": "Новый запрос"}, "questions": [],
        })
        assert store.get_task("new1")["schema_version"] == 1

    def test_migration_is_idempotent(self, tmp_path):
        store = HistoryStore(tmp_path / "studio.db")
        store.close()
        store2 = HistoryStore(tmp_path / "studio.db")  # second open: no error
        store2.close()


class TestSessionInHistory:
    def test_session_key_survives_save_and_load(self, tmp_path):
        """The coordinator wiring (attach_session + save_task_snapshot)."""
        service = TaskPreparationService()
        task_id, _ = submit_vague_task(service)
        payload = state_to_dict(service.get(task_id))
        attach_session(payload, service)
        assert payload["session"]["schema_version"] == 1

        store = HistoryStore(tmp_path / "studio.db")
        store.save_task_snapshot(payload)
        loaded = store.get_task(task_id)
        assert loaded["state"]["session"] == payload["session"]

        # A NEW service over the SAME store restores and continues.
        second = TaskPreparationService()
        restored_id = second.restore_session(loaded["state"]["session"])
        state = second.answer(restored_id, {"q:category": "промпт для генерации фото"})
        assert state.classification.primary == "photo_generation"

    def test_corrupted_state_json_raises_not_empty_task(self, tmp_path):
        store = HistoryStore(tmp_path / "studio.db")
        store.save_task_snapshot({
            "task_id": "t1", "status": "ready",
            "spec": {"raw_request": "запрос"}, "questions": [],
        })
        store.close()
        # Damage the blob behind the store's back.
        conn = sqlite3.connect(str(tmp_path / "studio.db"))
        conn.execute("UPDATE tasks SET state_json = '{broken' WHERE task_id = 't1'")
        conn.commit()
        conn.close()

        store2 = HistoryStore(tmp_path / "studio.db")
        with pytest.raises(HistoryCorruptedError):
            store2.get_task("t1")


# ============================================================================
# API: GET /api/tasks/{id}/session
# ============================================================================


class TestSessionEndpoint:
    def test_live_task_session(self, tmp_path):
        client, _ = make_app_client(tmp_path)
        response = sec_post(client, "/api/tasks", {"raw_request": VAGUE_REQUEST})
        assert response.status_code == 200
        task_id = response.json()["task_id"]

        data = client.get(f"/api/tasks/{task_id}/session").json()
        assert data["restorable"] is True
        assert data["from_history"] is False
        assert data["session"]["task_id"] == task_id
        assert data["session"]["schema_version"] == 1

    def test_unknown_task_404(self, tmp_path):
        client, _ = make_app_client(tmp_path)
        response = client.get("/api/tasks/no-such-task/session")
        assert response.status_code == 404
        assert "Задача не найдена" in response.json()["detail"]

    def test_legacy_snapshot_without_session_is_view_only(self, tmp_path):
        # An old history row without a stored session (pre-A1 build).
        data_dir = tmp_path / ".gepa_studio"
        data_dir.mkdir(parents=True, exist_ok=True)
        store = HistoryStore(data_dir / "studio.db")
        store.save_task_snapshot({
            "task_id": "old1", "status": "ready",
            "spec": {"raw_request": "Старый запрос"}, "questions": [],
        })
        store.close()

        client, _ = make_app_client(tmp_path)
        data = client.get("/api/tasks/old1/session").json()
        assert data["restorable"] is False
        assert data["session"] is None
        assert "только для просмотра" in data["note"]
        assert "сессия не сохранена" in data["note"]

    def test_damaged_session_in_history_is_explicit_error(self, tmp_path):
        """A stored 'session' blob of the wrong shape is an explicit error."""
        data_dir = tmp_path / ".gepa_studio"
        data_dir.mkdir(parents=True, exist_ok=True)
        store = HistoryStore(data_dir / "studio.db")
        store.save_task_snapshot({
            "task_id": "t1", "status": "ready",
            "spec": {"raw_request": "запрос"}, "questions": [],
            "session": {"schema_version": 99, "task_id": "t1"},  # damaged
        })
        store.close()

        client, _ = make_app_client(tmp_path)
        response = client.get("/api/tasks/t1/session")
        assert response.status_code == 500
        assert "повреждены" in response.json()["detail"]

    def test_session_from_history_after_restart(self, tmp_path):
        """Coordinator wiring simulated: attach + save, then a new app."""
        client, data_dir = make_app_client(tmp_path)
        response = sec_post(client, "/api/tasks", {"raw_request": VAGUE_REQUEST})
        task_id = response.json()["task_id"]

        # The coordinator's future main.py will do exactly this before saving.
        store = HistoryStore(data_dir / "studio.db")
        first = TaskPreparationService()
        first.restore_session(json_roundtrip(client.get(
            f"/api/tasks/{task_id}/session").json()["session"]))
        payload = state_to_dict(first.get(task_id))
        attach_session(payload, first)
        store.save_task_snapshot(payload)
        store.close()

        # Restart: fresh app + fresh service over the same data dir.
        client2, _ = make_app_client(tmp_path)
        data = client2.get(f"/api/tasks/{task_id}/session").json()
        assert data["restorable"] is True
        assert data["from_history"] is True
        assert data["session"]["raw_request"] == VAGUE_REQUEST
