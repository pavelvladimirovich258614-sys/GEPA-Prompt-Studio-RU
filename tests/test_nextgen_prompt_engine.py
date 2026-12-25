"""Движок сильного промпта (N1): quality=pro (2 прохода), fast (1 проход),
самокритика, бюджет/confirm_hash, отказ второго прохода, ACE-улучшение,
chunked-ответы адаптера.

Только локальные тесты: подставной провайдер/транспорт, без сети.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

import httpx
import pytest
from fastapi.testclient import TestClient

from gepa_studio.app import create_app
from gepa_studio.pricing import CostTracker
from gepa_studio.prompt_gen import (
    SECOND_PASS_FAILED_WARNING,
    PromptGenerator,
)
from gepa_studio.providers.mock import MockProvider
from gepa_studio.secrets import FileSecretStore
from gepa_studio.task.classify import TaskClassification
from gepa_studio.task.spec import TaskSpec
from gepa_studio.types import BudgetConfig, BudgetExceededError

PORT = 8765
FAKE_KEY = "FAKE_SECRET_NEXTGEN_KEY_123456"
THINKING_SECRET = "СЕКРЕТНЫЕ_МЫСЛИ_NEXTGEN"

RAW_REQUEST = (
    "Напиши промпт для инвентаризации папок Telegram через MCP: "
    "не дублировать чаты по chat_id, вывести таблицу."
)

PASS1_TEXT = "ЧЕРНОВИК-ПЕРВЫЙ: роль ассистента, шаги 1-2, критерии проверки."
PASS2_TEXT = (
    "ФИНАЛ-ВТОРОЙ: роль, шаги 1-5, пагинация, дедупликация по chat_id, "
    "формат таблицы, критерии самопроверки."
)
CRITIQUE_SUMMARY = "Убрана вода, добавлены краевые случаи."

PASS1_ANSWER = json.dumps({
    "prompt_text": PASS1_TEXT,
    "warnings": [],
    "assumptions": ["Аудитория — владелец аккаунта"],
}, ensure_ascii=False)

PASS2_ANSWER = json.dumps({
    "prompt_text": PASS2_TEXT,
    "warnings": [],
    "assumptions": [],
    "critique_summary": CRITIQUE_SUMMARY,
}, ensure_ascii=False)

IMPROVED_TEXT = (
    "УЛУЧШЕНО-ACE: сохранить chat_id и пагинацию, добавить сортировку по "
    "активности и лимит 500 строк."
)
IMPROVED_ANSWER = json.dumps({
    "prompt_text": IMPROVED_TEXT,
    "warnings": [],
    "assumptions": [],
}, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Подставной транспорт (httpx.MockTransport) — без сети
# ---------------------------------------------------------------------------

def chat_response(content: Any, *, model: str = "gpt-4o-mini") -> httpx.Response:
    return httpx.Response(200, json={
        "id": "chatcmpl-mock",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": content},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    })


def chunked_response(text: str) -> httpx.Response:
    """GLM через Mistral: content = [thinking, text] (список чанков)."""
    content = [
        {"type": "thinking", "thinking": [{"type": "text", "text": THINKING_SECRET}]},
        {"type": "text", "text": text},
    ]
    return chat_response(content, model="zai-glm-5-3-flash")


def make_handler(answers: list, calls: list, *, chunked: bool = False):
    """answers: список строк JSON / "" (пустой ответ) / dict-ошибки."""
    state = {"index": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        is_chat = request.url.path.endswith("/chat/completions")
        calls.append({
            "path": request.url.path,
            "body": request.read().decode("utf-8", "ignore"),
        })
        if not is_chat:
            return httpx.Response(404, json={"error": {"message": "not found"}})
        index = min(state["index"], len(answers) - 1)
        state["index"] += 1
        spec = answers[index]
        if isinstance(spec, dict):
            return httpx.Response(
                int(spec.get("status", 500)),
                json=spec.get("json", {"error": {"message": "provider failure"}}),
            )
        if not spec:
            return chat_response("")
        if chunked:
            return chunked_response(spec)
        return chat_response(spec)

    return handler


def chat_calls(calls: list) -> list[dict]:
    return [c for c in calls if c["path"].endswith("/chat/completions")]


def sec() -> dict:
    return {
        "X-Studio-Request": "1",
        "Origin": f"http://127.0.0.1:{PORT}",
        "Content-Type": "application/json",
    }


def post(client, url: str, body: Optional[dict] = None):
    return client.post(url, json=body or {}, headers=sec())


def patch(client, url: str, body: Optional[dict] = None):
    return client.patch(url, json=body or {}, headers=sec())


def make_app(tmp_path: Path, handler):
    data_dir = tmp_path / ".gepa_studio"
    app = create_app(
        data_dir=data_dir,
        demo_mode=False,
        port=PORT,
        secret_store=FileSecretStore(data_dir / "secrets.json"),
        allow_live=True,
        provider_transport_factory=lambda: httpx.MockTransport(handler),
    )
    return TestClient(app, base_url=f"http://127.0.0.1:{PORT}")


def create_connection(client, *, max_retries: int = 3, max_calls=None) -> str:
    body = {
        "name": "Тестовое подключение N1",
        "provider": "openai",
        "base_url": "https://api.example.invalid/v1",
        "default_model": "gpt-4o-mini",
        "api_key": FAKE_KEY,
        "max_retries": max_retries,
    }
    if max_calls is not None:
        body["max_calls"] = max_calls
    response = post(client, "/api/connections", body)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def add_priced_model(client, conn_id: str, model_id: str = "gpt-4o-mini",
                     *, price_in=0.15, price_out=0.60):
    response = post(client, f"/api/connections/{conn_id}/models",
                    {"model_id": model_id})
    assert response.status_code == 201, response.text
    patched = patch(
        client, f"/api/connections/{conn_id}/models/{model_id}",
        {"price_input_per_1m": price_in, "price_output_per_1m": price_out},
    )
    assert patched.status_code == 200, patched.text


def make_task(client) -> str:
    response = post(client, "/api/tasks", {"raw_request": RAW_REQUEST})
    assert response.status_code == 200, response.text
    return response.json()["task_id"]


def plan_only(client, task_id: str, body: dict) -> dict:
    first = post(client, f"/api/tasks/{task_id}/prompt", body)
    assert first.status_code == 403, first.text
    planned = first.json()["planned"]
    assert planned["hash"]
    return planned


def confirm_and_generate(client, task_id: str, body: dict, planned: dict):
    return post(client, f"/api/tasks/{task_id}/prompt", {
        **body, "confirm_paid": True, "confirm_hash": planned["hash"],
    })


# ---------------------------------------------------------------------------
# 1. quality="pro" (по умолчанию): ровно 2 вызова, итог из 2-го прохода
# ---------------------------------------------------------------------------

class TestProTwoPasses:
    def test_default_pro_two_calls_second_message_has_draft_and_single_version(
        self, tmp_path,
    ):
        calls: list = []
        client = make_app(
            tmp_path, make_handler([PASS1_ANSWER, PASS2_ANSWER], calls),
        )
        conn_id = create_connection(client)
        add_priced_model(client, conn_id)
        task_id = make_task(client)

        body = {
            "generator": "provider",
            "selection": {"connection_id": conn_id, "model_id": "gpt-4o-mini"},
        }
        planned = plan_only(client, task_id, body)
        # План честно показывает 2 запланированных вызова.
        assert planned["budget"]["max_calls"] == 2
        assert calls == []  # до подтверждения ничего не отправлено

        done = confirm_and_generate(client, task_id, body, planned)
        assert done.status_code == 200, done.text
        data = done.json()

        calls_chat = chat_calls(calls)
        assert len(calls_chat) == 2
        # Второе сообщение содержит полный черновик первого прохода и сырьё.
        second_body = calls_chat[1]["body"]
        assert PASS1_TEXT in second_body
        assert RAW_REQUEST in second_body
        # Первое сообщение — PICCO + Self-Discover, без черновика.
        first_body = calls_chat[0]["body"]
        assert "PICCO" in first_body
        assert "Self-Discover" in first_body
        assert PASS1_TEXT not in first_body

        assert data["prompt_text"] == PASS2_TEXT
        assert data["quality"] == "pro"
        assert data["passes_executed"] == 2
        assert data["source"] == "model"
        assert data["version_source"] == "model"
        assert "черновик + самокритика" in data["version_note"]
        assert "gpt-4o-mini" in data["version_note"]
        assert data.get("critique_summary") == CRITIQUE_SUMMARY
        assert FAKE_KEY not in json.dumps(data, ensure_ascii=False)

        versions = client.get(f"/api/tasks/{task_id}/versions").json()["versions"]
        assert len(versions) == 1
        assert versions[0]["source"] == "model"
        assert versions[0]["version_id"] == data["version_id"]
        full = client.get(f"/api/versions/{data['version_id']}").json()
        assert full["text"] == PASS2_TEXT

    def test_unit_generator_pro_two_calls_vs_fast_one_call(self):
        calls: list = []

        class FakeProvider:
            def __init__(self, answers):
                self.answers = list(answers)

            def chat(self, messages):
                calls.append(messages[0]["content"])
                return self.answers[min(len(calls) - 1, len(self.answers) - 1)]

        classification = TaskClassification(
            primary="text_prompt",
            scores=(),
            selected=("text_prompt",),
            artifacts=("text_prompt",),
            is_ambiguous=False,
            ambiguity_between=(),
            confidence="high",
            analyzer_kind="rule",
        )
        spec = TaskSpec(raw_request=RAW_REQUEST)

        calls.clear()
        pro = PromptGenerator(
            provider=FakeProvider([PASS1_ANSWER, PASS2_ANSWER]),
            method="provider",
        ).generate(spec, classification, allow_not_ready=True)
        assert len(calls) == 2
        assert pro.passes_executed == 2
        assert pro.prompt_text == PASS2_TEXT
        assert PASS1_TEXT in calls[1]

        calls.clear()
        fast = PromptGenerator(
            provider=FakeProvider([PASS1_ANSWER, PASS2_ANSWER]),
            method="provider", quality="fast",
        ).generate(spec, classification, allow_not_ready=True)
        assert len(calls) == 1
        assert fast.passes_executed == 1
        assert fast.prompt_text == PASS1_TEXT

        with pytest.raises(ValueError):
            PromptGenerator(method="provider", quality="turbo")


# ---------------------------------------------------------------------------
# 2. quality="fast": ровно 1 вызов
# ---------------------------------------------------------------------------

class TestFastOnePass:
    def test_fast_makes_exactly_one_call(self, tmp_path):
        calls: list = []
        client = make_app(
            tmp_path, make_handler([PASS1_ANSWER, PASS2_ANSWER], calls),
        )
        conn_id = create_connection(client)
        add_priced_model(client, conn_id)
        task_id = make_task(client)
        body = {
            "generator": "provider",
            "quality": "fast",
            "selection": {"connection_id": conn_id, "model_id": "gpt-4o-mini"},
        }
        planned = plan_only(client, task_id, body)
        assert planned["budget"]["max_calls"] == 1

        done = confirm_and_generate(client, task_id, body, planned)
        assert done.status_code == 200, done.text
        data = done.json()
        assert len(chat_calls(calls)) == 1
        assert data["prompt_text"] == PASS1_TEXT
        assert data["quality"] == "fast"
        assert data["passes_executed"] == 1
        assert "(1 проход)" in data["version_note"]


# ---------------------------------------------------------------------------
# 3. Невалидный quality → 400/422
# ---------------------------------------------------------------------------

class TestInvalidQuality:
    @pytest.mark.parametrize("bad_quality", ["turbo", 999, "", "PRO"])
    def test_invalid_quality_rejected(self, tmp_path, bad_quality):
        calls: list = []
        client = make_app(tmp_path, make_handler([PASS1_ANSWER], calls))
        conn_id = create_connection(client)
        add_priced_model(client, conn_id)
        task_id = make_task(client)
        response = post(client, f"/api/tasks/{task_id}/prompt", {
            "generator": "provider",
            "quality": bad_quality,
            "selection": {"connection_id": conn_id, "model_id": "gpt-4o-mini"},
        })
        assert response.status_code in (400, 422), response.text
        assert calls == []


# ---------------------------------------------------------------------------
# 4. План/confirm_hash и лимит max_calls=2 (третий вызов запрещён)
# ---------------------------------------------------------------------------

class TestPlanHashAndBudget:
    def test_pro_and_fast_hashes_differ_and_are_stable(self, tmp_path):
        calls: list = []
        client = make_app(tmp_path, make_handler([PASS1_ANSWER], calls))
        conn_id = create_connection(client)
        add_priced_model(client, conn_id)
        task_id = make_task(client)
        selection = {"connection_id": conn_id, "model_id": "gpt-4o-mini"}
        pro_body = {"generator": "provider", "selection": selection}
        fast_body = {"generator": "provider", "quality": "fast",
                     "selection": selection}

        planned_pro = plan_only(client, task_id, pro_body)
        planned_fast = plan_only(client, task_id, fast_body)
        assert planned_pro["hash"] != planned_fast["hash"]
        assert planned_pro["budget"]["max_calls"] == 2
        assert planned_fast["budget"]["max_calls"] == 1

        # Повтор того же quality стабилен.
        repeated_pro = plan_only(client, task_id, pro_body)
        repeated_fast = plan_only(client, task_id, fast_body)
        assert repeated_pro["hash"] == planned_pro["hash"]
        assert repeated_fast["hash"] == planned_fast["hash"]

        # Хэш fast НЕ подходит для pro: 409, ничего не отправлено.
        mismatch = post(client, f"/api/tasks/{task_id}/prompt", {
            **pro_body, "confirm_paid": True,
            "confirm_hash": planned_fast["hash"],
        })
        assert mismatch.status_code == 409, mismatch.text
        assert calls == []

    def test_cost_tracker_with_max_calls_two_blocks_third_call(self):
        tracker = CostTracker(budget=BudgetConfig(max_calls=2))
        provider = MockProvider(response_text=PASS1_ANSWER, tracker=tracker)
        assert provider.chat([{"role": "user", "content": "1"}])
        assert provider.chat([{"role": "user", "content": "2"}])
        assert tracker.call_count == 2
        with pytest.raises(BudgetExceededError):
            provider.chat([{"role": "user", "content": "3"}])
        assert tracker.call_count == 2


# ---------------------------------------------------------------------------
# 5. Падение второго прохода: честный черновик 1-го, не 502 и не шаблон
# ---------------------------------------------------------------------------

class TestSecondPassFailure:
    @pytest.mark.parametrize("failure", [
        {"status": 500, "json": {"error": {"message": "boom " + FAKE_KEY}}},
        "",
        "не JSON вовсе",
        json.dumps({"prompt_text": "   "}, ensure_ascii=False),
    ])
    def test_second_pass_failure_returns_first_pass_honestly(
        self, tmp_path, failure,
    ):
        calls: list = []
        client = make_app(
            tmp_path,
            make_handler([PASS1_ANSWER, failure], calls),
        )
        # max_retries=0, чтобы не ждать повторов транспорта на 500
        conn_id = create_connection(client, max_retries=0)
        add_priced_model(client, conn_id)
        task_id = make_task(client)
        body = {
            "generator": "provider",
            "selection": {"connection_id": conn_id, "model_id": "gpt-4o-mini"},
        }
        planned = plan_only(client, task_id, body)
        done = confirm_and_generate(client, task_id, body, planned)
        assert done.status_code == 200, done.text
        data = done.json()
        assert data["prompt_text"] == PASS1_TEXT
        assert data["passes_executed"] == 1
        assert data["quality"] == "pro"
        assert data["source"] == "model"  # не шаблон
        assert data["version_source"] == "model"
        assert "(1 проход)" in data["version_note"]
        assert any(SECOND_PASS_FAILED_WARNING in w for w in data["warnings"])
        assert FAKE_KEY not in json.dumps(data, ensure_ascii=False)
        assert FAKE_KEY not in done.text
        # одна новая версия — с черновиком первого прохода
        versions = client.get(f"/api/tasks/{task_id}/versions").json()["versions"]
        assert len(versions) == 1
        assert client.get(
            f"/api/versions/{data['version_id']}"
        ).json()["text"] == PASS1_TEXT

    def test_budget_exceeded_on_second_pass_is_not_swallowed(self, tmp_path):
        calls: list = []
        client = make_app(
            tmp_path, make_handler([PASS1_ANSWER, PASS2_ANSWER], calls),
        )
        # Лимит подключения max_calls=1: второй вызов обязан быть
        # заблокирован бюджетом, а не тихо подменён черновиком.
        conn_id = create_connection(client, max_retries=0, max_calls=1)
        add_priced_model(client, conn_id)
        task_id = make_task(client)
        body = {
            "generator": "provider",
            "selection": {"connection_id": conn_id, "model_id": "gpt-4o-mini"},
        }
        planned = plan_only(client, task_id, body)
        result = confirm_and_generate(client, task_id, body, planned)
        assert result.status_code == 400, result.text
        assert len(chat_calls(calls)) == 1
        assert not any(
            SECOND_PASS_FAILED_WARNING in w
            for w in result.json().get("warnings", [])
        )


# ---------------------------------------------------------------------------
# 6. Improve + ACE: 1 вызов, детали сохранены, новая версия, старая цела
# ---------------------------------------------------------------------------

class TestImproveAce:
    def test_improve_is_one_pass_even_with_pro_and_keeps_details(self, tmp_path):
        calls: list = []
        client = make_app(
            tmp_path,
            make_handler([PASS1_ANSWER, IMPROVED_ANSWER], calls),
        )
        conn_id = create_connection(client)
        add_priced_model(client, conn_id)
        task_id = make_task(client)
        selection = {"connection_id": conn_id, "model_id": "gpt-4o-mini"}

        # Сначала быстрая генерация (1 вызов), чтобы получить базовую версию.
        base_body = {"generator": "provider", "quality": "fast",
                     "selection": selection}
        planned_base = plan_only(client, task_id, base_body)
        first = confirm_and_generate(client, task_id, base_body, planned_base)
        assert first.status_code == 200, first.text
        base_data = first.json()
        base_text = base_data["prompt_text"]
        assert len(chat_calls(calls)) == 1

        # Улучшение: quality="pro" НЕ должен добавлять второй проход.
        note = "Добавь сортировку по активности и лимит 500 строк"
        improve_body = {
            "generator": "provider",
            "quality": "pro",
            "selection": selection,
            "improve": True,
            "base_prompt_text": base_text,
            "improve_note": note,
        }
        planned_improve = plan_only(client, task_id, improve_body)
        # План улучшения — 1 вызов, даже если quality=pro.
        assert planned_improve["budget"]["max_calls"] == 1
        second = confirm_and_generate(
            client, task_id, improve_body, planned_improve,
        )
        assert second.status_code == 200, second.text
        improved = second.json()

        calls_chat = chat_calls(calls)
        assert len(calls_chat) == 2  # 1 генерация + 1 улучшение
        improve_message = calls_chat[1]["body"]
        assert base_text in improve_message
        assert note in improve_message
        assert "ACE" in improve_message
        assert "переписывай" in improve_message and "с нуля" in improve_message
        assert "chat_id" not in improve_message or base_text in improve_message

        assert improved["prompt_text"] == IMPROVED_TEXT
        assert improved["passes_executed"] == 1
        assert improved["source"] == "model"
        assert improved["version_id"] != base_data["version_id"]
        assert improved["version_number"] > base_data["version_number"]

        # Старая версия не изменилась.
        old = client.get(f"/api/versions/{base_data['version_id']}").json()
        assert old["text"] == base_text
        versions = client.get(f"/api/tasks/{task_id}/versions").json()["versions"]
        assert {v["version_id"] for v in versions} >= {
            base_data["version_id"], improved["version_id"],
        }


# ---------------------------------------------------------------------------
# 7. Chunked-ответы адаптера (thinking + text) на двух проходах
# ---------------------------------------------------------------------------

class TestChunkedTwoPasses:
    def test_chunked_provider_two_passes_no_empty_no_thinking_leak(self, tmp_path):
        calls: list = []
        client = make_app(
            tmp_path,
            make_handler(
                [PASS1_ANSWER, PASS2_ANSWER], calls, chunked=True,
            ),
        )
        conn = post(client, "/api/connections", {
            "name": "Chunked GLM mock",
            "provider": "mistral",
            "base_url": "https://api.mock.invalid/v1",
            "default_model": "zai-glm-5-3-flash",
            "api_key": FAKE_KEY,
            "price_input_per_1m": 0.0,
            "price_output_per_1m": 0.0,
        })
        assert conn.status_code == 201, conn.text
        conn_id = conn.json()["id"]
        added = post(client, f"/api/connections/{conn_id}/models",
                     {"model_id": "zai-glm-5-3-flash"})
        assert added.status_code == 201, added.text
        task_id = make_task(client)

        response = post(client, f"/api/tasks/{task_id}/prompt", {
            "generator": "provider",
            "selection": {
                "connection_id": conn_id, "model_id": "zai-glm-5-3-flash",
            },
        })
        assert response.status_code == 200, response.text
        data = response.json()
        assert len(chat_calls(calls)) == 2
        assert data["prompt_text"] == PASS2_TEXT
        assert data["passes_executed"] == 2
        assert data["source"] == "model"
        assert THINKING_SECRET not in response.text
        assert PASS1_TEXT in chat_calls(calls)[1]["body"]
