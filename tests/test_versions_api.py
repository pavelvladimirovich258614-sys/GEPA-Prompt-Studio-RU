"""Prompt version history tests (workstream A, task A2, contract §A2).

Covered:
- prompt_versions storage: per-task continuous numbering, append-only
  history (a saved version is never rewritten), persistence across
  restarts, strict validation (source set, non-empty text);
- requirements_signature(spec): deterministic hash of the significant
  requirement fields (goal, audience, constraints, output_format,
  output_language, evaluation_criteria) INCLUDING value provenance —
  a user fact vs an assumption with the same value hash differently,
  declined vs missing differ;
- API (sessions_api.py, registered via register(app) — main.py belongs to
  the coordinator): GET/POST /api/tasks/{id}/versions, GET
  /api/versions/{id}, POST /api/versions/{id}/restore, GET
  /api/versions/{id}/export?format=txt|md|json;
- needs_review is computed on read: a version whose signature differs from
  the CURRENT task requirements is flagged «требует проверки»;
- legacy runs (stored before versioning, no version binding) are honestly
  marked in run responses (prompt_version_legacy=true).
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from gepa_studio.app import create_app
from gepa_studio.app.schemas import run_to_response
from gepa_studio.storage import HistoryStore
from gepa_studio.task import TaskSpec, TaskField
from gepa_studio.task.spec import requirements_signature

PORT = 8765

MARKETING_FULL = (
    "Напиши продающий пост для Telegram-канала о новых курсах. "
    "Цель: записать людей на вебинар. Аудитория: владельцы малого бизнеса. "
    "Формат: пост до 800 символов. Язык: русский. "
    "Ограничения: без обещаний дохода."
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def make_app_client(tmp_path):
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


def create_ready_task(client: TestClient) -> str:
    response = sec_post(client, "/api/tasks", {"raw_request": MARKETING_FULL})
    assert response.status_code == 200
    state = response.json()
    assert state["status"] == "ready"
    return state["task_id"]


def create_manual_version(client: TestClient, task_id: str, text: str, **extra) -> dict:
    body = {"text": text, "source": "manual"}
    body.update(extra)
    response = sec_post(client, f"/api/tasks/{task_id}/versions", body)
    assert response.status_code == 201, response.text
    return response.json()


# ============================================================================
# requirements_signature (spec.py)
# ============================================================================


class TestRequirementsSignature:
    def _spec_with_fact(self, field: TaskField, value, *, origin="answer", evidence="e"):
        spec = TaskSpec(raw_request="запрос")
        spec.set_user_fact(field, value, origin=origin, evidence=evidence)
        return spec

    def test_deterministic(self):
        spec = self._spec_with_fact(TaskField.GOAL, "записать на вебинар")
        assert requirements_signature(spec) == requirements_signature(spec)

    def test_value_change_changes_signature(self):
        spec1 = self._spec_with_fact(TaskField.GOAL, "записать на вебинар")
        spec2 = self._spec_with_fact(TaskField.GOAL, "продать курс")
        assert requirements_signature(spec1) != requirements_signature(spec2)

    def test_provenance_matters_fact_vs_assumption(self):
        """Same value, different origin: fact vs labeled assumption."""
        fact_spec = self._spec_with_fact(TaskField.GOAL, "одинаковое значение")
        assumption_spec = TaskSpec(raw_request="запрос")
        assumption_spec.add_assumption(
            TaskField.GOAL, "одинаковое значение", inferred_by="rule", reason="r"
        )
        assert (
            requirements_signature(fact_spec)
            != requirements_signature(assumption_spec)
        )

    def test_declined_vs_missing_differ(self):
        declined = TaskSpec(raw_request="запрос")
        declined.declare_declined(TaskField.AUDIENCE)
        missing = TaskSpec(raw_request="запрос")
        assert (
            requirements_signature(declined) != requirements_signature(missing)
        )

    def test_multi_value_and_order(self):
        spec1 = self._spec_with_fact(
            TaskField.CONSTRAINTS, ("не более 500 символов", "без сленга")
        )
        spec2 = self._spec_with_fact(
            TaskField.CONSTRAINTS, ("не более 500 символов", "без сленга")
        )
        spec3 = self._spec_with_fact(
            TaskField.CONSTRAINTS, ("без сленга", "не более 500 символов")
        )
        assert requirements_signature(spec1) == requirements_signature(spec2)
        assert requirements_signature(spec1) != requirements_signature(spec3)

    def test_non_significant_field_ignored(self):
        """target_model/source_data are NOT part of the requirements hash."""
        spec1 = TaskSpec(raw_request="запрос")
        spec1.set_user_fact(TaskField.GOAL, "цель", origin="answer", evidence="e")
        spec2 = TaskSpec(raw_request="запрос")
        spec2.set_user_fact(TaskField.GOAL, "цель", origin="answer", evidence="e")
        spec2.set_user_fact(
            TaskField.TARGET_MODEL, "gpt-4o", origin="answer", evidence="e"
        )
        assert requirements_signature(spec1) == requirements_signature(spec2)

    def test_signature_is_a_string(self):
        spec = self._spec_with_fact(TaskField.GOAL, "цель")
        signature = requirements_signature(spec)
        assert isinstance(signature, str)
        assert signature  # non-empty


# ============================================================================
# Storage: prompt_versions table
# ============================================================================


class TestVersionStorage:
    def test_save_and_numbering_per_task(self, tmp_path):
        store = HistoryStore(tmp_path / "studio.db")
        first = store.save_prompt_version(
            "t1", "Текст v1", source="manual", note="первая"
        )
        second = store.save_prompt_version("t1", "Текст v2", source="manual")
        other = store.save_prompt_version("t2", "Другая задача", source="template")
        assert first["version_number"] == 1
        assert second["version_number"] == 2  # continuous within the task
        assert other["version_number"] == 1  # independent per task
        assert first["version_id"] != second["version_id"]
        assert first["schema_version"] == 1
        assert first["task_signature"] is None
        assert first["parent_version_id"] is None

    def test_history_is_append_only(self, tmp_path):
        store = HistoryStore(tmp_path / "studio.db")
        first = store.save_prompt_version("t1", "Текст v1", source="manual")
        store.save_prompt_version("t1", "Текст v2", source="manual")
        again = store.get_prompt_version(first["version_id"])
        assert again["text"] == "Текст v1"
        assert again["version_number"] == 1
        versions = store.list_prompt_versions("t1")
        assert [v["version_number"] for v in versions] == [1, 2]
        assert [v["text"] for v in versions] == ["Текст v1", "Текст v2"]

    def test_persistence_across_restart(self, tmp_path):
        store = HistoryStore(tmp_path / "studio.db")
        saved = store.save_prompt_version(
            "t1", "Текст", source="experiment", task_signature="sig1:abc"
        )
        store.close()
        store2 = HistoryStore(tmp_path / "studio.db")
        loaded = store2.get_prompt_version(saved["version_id"])
        assert loaded["text"] == "Текст"
        assert loaded["source"] == "experiment"
        assert loaded["task_signature"] == "sig1:abc"

    def test_validation_errors(self, tmp_path):
        store = HistoryStore(tmp_path / "studio.db")
        with pytest.raises(ValueError):
            store.save_prompt_version("", "текст", source="manual")
        with pytest.raises(ValueError):
            store.save_prompt_version("t1", "   ", source="manual")
        with pytest.raises(ValueError):
            store.save_prompt_version("t1", "текст", source="hacker")
        with pytest.raises(ValueError):
            store.save_prompt_version("t1", "текст", source="manual", note=5)
        with pytest.raises(ValueError):
            store.save_prompt_version("t1", "текст", source="manual",
                                      parent_version_id="missing")
        # The failed attempts left no rows behind.
        assert store.list_prompt_versions("t1") == []

    def test_parent_must_belong_to_same_task(self, tmp_path):
        store = HistoryStore(tmp_path / "studio.db")
        parent = store.save_prompt_version("t1", "Родитель", source="manual")
        with pytest.raises(ValueError):
            store.save_prompt_version(
                "t2", "Ребёнок", source="manual",
                parent_version_id=parent["version_id"],
            )

    def test_get_unknown_version_returns_none(self, tmp_path):
        store = HistoryStore(tmp_path / "studio.db")
        assert store.get_prompt_version("missing") is None


# ============================================================================
# API: versions endpoints
# ============================================================================


class TestVersionsAPI:
    def test_create_manual_versions_and_list(self, tmp_path):
        client, _ = make_app_client(tmp_path)
        task_id = create_ready_task(client)
        v1 = create_manual_version(
            client, task_id, "Первый черновик промпта", note="начало"
        )
        v2 = create_manual_version(client, task_id, "Второй вариант промпта")
        assert v1["version_number"] == 1
        assert v1["source"] == "manual"
        assert v1["note"] == "начало"
        assert v1["needs_review"] is False  # requirements unchanged
        assert v1["task_signature"]
        assert v2["version_number"] == 2
        assert v1["version_id"] != v2["version_id"]

        listing = client.get(f"/api/tasks/{task_id}/versions").json()
        numbers = [v["version_number"] for v in listing["versions"]]
        assert numbers == [1, 2]
        first = listing["versions"][0]
        assert set(first) >= {
            "version_id", "version_number", "source", "created_at",
            "note", "needs_review", "length", "preview",
        }
        assert first["length"] == len("Первый черновик промпта")
        assert "черновик" in first["preview"]

    def test_needs_review_after_requirements_change(self, tmp_path):
        client, _ = make_app_client(tmp_path)
        task_id = create_ready_task(client)
        v1 = create_manual_version(client, task_id, "Промпт без критериев")

        # The task has an open OPTIONAL question (evaluation criteria are not
        # in MARKETING_FULL). Answering it CHANGES the requirements -> the
        # existing version must be flagged for review.
        state = client.get(f"/api/tasks/{task_id}").json()
        open_questions = state["questions"]
        criteria = next(
            q for q in open_questions if q["field"] == "evaluation_criteria"
        )
        answer = sec_post(
            client,
            f"/api/tasks/{task_id}/answers",
            {"answers": {criteria["question_id"]: "есть призыв к действию"}},
        )
        assert answer.status_code == 200

        listing = client.get(f"/api/tasks/{task_id}/versions").json()
        flagged = next(
            v for v in listing["versions"] if v["version_id"] == v1["version_id"]
        )
        assert flagged["needs_review"] is True
        assert listing["current_signature"] != v1["task_signature"]

        # A version saved AFTER the change is consistent with the task again.
        v2 = create_manual_version(client, task_id, "Промпт с учётом критериев")
        assert v2["needs_review"] is False

    def test_restore_creates_new_version(self, tmp_path):
        client, _ = make_app_client(tmp_path)
        task_id = create_ready_task(client)
        v1 = create_manual_version(client, task_id, "Старый текст промпта")
        create_manual_version(client, task_id, "Новый текст промпта")

        response = sec_post(client, f"/api/versions/{v1['version_id']}/restore")
        assert response.status_code == 201
        restored = response.json()
        assert restored["source"] == "restore"
        assert restored["text"] == "Старый текст промпта"
        assert restored["parent_version_id"] == v1["version_id"]
        assert restored["version_number"] == 3  # appended, not overwritten
        # The original version is untouched.
        original = client.get(f"/api/versions/{v1['version_id']}").json()
        assert original["text"] == "Старый текст промпта"
        assert original["version_number"] == 1

    def test_restore_unknown_version_404(self, tmp_path):
        client, _ = make_app_client(tmp_path)
        response = sec_post(client, "/api/versions/no-such/restore")
        assert response.status_code == 404

    def test_get_version_and_404(self, tmp_path):
        client, _ = make_app_client(tmp_path)
        task_id = create_ready_task(client)
        v1 = create_manual_version(client, task_id, "Текст версии")
        data = client.get(f"/api/versions/{v1['version_id']}").json()
        assert data["text"] == "Текст версии"
        assert data["task_id"] == task_id
        assert data["needs_review"] is False
        assert client.get("/api/versions/missing").status_code == 404

    def test_create_validations(self, tmp_path):
        client, _ = make_app_client(tmp_path)
        task_id = create_ready_task(client)
        # Empty text.
        response = sec_post(client, f"/api/tasks/{task_id}/versions",
                            {"text": "   ", "source": "manual"})
        assert response.status_code == 400
        # Unknown source.
        response = sec_post(client, f"/api/tasks/{task_id}/versions",
                            {"text": "текст", "source": "template"})
        assert response.status_code == 400
        # Unknown parent.
        response = sec_post(client, f"/api/tasks/{task_id}/versions",
                            {"text": "текст", "source": "manual",
                             "parent_version_id": "missing"})
        assert response.status_code == 400
        # Unknown task.
        response = sec_post(client, "/api/tasks/no-such/versions",
                            {"text": "текст", "source": "manual"})
        assert response.status_code == 404

    def test_export_formats(self, tmp_path):
        client, _ = make_app_client(tmp_path)
        task_id = create_ready_task(client)
        v1 = create_manual_version(
            client, task_id, "Текст для экспорта", note="заметка"
        )
        txt = client.get(
            f"/api/versions/{v1['version_id']}/export", params={"format": "txt"}
        )
        assert txt.status_code == 200
        assert txt.text == "Текст для экспорта"

        md = client.get(
            f"/api/versions/{v1['version_id']}/export", params={"format": "md"}
        )
        assert md.status_code == 200
        assert "Текст для экспорта" in md.text
        assert "заметка" in md.text
        assert task_id in md.text

        js = client.get(
            f"/api/versions/{v1['version_id']}/export", params={"format": "json"}
        )
        assert js.status_code == 200
        payload = js.json()
        assert payload["text"] == "Текст для экспорта"
        assert payload["task_id"] == task_id

        bad = client.get(
            f"/api/versions/{v1['version_id']}/export", params={"format": "xml"}
        )
        assert bad.status_code == 400

    def test_versions_unknown_task_404(self, tmp_path):
        client, _ = make_app_client(tmp_path)
        response = client.get("/api/tasks/no-such/versions")
        assert response.status_code == 404


# ============================================================================
# Legacy runs: honest marker in run responses
# ============================================================================


class TestLegacyRunMarker:
    def test_run_without_version_is_legacy(self):
        run = {
            "run_id": "r1", "task_id": "t1", "mode": "QUICK", "status": "completed",
            "demo": True, "params": {"mode": "QUICK"}, "result": {},
            "seed_prompt_text": "seed", "best_prompt_text": None,
            "error": None, "created_at": "2026-01-01", "finished_at": None,
            "cost": {},
        }
        data = run_to_response(run)
        assert data["prompt_version_id"] is None
        assert data["prompt_version_legacy"] is True

    def test_run_with_version_is_bound(self):
        run = {
            "run_id": "r2", "task_id": "t1", "mode": "QUICK", "status": "completed",
            "demo": True,
            "params": {"prompt_version_id": "v123"},
            "result": {}, "seed_prompt_text": "seed", "best_prompt_text": None,
            "error": None, "created_at": "2026-01-01", "finished_at": None,
            "cost": {},
        }
        data = run_to_response(run)
        assert data["prompt_version_id"] == "v123"
        assert data["prompt_version_legacy"] is False
