"""Chunked assistant content (GLM via Mistral): список thinking + text.

Живой Mistral для zai-glm-5-3-flash возвращает message.content списком:
[{"type":"thinking","thinking":[{"type":"text","text":"..."}]},
 {"type":"text","text":"{\"prompt_text\": ...}"}].
Адаптер обязан нормализовать это в строку, НЕ включая thinking-текст;
PromptGenerator должен устойчиво извлекать JSON из строки/обёртки/текста
вокруг JSON, но по-прежнему отклонять мусор и пустой prompt_text.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
from fastapi.testclient import TestClient
from openai import OpenAI
from openai.types.chat import ChatCompletion

from gepa_studio.app import create_app
from gepa_studio.errors import ProviderError
from gepa_studio.prompt_gen import GenerationError, PromptGenerator
from gepa_studio.providers.openai_compatible import (
    OpenAICompatibleProvider,
    _extract_message_text,
)
from gepa_studio.secrets import FileSecretStore
from gepa_studio.types import BudgetConfig, ProviderConfig

PORT = 8765
FAKE_KEY = "FAKE_SECRET_CHUNKED_KEY_123456"
THINKING_SECRET = "СЕКРЕТНЫЕ_МЫСЛИ_ТЕСТ"
GOOD_PROMPT_TEXT = "Готовый промпт для кофейни: вежливо отвечай клиентам."
GOOD_ANSWER = json.dumps({
    "prompt_text": GOOD_PROMPT_TEXT,
    "parts": [{
        "artifact_kind": "text_prompt",
        "title": "Промпт",
        "text": GOOD_PROMPT_TEXT,
    }],
    "warnings": [],
}, ensure_ascii=False)


def mistral_chunks(text: str = GOOD_ANSWER) -> list[dict]:
    return [
        {
            "type": "thinking",
            "thinking": [{"type": "text", "text": THINKING_SECRET}],
        },
        {"type": "text", "text": text},
    ]


def chat_completion_payload(content, *, prompt_tokens=12, completion_tokens=8) -> dict:
    return {
        "id": "chatcmpl-chunked-mock",
        "object": "chat.completion",
        "created": 0,
        "model": "zai-glm-5-3-flash",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": content},
            "finish_reason": "stop",
        }],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }


def make_provider(handler, *, model: str = "zai-glm-5-3-flash") -> OpenAICompatibleProvider:
    config = ProviderConfig(
        name="mistral",
        base_url="https://api.mock.invalid/v1",
        default_model=model,
        price_input_per_1m=0.15,
        price_output_per_1m=0.60,
    )
    return OpenAICompatibleProvider(
        config,
        api_key=FAKE_KEY,
        model=model,
        base_url="https://api.mock.invalid/v1",
        budget=BudgetConfig(max_calls=5),
        transport=httpx.MockTransport(handler),
        async_transport=httpx.MockTransport(handler),
    )


def make_app(tmp_path, handler):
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


def sec():
    return {
        "X-Studio-Request": "1",
        "Origin": f"http://127.0.0.1:{PORT}",
        "Content-Type": "application/json",
    }


class TestExtractMessageText:
    def test_string_and_none_preserve_old_semantics(self):
        assert _extract_message_text(SimpleNamespace(content="обычная строка")) == "обычная строка"
        assert _extract_message_text(SimpleNamespace(content=None)) == ""
        assert _extract_message_text(SimpleNamespace(content="")) == ""

    def test_list_of_dict_chunks_joins_only_text_and_drops_thinking(self):
        msg = SimpleNamespace(content=mistral_chunks('{"prompt_text":"ok"}'))
        result = _extract_message_text(msg)
        assert isinstance(result, str)
        assert result == '{"prompt_text":"ok"}'
        assert THINKING_SECRET not in result

    def test_list_of_object_chunks(self):
        msg = SimpleNamespace(content=[
            SimpleNamespace(type="thinking", thinking=[SimpleNamespace(type="text", text=THINKING_SECRET)]),
            SimpleNamespace(type="text", text='{"prompt_text":'),
            SimpleNamespace(type="text", text='"склеено"}'),
        ])
        result = _extract_message_text(msg)
        assert isinstance(result, str)
        assert result == '{"prompt_text":"склеено"}'
        assert THINKING_SECRET not in result

    def test_typeless_text_chunk_is_accepted_but_thinking_is_never_leaked(self):
        msg = SimpleNamespace(content=[
            {"type": "thinking", "thinking": [{"type": "text", "text": THINKING_SECRET}]},
            {"text": '{"prompt_text":"без типа"}'},
        ])
        assert _extract_message_text(msg) == '{"prompt_text":"без типа"}'

    def test_thinking_only_returns_empty_string(self):
        msg = SimpleNamespace(content=[
            {"type": "thinking", "thinking": [{"type": "text", "text": THINKING_SECRET}]},
        ])
        result = _extract_message_text(msg)
        assert isinstance(result, str)
        assert result == ""
        assert THINKING_SECRET not in result


class TestProviderChunkedContent:
    def test_chat_sync_returns_text_string_without_thinking(self):
        calls: list = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            return httpx.Response(200, json=chat_completion_payload(mistral_chunks()))

        provider = make_provider(handler)
        result = provider.chat([{"role": "user", "content": "сделай промпт"}])
        assert isinstance(result, str)
        assert result == GOOD_ANSWER
        assert THINKING_SECRET not in result
        assert len(calls) == 1
        assert provider.tracker.call_count == 1

    def test_chat_async_returns_text_string_without_thinking(self):
        calls: list = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            return httpx.Response(200, json=chat_completion_payload(mistral_chunks()))

        provider = make_provider(handler)
        result = asyncio.run(provider.achat([{"role": "user", "content": "сделай промпт"}]))
        assert isinstance(result, str)
        assert result == GOOD_ANSWER
        assert THINKING_SECRET not in result
        assert len(calls) == 1

    def test_real_openai_sdk_parses_chunked_content_then_provider_normalizes(self):
        # Реальный OpenAI SDK (2.54.0) принимает message.content списком
        # (чат-клиент парсит ответ лояльно; strict model_validate списка не
        # принимает, поэтому объект ChatCompletion собираем model_construct).
        payload = chat_completion_payload(mistral_chunks())
        cc = ChatCompletion.model_construct(**payload)
        assert isinstance(cc.choices[0].message.content, list)
        assert _extract_message_text(cc.choices[0].message) == GOOD_ANSWER

        client = OpenAI(
            api_key="placeholder",
            base_url="https://api.mock.invalid/v1",
            http_client=httpx.Client(transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json=payload)
            )),
        )
        response = client.chat.completions.create(
            model="zai-glm-5-3-flash",
            messages=[{"role": "user", "content": "привет"}],
        )
        assert isinstance(response.choices[0].message.content, list)
        assert _extract_message_text(response.choices[0].message) == GOOD_ANSWER

    def test_thinking_only_success_returns_empty_string_and_records_usage(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=chat_completion_payload([
                {"type": "thinking", "thinking": [{"type": "text", "text": THINKING_SECRET}]},
            ]))

        provider = make_provider(handler)
        result = provider.chat([{"role": "user", "content": "x"}])
        assert result == ""
        assert provider.tracker.call_count == 1
        record = provider.tracker.records[0]
        assert record.success is True
        assert record.prompt_tokens == 12
        assert record.completion_tokens == 8


class TestParserAndGeneratorWithChunkedResponse:
    def test_generator_parses_json_variants_and_rejects_garbage(self):
        gen = PromptGenerator(provider=SimpleNamespace(chat=lambda messages: GOOD_ANSWER), method="provider")
        payload = gen._parse_provider_answer(GOOD_ANSWER)
        assert payload["prompt_text"] == GOOD_PROMPT_TEXT
        fenced = "```json\n" + GOOD_ANSWER + "\n```"
        assert gen._parse_provider_answer(fenced)["prompt_text"] == GOOD_PROMPT_TEXT
        with_text = "Вот готовый промпт:\n" + GOOD_ANSWER + "\nНадеюсь, подойдёт."
        assert gen._parse_provider_answer(with_text)["prompt_text"] == GOOD_PROMPT_TEXT
        for bad in (
            "просто текст без JSON",
            '{"prompt_text": ""}',
            '{"other": "поле"}',
            '[{"prompt_text": "массив"}]',
        ):
            try:
                gen._parse_provider_answer(bad)
            except GenerationError:
                continue
            raise AssertionError(f"ожидалась GenerationError для {bad!r}")

    def test_full_provider_generation_with_chunked_mistral_response(self, tmp_path):
        calls: list = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            if request.url.path.endswith("/chat/completions"):
                return httpx.Response(200, json=chat_completion_payload(mistral_chunks()))
            return httpx.Response(404, json={"error": {"message": "not found"}})

        client = make_app(tmp_path, handler)
        created = client.post("/api/connections", json={
            "name": "Chunked GLM mock",
            "provider": "mistral",
            "base_url": "https://api.mock.invalid/v1",
            "default_model": "zai-glm-5-3-flash",
            "api_key": FAKE_KEY,
            "price_input_per_1m": 0.0,
            "price_output_per_1m": 0.0,
        }, headers=sec())
        assert created.status_code == 201, created.text
        conn_id = created.json()["id"]
        added = client.post(f"/api/connections/{conn_id}/models", json={
            "model_id": "zai-glm-5-3-flash",
        }, headers=sec())
        assert added.status_code == 201, added.text

        task = client.post("/api/tasks", json={
            "raw_request": "Сделай промпт для бота кофейни: вежливо отвечает клиентам.",
        }, headers=sec())
        assert task.status_code == 200, task.text
        task_id = task.json()["task_id"]

        generated = client.post(f"/api/tasks/{task_id}/prompt", json={
            "generator": "provider",
            "selection": {"connection_id": conn_id, "model_id": "zai-glm-5-3-flash"},
        }, headers=sec())
        assert generated.status_code == 200, generated.text
        data = generated.json()
        assert data["prompt_text"] == GOOD_PROMPT_TEXT
        assert data["source"] == "model"
        assert data["version_source"] == "model"
        assert data["model_id"] == "zai-glm-5-3-flash"
        assert THINKING_SECRET not in generated.text
        assert any(path.endswith("/chat/completions") for path in calls)

        versions = client.get(f"/api/tasks/{task_id}/versions").json()["versions"]
        assert any(v["source"] == "model" for v in versions)
