"""Простое подключение модели: тест до сохранения, метаданные, авто-primary.

Все проверки идут через HTTP API с подменённым транспортом провайдера
(httpx.MockTransport) — без реальной сети и без платных вызовов:

- POST /api/connections/test проверяет Base URL + ключ БЕЗ сохранения в
  connections.json / SecretStore; ключ не попадает в ответ и не логируется;
- для существующего подключения пустое поле ключа использует сохранённый ключ;
- ключ уходит только на введённый Base URL (заголовки проверяются на проводе),
  неверный ключ / 404 / таймаут дают честную ошибку без утечки ключа;
- метаданные моделей: context_window (разные реальные имена полей API), цены
  и возможности; без метаданных контекст = None («не сообщается провайдером»);
- POST /api/connections/save сохраняет подключение и выбранные модели,
  ставит первую основной, назначает технические роли, availability=unknown;
- контекст модели реально передаётся в провайдер/preflight;
- цена модели не наследуется от модели по умолчанию подключения;
- сохранение переживает перезапуск приложения;
- старые models.json без новых полей загружаются.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from gepa_studio.app import create_app
from gepa_studio.factory import build_provider
from gepa_studio.models import ModelEntry, ModelRegistry
from gepa_studio.providers.openai_compatible import normalize_model_details
from gepa_studio.secrets import FileSecretStore
from gepa_studio.types import AuthType

PORT = 8765
FAKE_KEY = "FAKE_SECRET_SIMPLE_CONNECT_123456"

READY_REQUEST = (
    "Напиши продающий пост для Telegram-канала о новых курсах. "
    "Цель: записать людей на вебинар. Аудитория: владельцы малого бизнеса. "
    "Формат: пост до 800 символов. Язык: русский. "
    "Критерии: есть призыв к действию, простые предложения. "
    "Ограничения: без обещаний дохода."
)

PROMPT_ANSWER = json.dumps({
    "prompt_text": "Сгенерированный моделью промпт.",
    "parts": [{
        "artifact_kind": "text_prompt",
        "title": "Промпт",
        "text": "Сгенерированный моделью промпт.",
    }],
    "warnings": [],
}, ensure_ascii=False)

MODELS_WITH_METADATA = [
    {
        "id": "mistral-large-latest",
        "object": "model",
        "created": 1700000000,
        "owned_by": "mistralai",
        "max_context_length": 131072,
        "capabilities": {"completion_chat": True, "vision": True,
                         "function_calling": True},
        "default_model_temperature": 0.7,
    },
    {
        "id": "openrouter/model-x",
        "context_length": 64000,
        "pricing": {"prompt": "0.0000002", "completion": "0.0000008"},
        "architecture": {"input_modalities": ["text", "image"],
                         "output_modalities": ["text"]},
        "top_provider": {"context_length": 32000},
    },
    {
        "id": "plain-model-no-meta",
        "object": "model",
        "owned_by": "someone",
    },
]


def models_listing(data=None) -> httpx.Response:
    return httpx.Response(200, json={"object": "list", "data": data if data is not None else MODELS_WITH_METADATA})


def chat_completion(content: str = PROMPT_ANSWER) -> httpx.Response:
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


def make_handler(*, models_status=200, timeout=False, calls=None,
                 data=None, chat_status=200):
    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append({
                "method": request.method,
                "url": str(request.url),
                "path": request.url.path,
                "headers": dict(request.headers),
            })
        if timeout:
            raise httpx.ReadTimeout("mock timeout", request=request)
        if request.url.path.endswith("/models"):
            if models_status != 200:
                return httpx.Response(models_status, json={"error": {"message": "denied"}})
            return models_listing(data)
        if request.url.path.endswith("/chat/completions"):
            if chat_status != 200:
                return httpx.Response(chat_status, json={"error": {"message": "boom"}})
            return chat_completion()
        return httpx.Response(404, json={"error": {"message": "not found"}})
    return handler


def make_client(tmp_path: Path, *, allow_live: bool = True, handler=None,
                data_dir: Path | None = None):
    resolved = data_dir or (tmp_path / ".gepa_studio")
    resolved.mkdir(parents=True, exist_ok=True)
    transport_handler = handler or make_handler()
    app = create_app(
        data_dir=resolved,
        demo_mode=False,
        port=PORT,
        secret_store=FileSecretStore(resolved / "secrets.json"),
        allow_live=allow_live,
        provider_transport_factory=lambda: httpx.MockTransport(transport_handler),
    )
    return TestClient(app, base_url=f"http://127.0.0.1:{PORT}")


def headers():
    return {
        "X-Studio-Request": "1",
        "Origin": f"http://127.0.0.1:{PORT}",
        "Content-Type": "application/json",
    }


def post(client, url, body=None):
    return client.post(url, json=body, headers=headers())


def make_ready_task(client) -> str:
    response = post(client, "/api/tasks", {"raw_request": READY_REQUEST})
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "ready"
    return response.json()["task_id"]


# ---------------------------------------------------------------------------
# 1. Тест ДО сохранения: ключ и подключение никуда не записываются
# ---------------------------------------------------------------------------

class TestPreSaveConnectionTest:
    def test_test_returns_metadata_and_saves_nothing(self, tmp_path):
        calls: list = []
        client = make_client(tmp_path, handler=make_handler(calls=calls))
        response = post(client, "/api/connections/test", {
            "base_url": "https://api.mistral.ai/v1",
            "api_key": FAKE_KEY,
        })
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["ok"] is True
        assert data["provider"] == "mistral"  # определён по каталогу из Base URL
        assert data["auth_type"] == "bearer"
        assert data["count"] == 3
        assert FAKE_KEY not in response.text

        by_id = {item["model_id"]: item for item in data["models"]}
        large = by_id["mistral-large-latest"]
        assert large["context_window"] == 131072
        assert large["context_source"] == "max_context_length"
        assert "vision" in large["capabilities"]
        assert "completion_chat" in large["capabilities"]
        assert large["metadata"]["owned_by"] == "mistralai"
        assert large["metadata"]["default_model_temperature"] == 0.7

        router = by_id["openrouter/model-x"]
        assert router["context_window"] == 64000
        assert router["price_input_per_1m"] == pytest.approx(0.2)
        assert router["price_output_per_1m"] == pytest.approx(0.8)
        assert router["price_source"] == "provider_api"
        assert "input:image" in router["capabilities"]

        plain = by_id["plain-model-no-meta"]
        assert plain["context_window"] is None
        assert plain["context_source"] is None
        assert plain["price_input_per_1m"] is None

        # Ничего не сохранено: ни подключений, ни ключей.
        assert client.get("/api/connections").json()["connections"] == []
        secret_path = tmp_path / ".gepa_studio" / "secrets.json"
        if secret_path.exists():
            assert FAKE_KEY not in secret_path.read_text(encoding="utf-8")
        assert not (tmp_path / ".gepa_studio" / "connections.json").exists()

        # Ровно один GET /models на введённый Base URL; ключ уходит туда же.
        assert len(calls) == 1
        assert calls[0]["method"] == "GET"
        assert calls[0]["url"] == "https://api.mistral.ai/v1/models"
        assert calls[0]["headers"].get("authorization") == f"Bearer {FAKE_KEY}"

    def test_custom_url_without_provider_defaults_to_bearer(self, tmp_path):
        calls: list = []
        client = make_client(tmp_path, handler=make_handler(calls=calls))
        response = post(client, "/api/connections/test", {
            "base_url": "https://my-gateway.example.com/v1",
            "api_key": FAKE_KEY,
        })
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["ok"] is True
        assert data["provider"] == "custom"
        assert calls[0]["headers"].get("authorization") == f"Bearer {FAKE_KEY}"

    def test_known_anthropic_auth_style_and_headers(self, tmp_path):
        calls: list = []
        client = make_client(tmp_path, handler=make_handler(calls=calls))
        response = post(client, "/api/connections/test", {
            "base_url": "https://api.anthropic.com/v1/",
            "api_key": FAKE_KEY,
        })
        assert response.status_code == 200, response.text
        assert response.json()["provider"] == "anthropic"
        assert response.json()["auth_type"] == "x_api_key"
        sent = calls[0]["headers"]
        assert sent.get("x-api-key") == FAKE_KEY
        assert "authorization" not in sent
        assert sent.get("anthropic-version") == "2023-06-01"

    def test_gate_closed_blocks_without_network(self, tmp_path):
        calls: list = []
        client = make_client(tmp_path, allow_live=False,
                             handler=make_handler(calls=calls))
        response = post(client, "/api/connections/test", {
            "base_url": "https://api.mistral.ai/v1", "api_key": FAKE_KEY,
        })
        assert response.status_code == 400
        assert "Живые вызовы отключены" in response.json()["detail"]
        assert calls == []

    def test_wrong_key_reports_auth_error_without_leak(self, tmp_path):
        client = make_client(tmp_path, handler=make_handler(models_status=401))
        response = post(client, "/api/connections/test", {
            "base_url": "https://api.mistral.ai/v1", "api_key": FAKE_KEY,
        })
        assert response.status_code == 200
        data = response.json()
        assert data["ok"] is False
        assert "авторизац" in data["detail"].lower()
        assert FAKE_KEY not in response.text

    def test_404_reports_endpoint_error(self, tmp_path):
        client = make_client(tmp_path, handler=make_handler(models_status=404))
        response = post(client, "/api/connections/test", {
            "base_url": "https://example.invalid/v1", "api_key": FAKE_KEY,
        })
        data = response.json()
        assert data["ok"] is False
        assert "404" in data["detail"]
        assert FAKE_KEY not in response.text

    def test_timeout_reports_timeout_error(self, tmp_path):
        client = make_client(tmp_path, handler=make_handler(timeout=True))
        response = post(client, "/api/connections/test", {
            "base_url": "https://example.invalid/v1", "api_key": FAKE_KEY,
        })
        data = response.json()
        assert data["ok"] is False
        assert "таймаут" in data["detail"].lower()
        assert FAKE_KEY not in response.text

    def test_models_without_metadata_are_valid(self, tmp_path):
        client = make_client(tmp_path, handler=make_handler(
            data=[{"id": "bare-model"}],
        ))
        response = post(client, "/api/connections/test", {
            "base_url": "https://bare.example.invalid/v1", "api_key": FAKE_KEY,
        })
        assert response.status_code == 200
        data = response.json()
        assert data["ok"] is True
        item = data["models"][0]
        assert item["model_id"] == "bare-model"
        assert item["context_window"] is None
        assert item["price_input_per_1m"] is None
        assert item["metadata"] == {}

    def test_invalid_base_url_rejected_without_network(self, tmp_path):
        calls: list = []
        client = make_client(tmp_path, handler=make_handler(calls=calls))
        for bad in ("", "not-a-url", "ftp://example.com/v1",
                    "https://user:pass@example.com/v1"):
            response = post(client, "/api/connections/test", {
                "base_url": bad, "api_key": FAKE_KEY,
            })
            assert response.status_code == 400, bad
            assert FAKE_KEY not in response.text
        # Ключ не ушёл ни на один адрес.
        assert calls == []

    def test_empty_key_rejected_before_network(self, tmp_path):
        calls: list = []
        client = make_client(tmp_path, handler=make_handler(calls=calls))
        response = post(client, "/api/connections/test", {
            "base_url": "https://api.mistral.ai/v1",
        })
        assert response.status_code == 400
        assert "ключ" in response.json()["detail"].lower()
        assert calls == []

    def test_existing_connection_empty_key_uses_stored_key(self, tmp_path):
        calls: list = []
        client = make_client(tmp_path, handler=make_handler(calls=calls))
        created = post(client, "/api/connections", {
            "name": "Mistral",
            "provider": "mistral",
            "base_url": "https://api.mistral.ai/v1",
            "default_model": "mistral-small-latest",
            "api_key": FAKE_KEY,
        })
        assert created.status_code == 201
        conn_id = created.json()["id"]
        calls.clear()

        response = post(client, "/api/connections/test", {
            "connection_id": conn_id,
            "base_url": "https://api.mistral.ai/v1",
            "api_key": "",
        })
        assert response.status_code == 200, response.text
        assert response.json()["ok"] is True
        assert FAKE_KEY not in response.text
        assert calls[0]["headers"].get("authorization") == f"Bearer {FAKE_KEY}"

    def test_existing_connection_new_url_and_new_key_use_typed_values(self, tmp_path):
        calls: list = []
        client = make_client(tmp_path, handler=make_handler(calls=calls))
        created = post(client, "/api/connections", {
            "name": "Старое",
            "provider": "custom",
            "base_url": "https://old.example.invalid/v1",
            "default_model": "old-model",
            "api_key": "OLD_STORED_KEY_VALUE",
        })
        conn_id = created.json()["id"]
        calls.clear()
        new_key = "TYPED_NEW_KEY_VALUE_987654"
        response = post(client, "/api/connections/test", {
            "connection_id": conn_id,
            "base_url": "https://new.example.invalid/v1",
            "api_key": new_key,
        })
        assert response.status_code == 200, response.text
        assert "/api/connections/test" and calls[0]["url"] == "https://new.example.invalid/v1/models"
        assert calls[0]["headers"].get("authorization") == f"Bearer {new_key}"
        assert new_key not in response.text
        # Сохранённое подключение и ключ не изменились тестом.
        item = client.get("/api/connections").json()["connections"][0]
        assert item["base_url"] == "https://old.example.invalid/v1"


# ---------------------------------------------------------------------------
# 2. Сохранение: подключение + выбранные модели + авто-primary
# ---------------------------------------------------------------------------

class TestSaveAndUse:
    def test_save_creates_connection_models_primary_and_roles(self, tmp_path):
        client = make_client(tmp_path)
        test = post(client, "/api/connections/test", {
            "base_url": "https://api.mistral.ai/v1", "api_key": FAKE_KEY,
        })
        assert test.status_code == 200 and test.json()["ok"] is True
        tested = {m["model_id"]: m for m in test.json()["models"]}
        chosen = ["mistral-large-latest", "plain-model-no-meta"]

        save = post(client, "/api/connections/save", {
            "base_url": "https://api.mistral.ai/v1",
            "api_key": FAKE_KEY,
            "models": [tested[mid] for mid in chosen],
            "primary_model_id": chosen[0],
        })
        assert save.status_code == 200, save.text
        data = save.json()
        assert FAKE_KEY not in save.text
        conn_id = data["connection"]["id"]
        assert data["connection"]["has_api_key"] is True
        assert data["connection"]["models_count"] == 2
        assert data["connection"]["default_model"] == chosen[0]
        assert data["connection"]["name"]  # авто-название по провайдеру
        assert data["primary_model_id"] == chosen[0]

        by_id = {m["model_id"]: m for m in data["models"]}
        primary = by_id[chosen[0]]
        assert primary["is_primary"] is True
        assert primary["context_window"] == 131072
        assert primary["availability"] == "unknown"  # список ≠ проверка генерации
        assert "prompt_generator_model" in primary["roles"]
        assert "task_model" in primary["roles"]
        # vision — по подтверждённой capability мока; audio не подтверждена
        assert len(primary["roles"]) == 5
        assert "vision_model" in primary["roles"]
        assert "audio_model" not in primary["roles"]

        other = by_id[chosen[1]]
        assert other["is_primary"] is False
        assert other["roles"] == []  # другая модель не назначается автоматически
        assert other["context_window"] is None

        # models.json / connections.json / secrets.json: ключ только в SecretStore
        data_dir = tmp_path / ".gepa_studio"
        connections_text = (data_dir / "connections.json").read_text(encoding="utf-8")
        models_text = (data_dir / "models.json").read_text(encoding="utf-8")
        assert FAKE_KEY not in connections_text
        assert FAKE_KEY not in models_text
        assert "mistral-large-latest" in models_text
        assert "context_window" in models_text
        store = FileSecretStore(data_dir / "secrets.json")
        assert store.get_secret(conn_id) == FAKE_KEY

    def test_models_and_key_persist_across_restart(self, tmp_path):
        data_dir = tmp_path / ".gepa_studio"
        client = make_client(tmp_path, data_dir=data_dir)
        test = post(client, "/api/connections/test", {
            "base_url": "https://api.mistral.ai/v1", "api_key": FAKE_KEY,
        })
        tested = {m["model_id"]: m for m in test.json()["models"]}
        save = post(client, "/api/connections/save", {
            "base_url": "https://api.mistral.ai/v1",
            "api_key": FAKE_KEY,
            "models": [tested["mistral-large-latest"]],
        })
        assert save.status_code == 200, save.text
        conn_id = save.json()["connection"]["id"]

        # «Перезапуск»: новый экземпляр приложения на том же каталоге данных.
        restarted = make_client(tmp_path, data_dir=data_dir)
        connections = restarted.get("/api/connections").json()["connections"]
        assert len(connections) == 1
        assert connections[0]["id"] == conn_id
        assert connections[0]["has_api_key"] is True
        models = restarted.get(f"/api/models?connection_id={conn_id}").json()["models"]
        assert len(models) == 1
        model = models[0]
        assert model["model_id"] == "mistral-large-latest"
        assert model["context_window"] == 131072
        assert model["context_source"] == "max_context_length"
        assert model["is_primary"] is True
        assert model["availability"] == "unknown"
        assert model["capabilities"]
        # Цена из достоверного каталога для mistral-small-latest не наследуется
        # моделью mistral-large-latest.
        assert model["price_input_per_1m"] is None

    def test_primary_model_works_for_prompt_generation(self, tmp_path):
        calls: list = []
        client = make_client(tmp_path, handler=make_handler(calls=calls))
        test = post(client, "/api/connections/test", {
            "base_url": "https://api.mistral.ai/v1", "api_key": FAKE_KEY,
        })
        tested = {m["model_id"]: m for m in test.json()["models"]}
        # Модель с ценой из API (pricing dict) — известная заявленная цена.
        model = tested["openrouter/model-x"]
        save = post(client, "/api/connections/save", {
            "base_url": "https://api.mistral.ai/v1",
            "api_key": FAKE_KEY,
            "models": [model],
        })
        assert save.status_code == 200, save.text
        conn_id = save.json()["connection"]["id"]
        calls.clear()

        task_id = make_ready_task(client)
        selection = {"connection_id": conn_id, "model_id": "openrouter/model-x"}
        body = {"generator": "provider", "quality": "fast", "selection": selection}
        first = post(client, f"/api/tasks/{task_id}/prompt", body)
        assert first.status_code == 403, first.text
        planned = first.json()["planned"]
        assert planned["roles"][0]["price_state"] == "declared"
        assert calls == []  # до подтверждения не отправлено ничего

        done = post(client, f"/api/tasks/{task_id}/prompt", {
            **body, "confirm_paid": True, "confirm_hash": planned["hash"],
        })
        assert done.status_code == 200, done.text
        assert done.json()["prompt_text"] == "Сгенерированный моделью промпт."
        assert len(calls) == 1
        assert calls[0]["path"].endswith("/chat/completions")

    def test_unknown_price_still_blocked_after_save(self, tmp_path):
        calls: list = []
        client = make_client(tmp_path, handler=make_handler(calls=calls))
        test = post(client, "/api/connections/test", {
            "base_url": "https://no-catalog.example.invalid/v1", "api_key": FAKE_KEY,
        })
        tested = {m["model_id"]: m for m in test.json()["models"]}
        model = tested["plain-model-no-meta"]  # ни API, ни каталог цены не дают
        save = post(client, "/api/connections/save", {
            "base_url": "https://no-catalog.example.invalid/v1",
            "api_key": FAKE_KEY,
            "models": [model],
        })
        assert save.status_code == 200, save.text
        conn_id = save.json()["connection"]["id"]
        calls.clear()
        task_id = make_ready_task(client)
        response = post(client, f"/api/tasks/{task_id}/prompt", {
            "generator": "provider",
            "selection": {"connection_id": conn_id,
                          "model_id": "plain-model-no-meta"},
        })
        assert response.status_code == 400
        assert "цена модели неизвестна" in response.json()["detail"]
        assert calls == []  # защита unknown_cost_policy="block" не ослаблена

    def test_manual_model_id_without_api_listing(self, tmp_path):
        client = make_client(tmp_path, handler=make_handler(
            data=[],  # провайдер не отдаёт список
        ))
        test = post(client, "/api/connections/test", {
            "base_url": "https://empty-list.example.invalid/v1",
            "api_key": FAKE_KEY,
        })
        assert test.status_code == 200
        assert test.json()["ok"] is True and test.json()["count"] == 0
        save = post(client, "/api/connections/save", {
            "base_url": "https://empty-list.example.invalid/v1",
            "api_key": FAKE_KEY,
            "models": [{
                "model_id": "manual-model-id",
                "added_manually": True,
                "context_window": 4096,
            }],
        })
        assert save.status_code == 200, save.text
        data = save.json()
        model = data["models"][0]
        assert model["model_id"] == "manual-model-id"
        assert model["added_manually"] is True
        assert model["context_window"] == 4096
        assert model["is_primary"] is True
        assert model["availability"] == "unknown"

    def test_edit_existing_connection_changes_key_and_url_keeps_limits(self, tmp_path):
        calls: list = []
        client = make_client(tmp_path, handler=make_handler(calls=calls))
        # Второе подключение не должно быть затронуто правкой первого.
        other = post(client, "/api/connections", {
            "name": "Другое",
            "provider": "custom",
            "base_url": "https://other.example.invalid/v1",
            "default_model": "other-model",
            "api_key": "OTHER_KEY_VALUE_123456",
        })
        assert other.status_code == 201
        test = post(client, "/api/connections/test", {
            "base_url": "https://api.mistral.ai/v1", "api_key": FAKE_KEY,
        })
        tested = {m["model_id"]: m for m in test.json()["models"]}
        save = post(client, "/api/connections/save", {
            "base_url": "https://api.mistral.ai/v1",
            "api_key": FAKE_KEY,
            "max_calls": 5,
            "models": [tested["mistral-large-latest"]],
        })
        conn_id = save.json()["connection"]["id"]
        calls.clear()
        new_key = "ROTATED_KEY_VALUE_987654321"
        new_url = "https://api.mistral.ai/v1/"

        # Тест существующего подключения с новым URL и ключом.
        probe = post(client, "/api/connections/test", {
            "connection_id": conn_id, "base_url": new_url, "api_key": new_key,
        })
        assert probe.status_code == 200 and probe.json()["ok"] is True
        assert calls[0]["headers"].get("authorization") == f"Bearer {new_key}"

        # Сохранение правок: ключ и URL меняются, лимит вызовов сохраняется.
        updated = post(client, "/api/connections/save", {
            "connection_id": conn_id,
            "base_url": new_url,
            "api_key": new_key,
            "models": [],
        })
        assert updated.status_code == 200, updated.text
        item = updated.json()["connection"]
        assert item["max_calls"] == 5
        assert item["has_api_key"] is True
        store = FileSecretStore(tmp_path / ".gepa_studio" / "secrets.json")
        assert store.get_secret(conn_id) == new_key
        # Другое подключение и его ключ на месте.
        other_item = [c for c in client.get("/api/connections").json()["connections"]
                      if c["id"] != conn_id][0]
        assert other_item["base_url"] == "https://other.example.invalid/v1"
        assert store.get_secret(other_item["id"]) == "OTHER_KEY_VALUE_123456"

    def test_save_validation_rejects_bad_inputs(self, tmp_path):
        client = make_client(tmp_path)
        bad_url = post(client, "/api/connections/save", {
            "base_url": "not-a-url", "api_key": FAKE_KEY,
        })
        assert bad_url.status_code == 400
        bad_meta = post(client, "/api/connections/save", {
            "base_url": "https://example.invalid/v1",
            "api_key": FAKE_KEY,
            "models": [{"model_id": "m", "context_window": -5}],
        })
        assert bad_meta.status_code == 400
        assert "контекст" in bad_meta.json()["detail"].lower()
        # Ничего не создано после ошибок валидации.
        assert client.get("/api/connections").json()["connections"] == []


# ---------------------------------------------------------------------------
# 3. Контекст и цены на уровне модели реально работают в провайдере
# ---------------------------------------------------------------------------

class TestPerModelContextAndPrice:
    def test_context_window_from_model_entry_reaches_provider_preflight(self, tmp_path):
        calls: list = []
        client = make_client(tmp_path, handler=make_handler(calls=calls))
        save = post(client, "/api/connections/save", {
            "base_url": "https://ctx.example.invalid/v1",
            "api_key": FAKE_KEY,
            "models": [{
                "model_id": "small-context-model",
                "context_window": 40,
            }],
        })
        assert save.status_code == 200, save.text
        ctx = client.app.state.context
        conn_id = save.json()["connection"]["id"]
        cfg = ctx.connections.get(conn_id)
        entry = ctx.model_registry.get(conn_id, "small-context-model")

        tracker = __import__("gepa_studio.pricing", fromlist=["CostTracker"]).CostTracker()
        provider = build_provider(cfg, ctx.connections, tracker=tracker,
                                  model=entry.model_id, model_entry=entry)
        assert provider.context_window == 40

        # Огромное сообщение (~4 chars/token) не проходит приблизительную
        # проверку контекста ДО отправки — сеть не вызывается.
        with pytest.raises(Exception) as excinfo:
            provider.chat([{"role": "user", "content": "x" * 2000}])
        assert "context_window" in str(excinfo.value)
        assert calls == []

    def test_default_model_price_not_inherited_by_other_model(self, tmp_path):
        client = make_client(tmp_path)
        # Подключение с ценой по умолчанию для default_model.
        created = post(client, "/api/connections", {
            "name": "Цены",
            "provider": "custom",
            "base_url": "https://price.example.invalid/v1",
            "default_model": "default-model",
            "api_key": FAKE_KEY,
            "price_input_per_1m": 1.0,
            "price_output_per_1m": 2.0,
        })
        assert created.status_code == 201
        conn_id = created.json()["id"]
        # Вторая модель добавляется через save без своей цены.
        saved = post(client, "/api/connections/save", {
            "connection_id": conn_id,
            "base_url": "https://price.example.invalid/v1",
            "models": [{"model_id": "other-model"}],
        })
        assert saved.status_code == 200, saved.text
        ctx = client.app.state.context
        cfg = ctx.connections.get(conn_id)
        entry = ctx.model_registry.get(conn_id, "other-model")
        provider = build_provider(cfg, ctx.connections, model="other-model", model_entry=entry)
        assert provider.config.price_input_per_1m is None
        assert provider.config.price_output_per_1m is None
        # А модель по умолчанию сохраняет цену подключения.
        provider_default = build_provider(
            cfg, ctx.connections, model="default-model",
        )
        assert provider_default.config.price_input_per_1m == 1.0
        assert provider_default.config.price_output_per_1m == 2.0

    def test_model_own_price_is_used_by_factory(self, tmp_path):
        client = make_client(tmp_path)
        save = post(client, "/api/connections/save", {
            "base_url": "https://priced.example.invalid/v1",
            "api_key": FAKE_KEY,
            "models": [{
                "model_id": "priced-model",
                "price_input_per_1m": 0.3,
                "price_output_per_1m": 0.9,
                "price_source": "provider_api",
            }],
        })
        assert save.status_code == 200, save.text
        ctx = client.app.state.context
        conn_id = save.json()["connection"]["id"]
        cfg = ctx.connections.get(conn_id)
        entry = ctx.model_registry.get(conn_id, "priced-model")
        provider = build_provider(cfg, ctx.connections, model="priced-model", model_entry=entry)
        assert provider.config.price_input_per_1m == 0.3
        assert provider.config.price_output_per_1m == 0.9
        assert provider.config.price_source == "provider_api"


# ---------------------------------------------------------------------------
# 4. Обратная совместимость models.json и нормализация метаданных
# ---------------------------------------------------------------------------

class TestCompatibility:
    def test_old_models_json_without_new_fields_loads(self, tmp_path):
        path = tmp_path / "models.json"
        path.write_text(json.dumps({
            "version": 1,
            "saved_at": "2026-12-23T00:00:00+00:00",
            "models": [{
                "connection_id": "c1",
                "model_id": "legacy-model",
                "enabled": True,
                "is_primary": True,
                "is_fallback": False,
                "roles": ["task_model"],
                "availability": "unknown",
                "added_manually": True,
                "max_cost_usd": None,
                "last_checked_at": None,
            }],
        }), encoding="utf-8")
        registry = ModelRegistry(storage_path=path)
        entry = registry.get("c1", "legacy-model")
        assert entry.model_id == "legacy-model"
        assert entry.context_window is None
        assert entry.price_input_per_1m is None
        assert entry.capabilities == []
        assert entry.metadata == {}
        public = entry.public_dict()
        assert public["context_window"] is None
        assert public["roles"] == ["task_model"]

    def test_normalize_context_price_capabilities_variants(self):
        details = normalize_model_details([
            {"id": "a", "context_length": 1000, "price_input_per_1m": 0.1,
             "price_output_per_1m": 0.2},
            {"id": "b", "context_window": 2000},
            {"id": "c", "max_context_tokens": 3000},
            {"id": "d", "top_provider": {"context_length": 4000}},
            {"id": "e", "context_length": "много"},  # не число — не выдумываем
            {"id": "f", "pricing": {"prompt": "0.000001", "completion": "0.000002"}},
            {"id": "g", "capabilities": ["chat", "tools"]},
        ])
        by_id = {item["model_id"]: item for item in details}
        assert by_id["a"]["context_window"] == 1000
        assert by_id["a"]["context_source"] == "context_length"
        assert by_id["a"]["price_input_per_1m"] == 0.1
        assert by_id["b"]["context_window"] == 2000
        assert by_id["c"]["context_window"] == 3000
        assert by_id["d"]["context_window"] == 4000
        assert by_id["d"]["context_source"] == "top_provider.context_length"
        assert by_id["e"]["context_window"] is None
        assert by_id["f"]["price_input_per_1m"] == pytest.approx(1.0)
        assert by_id["f"]["price_output_per_1m"] == pytest.approx(2.0)
        assert by_id["g"]["capabilities"] == ["chat", "tools"]

    def test_existing_connection_with_key_and_models_not_touched_by_other_save(self, tmp_path):
        """Сохранность существующих подключений и ключей (серверный сценарий)."""
        client = make_client(tmp_path)
        first = post(client, "/api/connections", {
            "name": "Mistral 1",
            "provider": "mistral",
            "base_url": "https://api.mistral.ai/v1",
            "default_model": "mistral-small-latest",
            "api_key": "EXISTING_KEY_ONE_123456",
        })
        second = post(client, "/api/connections", {
            "name": "Mistral 2",
            "provider": "mistral",
            "base_url": "https://api.mistral.ai/v1",
            "default_model": "mistral-small-latest",
            "api_key": "EXISTING_KEY_TWO_654321",
        })
        assert first.status_code == 201 and second.status_code == 201
        first_id, second_id = first.json()["id"], second.json()["id"]

        saved = post(client, "/api/connections/save", {
            "base_url": "https://api.mistral.ai/v1",
            "api_key": FAKE_KEY,
            "models": [{"model_id": "mistral-large-latest"}],
        })
        assert saved.status_code == 200, saved.text
        store = FileSecretStore(tmp_path / ".gepa_studio" / "secrets.json")
        assert store.get_secret(first_id) == "EXISTING_KEY_ONE_123456"
        assert store.get_secret(second_id) == "EXISTING_KEY_TWO_654321"
        items = client.get("/api/connections").json()["connections"]
        assert {first_id, second_id} <= {item["id"] for item in items}
