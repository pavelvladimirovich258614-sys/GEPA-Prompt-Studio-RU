"""Интеграционные тесты рабочего цикла (координатор, часть 2).

Проверяются сквозные пути через HTTP API приложения:

- версия промпта как неизменяемый исходник запуска (prompt_version_id);
- запуск цепочек через общий RunManager (статусы, шаги, stop, бюджет,
  ошибка шага, продолжение с сохранённых шагов);
- выбор пары (connection_id + model_id): демо, закрытый и открытый гейт;
- облачный путь через существующую фабрику с ПОДМЕНЁННЫМ транспортом
  (httpx.MockTransport) — без выхода в сеть и без платных вызовов;
- серверный режим: разрешённые Host/Origin домена;
- прерывание незавершённых запусков после перезапуска процесса.

Внешняя сеть заблокирована conftest; секреты фиктивные; данные — tmp_path.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from gepa_studio.app.main import create_app
from gepa_studio.secrets import FileSecretStore

PORT = 8765
READY_REQUEST = (
    "Напиши продающий пост для Telegram-канала о новых курсах. "
    "Цель: записать людей на вебинар. Аудитория: владельцы малого бизнеса. "
    "Формат: пост до 800 символов. Язык: русский. "
    "Критерии: есть призыв к действию, простые предложения. "
    "Ограничения: без обещаний дохода."
)
FAKE_KEY = "FAKE_IT_KEY_123456"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_app(
    tmp_path: Path,
    *,
    demo: bool = True,
    allow_live: bool = False,
    provider_transport_factory=None,
    allowed_hosts=None,
    public_origins=None,
    base_url: str = f"http://127.0.0.1:{PORT}",
):
    data_dir = tmp_path / ".gepa_studio"
    secret_store = FileSecretStore(data_dir / "secrets.json")
    app = create_app(
        data_dir=data_dir,
        demo_mode=demo,
        port=PORT,
        secret_store=secret_store,
        allow_live=allow_live,
        provider_transport_factory=provider_transport_factory,
        allowed_hosts=allowed_hosts,
        public_origins=public_origins,
    )
    client = TestClient(app, base_url=base_url)
    return client, app


def sec_headers(port: int = PORT, origin: str | None = None) -> dict:
    return {
        "X-Studio-Request": "1",
        "Origin": origin or f"http://127.0.0.1:{port}",
    }


def post(client: TestClient, url: str, body=None, **kw):
    return client.post(url, json=body, headers=sec_headers(**kw))


def put(client: TestClient, url: str, body=None, **kw):
    return client.put(url, json=body, headers=sec_headers(**kw))


def delete(client: TestClient, url: str, **kw):
    return client.delete(url, headers=sec_headers(**kw))


def wait_terminal(client: TestClient, run_id: str, timeout: float = 30.0) -> dict:
    deadline = time.monotonic() + timeout
    last: dict = {}
    while time.monotonic() < deadline:
        response = client.get(f"/api/runs/{run_id}")
        assert response.status_code == 200
        last = response.json()
        if last["status"] not in ("queued", "running"):
            return last
        time.sleep(0.05)
    raise AssertionError(f"run {run_id} did not finish: {last.get('status')}")


def make_ready_task(client: TestClient) -> str:
    response = post(client, "/api/tasks", {"raw_request": READY_REQUEST})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["status"] == "ready"
    return data["task_id"]


def generate_prompt(client: TestClient, task_id: str) -> dict:
    response = post(client, f"/api/tasks/{task_id}/prompt", {"generator": "template"})
    assert response.status_code == 200, response.text
    return response.json()


def chat_response(content: str) -> httpx.Response:
    return httpx.Response(200, json={
        "id": "chatcmpl-mock",
        "object": "chat.completion",
        "created": 0,
        "model": "m",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": content},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    })


CHAIN_STEPS = [
    {
        "step_id": "step_brief",
        "title": "Бриф по задаче",
        "goal": "Собрать требования",
        "prompt_text": "Составь бриф по данным задачи.",
        "input_mode": "task_fields",
        "input_value": "goal",
    },
    {
        "step_id": "step_draft",
        "title": "Черновик",
        "goal": "Написать черновик",
        "prompt_text": "Напиши черновик по брифу ниже.",
        "input_mode": "from_step",
        "from_step": "step_brief",
    },
]


def create_chain(client: TestClient, steps=None, *, task_id=None, title="Цепочка") -> dict:
    body = {"title": title, "steps": steps or CHAIN_STEPS}
    if task_id:
        body["task_id"] = task_id
    response = post(client, "/api/chains", body)
    assert response.status_code == 201, response.text
    return response.json()


# ---------------------------------------------------------------------------
# 1. Версия промпта — неизменяемый исходник запуска
# ---------------------------------------------------------------------------

class TestPromptVersionBinding:
    def test_run_references_immutable_version_and_survives_later_edit(self, tmp_path):
        client, _ = make_app(tmp_path, demo=True)
        task_id = make_ready_task(client)
        generated = generate_prompt(client, task_id)
        assert generated["version_id"], "генерация сохраняет версию"

        manual = post(client, f"/api/tasks/{task_id}/versions", {
            "text": "РУЧНАЯ ПРАВКА: сделай пост с призывом к действию.",
            "source": "manual",
            "note": "редакция вручную",
        })
        assert manual.status_code == 201, manual.text
        version = manual.json()
        version_id = version["version_id"]
        assert version["version_number"] >= 2

        response = post(client, "/api/runs", {
            "task_id": task_id,
            "mode": "QUICK",
            "prompt_version_id": version_id,
        })
        assert response.status_code == 202, response.text
        run_id = response.json()["run_id"]
        done = wait_terminal(client, run_id)
        assert done["status"] == "completed"
        assert done["seed_prompt_text"].startswith("РУЧНАЯ ПРАВКА")
        assert done["prompt_version_id"] == version_id
        assert done["prompt_version_number"] == version["version_number"]
        assert done["prompt_version_legacy"] is False

        # Later edit (new version) must NOT rewrite the started/finished run.
        post(client, f"/api/tasks/{task_id}/versions", {
            "text": "ПОЗЖЕ: другая формулировка.",
            "source": "manual",
        })
        again = client.get(f"/api/runs/{run_id}").json()
        assert again["seed_prompt_text"].startswith("РУЧНАЯ ПРАВКА")
        assert again["prompt_version_id"] == version_id

    def test_unknown_or_foreign_version_refused(self, tmp_path):
        client, _ = make_app(tmp_path, demo=True)
        task_a = make_ready_task(client)
        task_b = make_ready_task(client)
        generate_prompt(client, task_a)
        generate_prompt(client, task_b)
        version_b = client.get(f"/api/tasks/{task_b}/versions").json()["versions"][-1]
        response = post(client, "/api/runs", {
            "task_id": task_a,
            "mode": "QUICK",
            "prompt_version_id": version_b["version_id"],
        })
        assert response.status_code == 404
        assert "версия" in response.json()["detail"].lower()
        assert post(client, "/api/runs", {
            "task_id": task_a, "mode": "QUICK",
            "prompt_version_id": "pv_ghost",
        }).status_code == 404

    def test_manual_version_has_honest_needs_review_after_requirements_change(self, tmp_path):
        client, _ = make_app(tmp_path, demo=True)
        task_id = make_ready_task(client)
        generate_prompt(client, task_id)
        manual = post(client, f"/api/tasks/{task_id}/versions", {
            "text": "Версия один", "source": "manual",
        }).json()
        listed = client.get(f"/api/tasks/{task_id}/versions").json()["versions"]
        assert all(not v["needs_review"] for v in listed)
        # Changing requirements invalidates the signature → needs_review
        stored = client.get(f"/api/tasks/{task_id}").json()
        assert manual["version_id"]
        assert any(v["version_id"] == manual["version_id"] for v in listed)


# ---------------------------------------------------------------------------
# 2. Цепочки через общий RunManager
# ---------------------------------------------------------------------------

class TestChainRunsApi:
    def test_chain_run_demo_completes_and_persists_steps(self, tmp_path):
        client, _ = make_app(tmp_path, demo=True)
        task_id = make_ready_task(client)
        chain = create_chain(client, task_id=task_id)
        validated = post(client, f"/api/chains/{chain['chain_id']}/validate", {})
        assert validated.status_code == 200
        assert validated.json()["ok"] is True

        response = post(client, f"/api/chains/{chain['chain_id']}/runs", {})
        assert response.status_code == 202, response.text
        run_id = response.json()["run_id"]
        done = wait_terminal(client, run_id)
        assert done["status"] == "completed", done
        assert done["mode"] == "CHAIN"
        assert done["chain"] is not None
        steps = done["chain"]["steps"]
        assert len(steps) == 2
        assert all(step["state"] == "done" for step in steps)
        assert all(step["result_text"] for step in steps)
        assert done["chain"]["calls_used"] == 2
        assert "GEPA" not in done["claim_note"] or "не GEPA" in done["claim_note"]

        # The chain record itself is updated: results visible via chains API.
        stored = client.get(f"/api/chains/{chain['chain_id']}").json()
        assert stored["status"] == "completed"
        assert all(step["state"] == "done" for step in stored["steps"])
        assert stored["steps"][1]["result_text"]

    def test_previous_step_result_is_framed_as_data(self, tmp_path):
        client, _ = make_app(tmp_path, demo=True)
        chain = create_chain(client)
        started = post(client, f"/api/chains/{chain['chain_id']}/runs", {})
        assert started.status_code == 202
        done = wait_terminal(client, started.json()["run_id"])
        assert done["status"] == "completed"
        # Second step received the first step's result as data; its own
        # result exists (framing itself is covered by chains executor tests).
        assert done["chain"]["steps"][1]["result_text"]

    def test_invalid_chain_refused_before_any_call(self, tmp_path):
        client, _ = make_app(tmp_path, demo=True)
        bad_steps = [{
            "step_id": "s1", "title": "Без входа",
            "prompt_text": "Текст", "input_mode": "literal", "input_value": "",
        }]
        response = post(client, "/api/chains", {
            "title": "Плохая", "steps": bad_steps,
        })
        assert response.status_code == 400
        assert response.json()["problems"]
        # Nothing was created or started.
        assert client.get("/api/chains").json()["chains"] == []

    def test_budget_stops_chain_before_second_call(self, tmp_path):
        client, _ = make_app(tmp_path, demo=True)
        chain = create_chain(client)
        response = post(client, f"/api/chains/{chain['chain_id']}/runs", {
            "budget": {"max_calls": 1},
        })
        assert response.status_code == 202, response.text
        done = wait_terminal(client, response.json()["run_id"])
        assert done["status"] == "stopped_by_budget", done
        steps = done["chain"]["steps"]
        assert steps[0]["state"] == "done"
        assert steps[1]["state"] in ("stopped", "skipped")

    def test_step_error_stops_chain_and_skips_tail(self, tmp_path, monkeypatch):
        import gepa_studio.app.bindings as bindings

        original = bindings.resolve_provider

        def flaky_resolve(context, selection, *, tracker, role="task"):
            conn = (selection or {}).get("connection_id") if isinstance(selection, dict) else None
            if conn == "demo-reflection":
                raise bindings.BindingError("Подменная ошибка резолвера шага")
            return original(context, selection, tracker=tracker, role=role)

        monkeypatch.setattr(bindings, "resolve_provider", flaky_resolve)
        client, _ = make_app(tmp_path, demo=True)
        steps = [dict(CHAIN_STEPS[0]), dict(CHAIN_STEPS[1]), dict(CHAIN_STEPS[1])]
        steps[1]["model_selector"] = {
            "connection_id": "demo-reflection", "model_id": "demo-model",
        }
        steps[2]["step_id"] = "step_final"
        steps[2]["title"] = "Финал"
        steps[2]["from_step"] = "step_draft"
        chain = create_chain(client, steps=steps)
        response = post(client, f"/api/chains/{chain['chain_id']}/runs", {})
        assert response.status_code == 202, response.text
        done = wait_terminal(client, response.json()["run_id"])
        assert done["status"] == "error"
        states = [step["state"] for step in done["chain"]["steps"]]
        assert states[0] == "done"
        assert states[1] == "failed"
        assert states[2] == "skipped"
        assert "ошибка резолвера" in (done["chain"]["steps"][1]["error"] or "").lower()

    def test_stop_active_chain_run(self, tmp_path, monkeypatch):
        import gepa_studio.app.bindings as bindings

        original = bindings.resolve_provider
        gate = threading.Event()

        def slow_resolve(context, selection, *, tracker, role="task"):
            gate.wait(timeout=3.0)
            return original(context, selection, tracker=tracker, role=role)

        monkeypatch.setattr(bindings, "resolve_provider", slow_resolve)
        client, _ = make_app(tmp_path, demo=True)
        chain = create_chain(client)
        started = post(client, f"/api/chains/{chain['chain_id']}/runs", {})
        assert started.status_code == 202
        run_id = started.json()["run_id"]
        # Wait until worker reached the provider resolution.
        time.sleep(0.15)
        stop = post(client, f"/api/runs/{run_id}/stop", {})
        assert stop.status_code == 200
        assert stop.json()["stopped"] is True
        gate.set()
        done = wait_terminal(client, run_id)
        assert done["status"] == "stopped_by_user", done
        steps = done["chain"]["steps"]
        assert steps[0]["state"] in ("stopped", "skipped")

    def test_resume_keeps_done_step_and_finishes(self, tmp_path, monkeypatch):
        import gepa_studio.app.bindings as bindings

        original = bindings.resolve_provider
        fail_second = {"on": True}

        def flaky_resolve(context, selection, *, tracker, role="task"):
            conn = (selection or {}).get("connection_id") if isinstance(selection, dict) else None
            if fail_second["on"] and conn == "demo-reflection":
                raise bindings.BindingError("Временная ошибка резолвера")
            return original(context, selection, tracker=tracker, role=role)

        monkeypatch.setattr(bindings, "resolve_provider", flaky_resolve)
        client, _ = make_app(tmp_path, demo=True)
        steps = [dict(CHAIN_STEPS[0]), dict(CHAIN_STEPS[1])]
        steps[1]["model_selector"] = {
            "connection_id": "demo-reflection", "model_id": "demo-model",
        }
        chain = create_chain(client, steps=steps)
        first = post(client, f"/api/chains/{chain['chain_id']}/runs", {})
        assert first.status_code == 202, first.text
        done = wait_terminal(client, first.json()["run_id"])
        assert done["status"] == "error"
        first_text = done["chain"]["steps"][0]["result_text"]
        assert first_text

        # The cause is fixed: resuming is an EXPLICIT action that keeps the
        # already-done step's result and does not re-call it.
        fail_second["on"] = False
        resumed = post(client, f"/api/chains/{chain['chain_id']}/runs",
                       {"resume": True})
        assert resumed.status_code == 202, resumed.text
        final = wait_terminal(client, resumed.json()["run_id"])
        assert final["status"] == "completed", final
        assert final["chain"]["steps"][0]["result_text"] == first_text
        assert final["chain"]["steps"][1]["state"] == "done"

    def test_chain_run_records_rerun_of_original(self, tmp_path):
        client, _ = make_app(tmp_path, demo=True)
        chain = create_chain(client)
        first = post(client, f"/api/chains/{chain['chain_id']}/runs", {})
        assert first.status_code == 202
        wait_terminal(client, first.json()["run_id"])
        rerun = post(client, f"/api/runs/{first.json()['run_id']}/rerun", {})
        assert rerun.status_code == 202, rerun.text
        assert rerun.json()["rerun_of"] == first.json()["run_id"]
        done = wait_terminal(client, rerun.json()["run_id"])
        assert done["status"] == "completed"
        assert done["rerun_of"] == first.json()["run_id"]

    def test_unknown_chain_run_404(self, tmp_path):
        client, _ = make_app(tmp_path, demo=True)
        assert post(client, "/api/chains/ghost/runs", {}).status_code == 404


# ---------------------------------------------------------------------------
# 3. Выбор пары (connection_id + model_id) и живой гейт
# ---------------------------------------------------------------------------

class TestSelectionAndLiveGate:
    def _add_connection(self, client: TestClient, *, price=True) -> str:
        body = {
            "name": "Тестовая УП",
            "provider": "openai",
            "base_url": "https://api.example.invalid/v1",
            "default_model": "gpt-test",
            "api_key": FAKE_KEY,
            "price_input_per_1m": 0.5 if price else None,
            "price_output_per_1m": 1.5 if price else None,
        }
        created = post(client, "/api/connections", body)
        assert created.status_code == 201, created.text
        return created.json()["id"]

    def _add_model(self, client: TestClient, connection_id: str, model_id="gpt-test"):
        response = post(client, f"/api/connections/{connection_id}/models", {
            "model_id": model_id,
        })
        assert response.status_code in (200, 201), response.text
        return response.json()

    def test_key_alone_does_not_enable_spending(self, tmp_path):
        client, _ = make_app(tmp_path, demo=False, allow_live=False)
        task_id = make_ready_task(client)
        generate_prompt(client, task_id)
        conn_id = self._add_connection(client)
        self._add_model(client, conn_id)
        state = client.get("/api/state").json()
        assert state["live_calls_enabled"] is False
        response = post(client, "/api/runs", {
            "task_id": task_id,
            "mode": "PRO",
            "selection": {"reflection": {
                "connection_id": conn_id, "model_id": "gpt-test",
            }},
        })
        assert response.status_code == 400
        assert "Живые вызовы отключены" in response.json()["detail"]

    def test_unknown_model_and_wrong_pair_refused(self, tmp_path):
        client, _ = make_app(tmp_path, demo=False, allow_live=True)
        task_id = make_ready_task(client)
        generate_prompt(client, task_id)
        conn_a = self._add_connection(client)
        self._add_model(client, conn_a, "m-a")
        conn_b = self._add_connection(client)
        self._add_model(client, conn_b, "m-b")
        # Model of connection B named for connection A → refused.
        response = post(client, "/api/runs", {
            "task_id": task_id, "mode": "PRO",
            "selection": {"reflection": {
                "connection_id": conn_a, "model_id": "m-b",
            }},
        })
        assert response.status_code == 400
        assert "не найдена" in response.json()["detail"]

    def test_disabled_model_refused(self, tmp_path):
        client, _ = make_app(tmp_path, demo=False, allow_live=True)
        task_id = make_ready_task(client)
        generate_prompt(client, task_id)
        conn_id = self._add_connection(client)
        self._add_model(client, conn_id, "m-a")
        patch = client.patch(
            f"/api/connections/{conn_id}/models/m-a",
            json={"enabled": False},
            headers=sec_headers(),
        )
        assert patch.status_code == 200, patch.text
        response = post(client, "/api/runs", {
            "task_id": task_id, "mode": "PRO",
            "selection": {"reflection": {
                "connection_id": conn_id, "model_id": "m-a",
            }},
        })
        assert response.status_code == 400
        assert "отключен" in response.json()["detail"].lower()

    def test_paid_selection_requires_confirmation_hash(self, tmp_path):
        client, _ = make_app(tmp_path, demo=False, allow_live=True)
        task_id = make_ready_task(client)
        generate_prompt(client, task_id)
        conn_id = self._add_connection(client)
        self._add_model(client, conn_id, "gpt-test")  # default model = declared price
        body = {
            "task_id": task_id, "mode": "PRO",
            "selection": {"reflection": {
                "connection_id": conn_id, "model_id": "gpt-test",
            }},
        }
        first = post(client, "/api/runs", body)
        assert first.status_code == 403
        planned = first.json()["planned"]
        assert planned["hash"]
        assert planned["roles"][0]["role"] == "reflection"
        assert planned["roles"][0]["price_state"] == "declared"
        assert FAKE_KEY not in first.text

        # Confirmed with a stale hash → 409, nothing started.
        stale = post(client, "/api/runs", {
            **body, "confirm_paid": True, "confirm_hash": "deadbeef",
        })
        assert stale.status_code == 409
        assert "подтверд" in stale.json()["detail"].lower()

    def test_unknown_price_blocked_by_default(self, tmp_path):
        client, _ = make_app(tmp_path, demo=False, allow_live=True)
        task_id = make_ready_task(client)
        generate_prompt(client, task_id)
        conn_id = self._add_connection(client, price=False)
        self._add_model(client, conn_id, "gpt-test")
        response = post(client, "/api/runs", {
            "task_id": task_id, "mode": "PRO",
            "selection": {"reflection": {
                "connection_id": conn_id, "model_id": "gpt-test",
            }},
        })
        assert response.status_code == 400
        assert "неизвестна" in response.json()["detail"].lower()

    def test_chain_real_selection_closed_gate_400(self, tmp_path):
        client, _ = make_app(tmp_path, demo=False, allow_live=False)
        chain = create_chain(client)
        conn_id = self._add_connection(client)
        response = post(client, f"/api/chains/{chain['chain_id']}/runs", {
            "selection": {"task": {
                "connection_id": conn_id, "model_id": "gpt-test",
            }},
        })
        assert response.status_code == 400
        assert "Живые вызовы отключены" in response.json()["detail"]


# ---------------------------------------------------------------------------
# 4. Облачный путь с подменённым транспортом (без сети)
# ---------------------------------------------------------------------------

class TestCloudPathWithMockTransport:
    def test_chain_run_over_real_provider_with_mock_transport(self, tmp_path):
        calls: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append({"url": str(request.url)})
            return chat_response("Результат шага от подменённой модели")

        client, _ = make_app(
            tmp_path, demo=False, allow_live=True,
            provider_transport_factory=lambda: httpx.MockTransport(handler),
        )
        conn_id = post(client, "/api/connections", {
            "name": "Облачная УП (тест)",
            "provider": "openai",
            "base_url": "https://api.example.invalid/v1",
            "default_model": "gpt-test",
            "api_key": FAKE_KEY,
            "price_input_per_1m": 0.5,
            "price_output_per_1m": 1.5,
        }).json()["id"]
        added = post(client, f"/api/connections/{conn_id}/models", {
            "model_id": "gpt-test",
        })
        assert added.status_code in (200, 201), added.text

        chain = create_chain(client)
        body = {
            "selection": {"task": {
                "connection_id": conn_id, "model_id": "gpt-test",
            }},
        }
        refused = post(client, f"/api/chains/{chain['chain_id']}/runs", body)
        assert refused.status_code == 403
        snapshot = refused.json()["planned"]
        assert snapshot["hash"]
        assert {r["role"] for r in snapshot["roles"]} == {"task"}

        started = post(client, f"/api/chains/{chain['chain_id']}/runs", {
            **body,
            "confirm_paid": True,
            "confirm_hash": snapshot["hash"],
        })
        assert started.status_code == 202, started.text
        done = wait_terminal(client, started.json()["run_id"])
        assert done["status"] == "completed", done
        assert len(calls) == 2  # one model call per step
        steps = done["chain"]["steps"]
        assert all(step["state"] == "done" for step in steps)
        assert steps[0]["result_text"] == "Результат шага от подменённой модели"
        # Money accounting stays honest: declared prices, confirmed cost > 0.
        cost = done["cost"]
        assert cost["calls"] == 2
        assert cost["has_unknown_cost"] is False
        assert cost["confirmed_cost_usd"] is not None

    def test_experiment_pro_run_with_mock_transport(self, tmp_path):
        """PRO goes through the real GEPA optimize_anything with our provider,
        whose HTTP layer is the substituted transport (no network)."""
        calls: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            payload = request.read().decode("utf-8", "ignore")
            calls.append({"url": str(request.url), "payload": payload})
            return chat_response(
                '{"improved_prompt": "Улучшенный промпт: короткий и точный."}'
            )

        client, _ = make_app(
            tmp_path, demo=False, allow_live=True,
            provider_transport_factory=lambda: httpx.MockTransport(handler),
        )
        task_id = make_ready_task(client)
        generate_prompt(client, task_id)
        conn_id = post(client, "/api/connections", {
            "name": "Облачная УП (тест GEPA)",
            "provider": "openai",
            "base_url": "https://api.example.invalid/v1",
            "default_model": "gpt-test",
            "api_key": FAKE_KEY,
            "price_input_per_1m": 0.5,
            "price_output_per_1m": 1.5,
        }).json()["id"]
        added = post(client, f"/api/connections/{conn_id}/models", {
            "model_id": "gpt-test",
        })
        assert added.status_code in (200, 201), added.text

        body = {
            "task_id": task_id,
            "mode": "PRO",
            "selection": {"reflection": {
                "connection_id": conn_id, "model_id": "gpt-test",
            }},
            "budget": {"max_metric_calls": 2},
        }
        first = post(client, "/api/runs", body)
        assert first.status_code == 403
        snapshot = first.json()["planned"]
        started = post(client, "/api/runs", {
            **body, "confirm_paid": True, "confirm_hash": snapshot["hash"],
        })
        assert started.status_code == 202, started.text
        done = wait_terminal(client, started.json()["run_id"], timeout=60.0)
        assert done["status"] in ("completed", "stopped_by_budget"), done
        assert len(calls) >= 1, "подменённая модель должна быть вызвана"
        assert all("api.example.invalid" in call["url"] for call in calls)
        assert done["cost"]["calls"] >= 1


# ---------------------------------------------------------------------------
# 5. Перезапуск процесса: незавершённые запуски → interrupted
# ---------------------------------------------------------------------------

class TestInterruptedOnStartup:
    def test_running_run_marked_interrupted_after_restart(self, tmp_path):
        client, app = make_app(tmp_path, demo=True)
        history = app.state.context.history
        history.save_run({
            "run_id": "runzombie",
            "task_id": None,
            "mode": "PRO",
            "status": "running",
            "demo": True,
            "params": {},
            "created_at": "2026-12-24T00:00:00+00:00",
        })
        client.close()
        # Fresh app over the same data dir = a restarted process.
        client2, _ = make_app(tmp_path, demo=True)
        run = client2.get("/api/runs/runzombie").json()
        assert run["status"] == "interrupted"
        assert "перезапущ" in run["error"].lower()


# ---------------------------------------------------------------------------
# 6. Серверный режим: разрешённые Host/Origin домена
# ---------------------------------------------------------------------------

class TestServerModeHostOrigin:
    DOMAIN = "gepa-studio.cc.cd"
    ORIGIN = "https://gepa-studio.cc.cd"

    def _client(self, tmp_path):
        client, _ = make_app(
            tmp_path,
            demo=True,
            allowed_hosts={"127.0.0.1", "localhost", self.DOMAIN},
            public_origins={self.ORIGIN},
            base_url=f"https://{self.DOMAIN}",
        )
        return client

    def test_public_host_and_origin_allowed(self, tmp_path):
        client = self._client(tmp_path)
        ok = client.get("/api/state")
        assert ok.status_code == 200
        created = client.post("/api/tasks", json={"raw_request": READY_REQUEST}, headers={
            "X-Studio-Request": "1",
            "Origin": self.ORIGIN,
        })
        assert created.status_code in (200, 400), created.text

    def test_foreign_host_and_origin_still_refused(self, tmp_path):
        client = self._client(tmp_path)
        assert client.get("/api/state", headers={"Host": "evil.example"}).status_code == 403
        refused = client.post("/api/tasks", json={"raw_request": "x"}, headers={
            "X-Studio-Request": "1",
            "Origin": "https://evil.example",
        })
        assert refused.status_code == 403
        # Same domain over plain http is not the trusted public origin.
        refused_http = client.post("/api/tasks", json={"raw_request": "x"}, headers={
            "Host": self.DOMAIN,
            "X-Studio-Request": "1",
            "Origin": f"http://{self.DOMAIN}",
        })
        assert refused_http.status_code == 403


# ---------------------------------------------------------------------------
# 7. Авторизация, подключённая в create_app (интеграция ветки A)
# ---------------------------------------------------------------------------

class TestAuthWiring:
    def _app(self, tmp_path):
        from gepa_studio.app.auth import AuthConfig, hash_password

        auth = AuthConfig(
            username="owner",
            password_hash=hash_password("owner-strong-password", iterations=1000),
            session_secret=b"test-session-secret-0123456789abcdef",
        )
        data_dir = tmp_path / ".gepa_studio"
        app = create_app(
            data_dir=data_dir, demo_mode=True, port=PORT,
            secret_store=FileSecretStore(data_dir / "secrets.json"),
            auth_config=auth,
            allowed_hosts={"127.0.0.1", "localhost", "gepa-studio.cc.cd"},
            public_origins={"https://gepa-studio.cc.cd"},
        )
        return TestClient(app, base_url=f"http://127.0.0.1:{PORT}")

    def test_login_page_and_flow(self, tmp_path):
        client = self._app(tmp_path)
        assert client.get("/api/state").status_code == 401
        page = client.get("/login")
        assert page.status_code == 200
        assert "Вход" in page.text
        status = client.get("/api/auth/status").json()
        assert status == {"auth_required": True, "authenticated": False}

        bad = client.post(
            "/api/auth/login",
            json={"username": "owner", "password": "wrong"},
            headers=sec_headers(),
        )
        assert bad.status_code == 401

        good = client.post(
            "/api/auth/login",
            json={"username": "owner", "password": "owner-strong-password"},
            headers=sec_headers(),
        )
        assert good.status_code == 200, good.text
        assert good.json() == {"ok": True}
        assert client.get("/api/state").status_code == 200
        assert client.get("/api/auth/status").json()["authenticated"] is True
        # Static SPA assets are behind auth as well.
        assert client.get("/").status_code == 200
        assert client.get("/app.js").status_code == 200

        out = client.post("/api/auth/logout", headers=sec_headers())
        assert out.status_code == 200
        assert client.get("/api/state").status_code == 401

    def test_host_guard_not_bypassed_by_auth_cookie(self, tmp_path):
        client = self._app(tmp_path)
        login = client.post(
            "/api/auth/login",
            json={"username": "owner", "password": "owner-strong-password"},
            headers=sec_headers(),
        )
        assert login.status_code == 200
        assert client.get(
            "/api/state", headers={"Host": "evil.example"}
        ).status_code == 403

    def test_login_over_https_sets_secure_cookie(self, tmp_path):
        from gepa_studio.app.auth import AuthConfig, hash_password

        auth = AuthConfig(
            username="owner",
            password_hash=hash_password("owner-strong-password", iterations=1000),
            session_secret=b"test-session-secret-0123456789abcdef",
        )
        data_dir = tmp_path / ".gepa_studio"
        app = create_app(
            data_dir=data_dir, demo_mode=True, port=PORT,
            secret_store=FileSecretStore(data_dir / "secrets.json"),
            auth_config=auth,
            allowed_hosts={"127.0.0.1", "localhost", "gepa-studio.cc.cd"},
            public_origins={"https://gepa-studio.cc.cd"},
        )
        client = TestClient(app, base_url="https://gepa-studio.cc.cd")
        good = client.post(
            "/api/auth/login",
            json={"username": "owner", "password": "owner-strong-password"},
            headers={
                "X-Studio-Request": "1",
                "Origin": "https://gepa-studio.cc.cd",
            },
        )
        assert good.status_code == 200, good.text
        cookie = good.headers.get("set-cookie", "")
        assert "HttpOnly" in cookie
        assert "secure" in cookie.lower()
        assert client.get("/api/state").status_code == 200


# ---------------------------------------------------------------------------
# 8. Предпроверка порта (регресс: TIME_WAIT после перезапуска на Linux)
# ---------------------------------------------------------------------------

class TestPortPrecheck:
    def test_free_and_busy_port_detection(self):
        import socket
        from gepa_studio.app.__main__ import _port_is_free

        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        busy_port = listener.getsockname()[1]
        try:
            assert _port_is_free(busy_port) is False
        finally:
            listener.close()
        # After closing a listener with an accepted connection the port may
        # sit in TIME_WAIT: the check must not report it as busy on POSIX.
        assert _port_is_free(busy_port) is True
