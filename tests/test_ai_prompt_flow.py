"""Модельный поток «сырьё → готовый промпт» (F1: backend без анкеты).

Все проверки идут через HTTP API с подменённым сетевым транспортом
(httpx.MockTransport внутри существующего адаптера) — без реальной сети и
без платных вызовов:

- генерация промпта по умолчанию идёт через модель (generator="provider"):
  200, source="model", version_source="model", model_id/connection_id;
- гейт готовности задачи (state.ready) применяется ТОЛЬКО к офлайн-шаблону:
  provider работает и по неполному сырью, а template с allow_not_ready=False
  по-прежнему требует готовность;
- пустой selection автоподбирает роль prompt_generator_model → primary
  первого доступного подключения с ключом; без моделей — 400
  code="NO_MODEL_SELECTED";
- неизвестная цена → 400 + code="UNKNOWN_MODEL_PRICE" + model_id/
  connection_id (совместимый detail), политика block и confirm_hash не
  ослаблены; после per-model PATCH цены и подтверждения генерация проходит;
- «Улучшить» с provider создаёт НОВУЮ версию source="model" (старая остаётся);
- мета-промпт модели: полный готовый промпт без вопросов пользователю,
  допущения — в поле assumptions; парсер и старые ключи совместимы.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import httpx
import pytest
from fastapi.testclient import TestClient

from gepa_studio.app import create_app
from gepa_studio.prompt_gen import PromptGenerator
from gepa_studio.providers.mock import MockProvider
from gepa_studio.secrets import FileSecretStore
from gepa_studio.task.classify import TaskClassification
from gepa_studio.task.spec import TaskSpec

PORT = 8765
FAKE_KEY = "FAKE_SECRET_AI_FLOW_123456"

READY_REQUEST = (
    "Напиши продающий пост для Telegram-канала о новых курсах. "
    "Цель: записать людей на вебинар. Аудитория: владельцы малого бизнеса. "
    "Формат: пост до 800 символов. Язык: русский. "
    "Критерии: есть призыв к действию, простые предложения. "
    "Ограничения: без обещаний дохода."
)
VAGUE_REQUEST = "Сделай красиво"

PROMPT_ANSWER_V1 = json.dumps({
    "prompt_text": "Промпт v1: напиши продающий пост о курсах.",
    "parts": [{
        "artifact_kind": "text_prompt",
        "title": "Промпт",
        "text": "Промпт v1: напиши продающий пост о курсах.",
    }],
    "warnings": [],
    "assumptions": ["Аудитория — владельцы малого бизнеса"],
}, ensure_ascii=False)

PROMPT_ANSWER_V2 = json.dumps({
    "prompt_text": "Промпт v2: улучшенный, конкретный, структурный пост о курсах.",
    "parts": [{
        "artifact_kind": "text_prompt",
        "title": "Промпт",
        "text": "Промпт v2: улучшенный, конкретный, структурный пост о курсах.",
    }],
    "warnings": [],
    "assumptions": [],
}, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Mock transport
# ---------------------------------------------------------------------------

def chat_completion(content: str) -> httpx.Response:
    return httpx.Response(200, json={
        "id": "chatcmpl-mock",
        "object": "chat.completion",
        "created": 0,
        "model": "gpt-4o-mini",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": content},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    })


def make_handler(*, chat_answers: Optional[list[str]] = None, calls=None):
    """Mock transport: /chat/completions answers in order (v1, then v2...)."""
    answers = list(chat_answers or [PROMPT_ANSWER_V1])
    state = {"chat_calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        is_chat = request.url.path.endswith("/chat/completions")
        if calls is not None:
            calls.append({
                "method": request.method,
                "path": request.url.path,
                "body": request.read().decode("utf-8", "ignore"),
            })
        if is_chat:
            index = min(state["chat_calls"], len(answers) - 1)
            state["chat_calls"] += 1
            return chat_completion(answers[index])
        return httpx.Response(404, json={"error": {"message": "not found"}})
    return handler


def sec():
    return {
        "X-Studio-Request": "1",
        "Origin": f"http://127.0.0.1:{PORT}",
        "Content-Type": "application/json",
    }


def post(client, url, body=None):
    return client.post(url, json=body, headers=sec())


def patch(client, url, body=None):
    return client.patch(url, json=body, headers=sec())


def make_app(tmp_path: Path, *, allow_live: bool = True, handler=None):
    data_dir = tmp_path / ".gepa_studio"
    transport_handler = handler or make_handler()
    app = create_app(
        data_dir=data_dir,
        demo_mode=False,
        port=PORT,
        secret_store=FileSecretStore(data_dir / "secrets.json"),
        allow_live=allow_live,
        provider_transport_factory=lambda: httpx.MockTransport(transport_handler),
    )
    return TestClient(app, base_url=f"http://127.0.0.1:{PORT}")


def make_ready_task(client) -> str:
    response = post(client, "/api/tasks", {"raw_request": READY_REQUEST})
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "ready"
    return response.json()["task_id"]


def make_vague_task(client) -> str:
    response = post(client, "/api/tasks", {"raw_request": VAGUE_REQUEST})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["status"] != "ready"
    return data["task_id"]


def create_connection(client, *, api_key=FAKE_KEY) -> str:
    body = {
        "name": "Тестовое подключение",
        "provider": "openai",
        "base_url": "https://api.example.invalid/v1",
        "default_model": "gpt-4o-mini",
        "api_key": api_key,
    }
    response = post(client, "/api/connections", body)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def add_model(client, connection_id: str, model_id: str = "gpt-4o-mini", *,
              price_in=None, price_out=None):
    response = post(client, f"/api/connections/{connection_id}/models",
                    {"model_id": model_id})
    assert response.status_code == 201, response.text
    if price_in is not None or price_out is not None:
        body = {}
        if price_in is not None:
            body["price_input_per_1m"] = price_in
        if price_out is not None:
            body["price_output_per_1m"] = price_out
        patched = patch(
            client, f"/api/connections/{connection_id}/models/{model_id}", body
        )
        assert patched.status_code == 200, patched.text
    return response.json()


def assign_role(client, connection_id: str, model_id: str, role: str):
    response = post(
        client,
        f"/api/connections/{connection_id}/models/{model_id}/roles",
        {"role": role, "assigned": True},
    )
    assert response.status_code == 200, response.text


def confirm_and_generate(client, task_id: str, body: dict):
    """First call → 403 planned; confirm with the fresh hash → 200."""
    first = post(client, f"/api/tasks/{task_id}/prompt", body)
    assert first.status_code == 403, first.text
    planned = first.json()["planned"]
    assert planned["hash"]
    done = post(client, f"/api/tasks/{task_id}/prompt", {
        **body, "confirm_paid": True, "confirm_hash": planned["hash"],
    })
    assert done.status_code == 200, done.text
    return done.json()


# ---------------------------------------------------------------------------
# 1. Модельный поток по умолчанию + автовыбор модели
# ---------------------------------------------------------------------------

class TestModelFirstFlow:
    def test_default_generator_is_provider(self, tmp_path):
        calls: list = []
        client = make_app(tmp_path, handler=make_handler(calls=calls))
        conn_id = create_connection(client)
        add_model(client, conn_id, price_in=0.15, price_out=0.60)
        task_id = make_ready_task(client)

        # Тело без generator: молчаливого отката в шаблон быть не должно.
        prompt = confirm_and_generate(client, task_id, {})
        assert prompt["prompt_text"] == "Промпт v1: напиши продающий пост о курсах."
        assert prompt["source"] == "model"
        assert prompt["version_source"] == "model"
        assert prompt["model_id"] == "gpt-4o-mini"
        assert prompt["connection_id"] == conn_id
        assert prompt["version_id"]
        assert prompt["version_number"] >= 1
        assert str(prompt["generation_method"]).startswith("provider:")
        chat_calls = [c for c in calls if c["path"].endswith("/chat/completions")]
        # Новый дефолт quality="pro" — честные 2 прохода (черновик + самокритика).
        assert len(chat_calls) == 2
        assert prompt["quality"] == "pro"
        assert prompt["passes_executed"] == 2
        assert FAKE_KEY not in json.dumps(prompt)

        versions = client.get(f"/api/tasks/{task_id}/versions").json()["versions"]
        assert any(
            v["version_id"] == prompt["version_id"] and v["source"] == "model"
            for v in versions
        )

    def test_auto_selects_role_prompt_generator_model(self, tmp_path):
        client = make_app(tmp_path)
        conn_id = create_connection(client)
        add_model(client, conn_id, "first-model", price_in=0.1, price_out=0.2)
        add_model(client, conn_id, "role-model", price_in=0.1, price_out=0.2)
        patch(client, f"/api/connections/{conn_id}/models/first-model",
              {"is_primary": True})
        assign_role(client, conn_id, "role-model", "prompt_generator_model")
        task_id = make_ready_task(client)

        prompt = confirm_and_generate(client, task_id, {"generator": "provider"})
        assert prompt["model_id"] == "role-model"
        assert prompt["connection_id"] == conn_id
        assert prompt["source"] == "model"

    def test_auto_selects_primary_of_first_connection(self, tmp_path):
        client = make_app(tmp_path)
        conn_id = create_connection(client)
        add_model(client, conn_id, "first-model", price_in=0.1, price_out=0.2)
        add_model(client, conn_id, "primary-model", price_in=0.1, price_out=0.2)
        patch(client, f"/api/connections/{conn_id}/models/primary-model",
              {"is_primary": True})
        task_id = make_ready_task(client)

        prompt = confirm_and_generate(client, task_id, {"generator": "provider"})
        assert prompt["model_id"] == "primary-model"
        assert prompt["connection_id"] == conn_id

    def test_no_model_selected_code_when_nothing_configured(self, tmp_path):
        client = make_app(tmp_path)
        task_id = make_ready_task(client)
        response = post(client, f"/api/tasks/{task_id}/prompt",
                        {"generator": "provider"})
        assert response.status_code == 400, response.text
        data = response.json()
        assert data["code"] == "NO_MODEL_SELECTED"
        assert "модель" in data["detail"].lower()

    def test_explicit_selection_is_respected(self, tmp_path):
        client = make_app(tmp_path)
        conn_id = create_connection(client)
        add_model(client, conn_id, "explicit-model", price_in=0.1, price_out=0.2)
        task_id = make_ready_task(client)
        body = {
            "generator": "provider",
            "selection": {"connection_id": conn_id, "model_id": "explicit-model"},
        }
        prompt = confirm_and_generate(client, task_id, body)
        assert prompt["model_id"] == "explicit-model"


# ---------------------------------------------------------------------------
# 2. Гейт готовности — только для офлайн-шаблона
# ---------------------------------------------------------------------------

class TestReadinessGate:
    def test_not_ready_does_not_block_provider(self, tmp_path):
        calls: list = []
        client = make_app(tmp_path, handler=make_handler(calls=calls))
        conn_id = create_connection(client)
        add_model(client, conn_id, price_in=0.15, price_out=0.60)
        task_id = make_vague_task(client)

        # allow_not_ready не передан — модель всё равно справляется с сырьём.
        # quality="fast" — тест про гейт готовности, а не про 2-проходный режим.
        prompt = confirm_and_generate(client, task_id, {"generator": "provider", "quality": "fast"})
        assert prompt["source"] == "model"
        assert prompt["version_source"] == "model"
        assert prompt["prompt_text"].strip()
        assert len([c for c in calls if c["path"].endswith("/chat/completions")]) == 1

    def test_template_still_requires_readiness(self, tmp_path):
        client = make_app(tmp_path)
        task_id = make_vague_task(client)
        blocked = post(client, f"/api/tasks/{task_id}/prompt",
                       {"generator": "template", "allow_not_ready": False})
        assert blocked.status_code == 400
        assert blocked.json()["detail"]

        allowed = post(client, f"/api/tasks/{task_id}/prompt",
                       {"generator": "template", "allow_not_ready": True})
        assert allowed.status_code == 200, allowed.text
        assert allowed.json()["generation_method"] == "template"
        assert allowed.json()["source"] == "template"


# ---------------------------------------------------------------------------
# 3. Неизвестная цена: код, model_id/connection_id, подтверждение, PATCH цены
# ---------------------------------------------------------------------------

class TestUnknownPriceAndConfirmation:
    def test_unknown_price_returns_code_without_weakening_policy(self, tmp_path):
        calls: list = []
        client = make_app(tmp_path, handler=make_handler(calls=calls))
        conn_id = create_connection(client)
        add_model(client, conn_id)  # цена не задана
        task_id = make_ready_task(client)
        body = {
            "generator": "provider",
            "selection": {"connection_id": conn_id, "model_id": "gpt-4o-mini"},
        }
        response = post(client, f"/api/tasks/{task_id}/prompt", body)
        assert response.status_code == 400, response.text
        data = response.json()
        assert data["code"] == "UNKNOWN_MODEL_PRICE"
        assert data["model_id"] == "gpt-4o-mini"
        assert data["connection_id"] == conn_id
        assert "цена модели неизвестна" in data["detail"]
        assert calls == []  # ничего не отправлено

        # Даже с confirm_paid без цены вызов по-прежнему заблокирован.
        forced = post(client, f"/api/tasks/{task_id}/prompt", {
            **body, "confirm_paid": True, "confirm_hash": "x",
        })
        assert forced.status_code == 400
        assert forced.json()["code"] == "UNKNOWN_MODEL_PRICE"
        assert calls == []

    def test_price_patch_then_confirmation_works(self, tmp_path):
        calls: list = []
        client = make_app(tmp_path, handler=make_handler(calls=calls))
        conn_id = create_connection(client)
        add_model(client, conn_id)
        task_id = make_ready_task(client)
        body = {
            "generator": "provider",
            "quality": "fast",  # тест про цену/подтверждение, не про 2 прохода
            "selection": {"connection_id": conn_id, "model_id": "gpt-4o-mini"},
        }
        blocked = post(client, f"/api/tasks/{task_id}/prompt", body)
        assert blocked.status_code == 400
        assert blocked.json()["code"] == "UNKNOWN_MODEL_PRICE"

        patched = patch(
            client, f"/api/connections/{conn_id}/models/gpt-4o-mini",
            {"price_input_per_1m": 0.15, "price_output_per_1m": 0.60},
        )
        assert patched.status_code == 200, patched.text

        # Платная цена выше нуля → сначала 403 с планом, ничего не отправлено.
        first = post(client, f"/api/tasks/{task_id}/prompt", body)
        assert first.status_code == 403, first.text
        planned = first.json()["planned"]
        assert planned["hash"]
        assert planned["roles"][0]["price_state"] == "declared"
        assert calls == []

        stale = post(client, f"/api/tasks/{task_id}/prompt", {
            **body, "confirm_paid": True, "confirm_hash": "deadbeef",
        })
        assert stale.status_code == 409
        assert calls == []

        done = post(client, f"/api/tasks/{task_id}/prompt", {
            **body, "confirm_paid": True, "confirm_hash": planned["hash"],
        })
        assert done.status_code == 200, done.text
        assert done.json()["source"] == "model"
        assert done.json()["model_id"] == "gpt-4o-mini"
        assert len([c for c in calls if c["path"].endswith("/chat/completions")]) == 1


# ---------------------------------------------------------------------------
# 4. «Улучшить»: новая модельная версия, предыдущая не затирается
# ---------------------------------------------------------------------------

class TestImproveFlow:
    def test_improve_creates_new_model_version_and_keeps_old(self, tmp_path):
        calls: list = []
        client = make_app(
            tmp_path,
            handler=make_handler(
                chat_answers=[PROMPT_ANSWER_V1, PROMPT_ANSWER_V2], calls=calls,
            ),
        )
        conn_id = create_connection(client)
        add_model(client, conn_id, price_in=0.15, price_out=0.60)
        task_id = make_ready_task(client)
        selection = {"connection_id": conn_id, "model_id": "gpt-4o-mini"}

        first = confirm_and_generate(
            client, task_id, {"generator": "provider", "quality": "fast", "selection": selection},
        )
        assert first["prompt_text"].startswith("Промпт v1")
        v1_id = first["version_id"]

        improve_body = {
            "generator": "provider",
            "selection": selection,
            "improve": True,
            "base_prompt_text": first["prompt_text"],
            "improve_note": "сделай конкретнее и добавь структуру",
        }
        second = confirm_and_generate(client, task_id, improve_body)
        assert second["prompt_text"].startswith("Промпт v2")
        assert second["source"] == "model"
        assert second["version_source"] == "model"
        assert second["model_id"] == "gpt-4o-mini"
        assert second["version_id"] != v1_id
        assert second["version_number"] > first["version_number"]

        versions = client.get(f"/api/tasks/{task_id}/versions").json()["versions"]
        by_id = {v["version_id"]: v for v in versions}
        assert v1_id in by_id
        assert by_id[v1_id]["source"] == "model"
        assert by_id[second["version_id"]]["source"] == "model"

        v1_full = client.get(f"/api/versions/{v1_id}").json()
        assert v1_full["text"] == first["prompt_text"]
        v2_full = client.get(f"/api/versions/{second['version_id']}").json()
        assert v2_full["text"] == second["prompt_text"]
        assert by_id[second["version_id"]]["parent_version_id"] == v1_id

        # Второй запрос к модели нёс основу и пожелание.
        chat_calls = [c for c in calls if c["path"].endswith("/chat/completions")]
        assert len(chat_calls) == 2
        second_request = chat_calls[1]["body"]
        assert "Промпт v1" in second_request
        assert "сделай конкретнее и добавь структуру" in second_request

    def test_improve_uses_last_seed_when_base_not_passed(self, tmp_path):
        calls: list = []
        client = make_app(
            tmp_path,
            handler=make_handler(
                chat_answers=[PROMPT_ANSWER_V1, PROMPT_ANSWER_V2], calls=calls,
            ),
        )
        conn_id = create_connection(client)
        add_model(client, conn_id, price_in=0.15, price_out=0.60)
        task_id = make_ready_task(client)
        selection = {"connection_id": conn_id, "model_id": "gpt-4o-mini"}

        first = confirm_and_generate(
            client, task_id, {"generator": "provider", "selection": selection},
        )
        second = confirm_and_generate(
            client, task_id,
            {"generator": "provider", "selection": selection, "improve": True},
        )
        assert second["version_id"] != first["version_id"]
        chat_calls = [c for c in calls if c["path"].endswith("/chat/completions")]
        assert "Промпт v1" in chat_calls[1]["body"]

        versions = client.get(f"/api/tasks/{task_id}/versions").json()["versions"]
        assert len(versions) == 2
        v1_full = client.get(f"/api/versions/{versions[0]['version_id']}").json()
        assert v1_full["text"] == first["prompt_text"]


# ---------------------------------------------------------------------------
# 5. Мета-промпт модели и парсер (prompt_gen)
# ---------------------------------------------------------------------------

class TestModelMetaPrompt:
    def _classification(self):
        return TaskClassification(
            primary="marketing",
            scores=(),
            selected=("marketing",),
            artifacts=("text_prompt",),
            is_ambiguous=False,
            ambiguity_between=(),
            confidence="high",
            analyzer_kind="rule",
        )

    def test_meta_prompt_asks_for_complete_prompt_without_questions(self):
        provider = MockProvider(response_text=PROMPT_ANSWER_V1)
        spec = TaskSpec(raw_request="пост про курс")
        prompt = PromptGenerator(provider=provider, method="provider").generate(
            spec, self._classification(),
        )
        request_text = provider.calls[0][0]["content"]
        assert "Не задавай пользователю вопросов" in request_text
        assert "assumptions" in request_text
        assert "СТРОГО JSON" in request_text
        assert "пост про курс" in request_text
        # Не готовая задача не мешает модельной генерации.
        assert prompt.ready is False
        assert prompt.generation_method == "provider:mock"
        assert prompt.prompt_text.strip()

    def test_model_assumptions_are_parsed_into_warnings(self):
        provider = MockProvider(response_text=PROMPT_ANSWER_V1)
        spec = TaskSpec(raw_request="пост про курс")
        prompt = PromptGenerator(provider=provider, method="provider").generate(
            spec, self._classification(), allow_not_ready=True,
        )
        assert any(
            w == "Допущение модели: Аудитория — владельцы малого бизнеса"
            for w in prompt.warnings
        )

    def test_improve_context_is_in_meta_prompt(self):
        provider = MockProvider(response_text=PROMPT_ANSWER_V2)
        spec = TaskSpec(raw_request="пост про курс")
        prompt = PromptGenerator(provider=provider, method="provider").generate(
            spec, self._classification(),
            base_prompt_text="СТАРЫЙ ПРОМПТ-ОСНОВА",
            improve=True,
            improve_note="добавь структуру",
        )
        request_text = provider.calls[0][0]["content"]
        assert "СТАРЫЙ ПРОМПТ-ОСНОВА" in request_text
        assert "добавь структуру" in request_text
        assert prompt.prompt_text.startswith("Промпт v2")
