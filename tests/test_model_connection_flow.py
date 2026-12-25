"""Полный пользовательский путь подключения моделей (owner, сервер).

Проверяется через HTTP API с подменённым сетевым транспортом (httpx.MockTransport
внутри существующего адаптера) — без реальной сети и без трат:

- каталог провайдеров отдаёт данные автозаполнения (Base URL, auth, модель, цены);
- «Проверить подключение» и «Получить модели» — реальные запросы GET /models
  через существующую фабрику build_provider (гейт облачного режима, ключ из
  SecretStore, лимиты/бюджеты, без утечки ключа в ответ);
- неподдерживаемые адаптеры (GigaChat/YandexGPT), демо-подключения, отсутствие
  ключа и закрытый гейт обозначаются точно, без имитации успеха;
- модельная генерация промпта (generator="provider"): выбор пары
  (connection_id, model_id), неизвестная цена → блокировка, объявленная цена
  выше нуля → подтверждение плана (confirm_hash), ошибка провайдера → 502;
  результат сохраняется как версия source="model";
- PRO-запуск по сгенерированной версии с подменённым транспортом;
- favicon-ресурсы публичны без входа, остальные закрытые пути не ослаблены.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from gepa_studio.app import create_app
from gepa_studio.app.auth import AuthConfig, hash_password
from gepa_studio.secrets import FileSecretStore

PORT = 8765
FAKE_KEY = "FAKE_SECRET_KEY_MODEL_FLOW_123456"
READY_REQUEST = (
    "Напиши продающий пост для Telegram-канала о новых курсах. "
    "Цель: записать людей на вебинар. Аудитория: владельцы малого бизнеса. "
    "Формат: пост до 800 символов. Язык: русский. "
    "Критерии: есть призыв к действию, простые предложения. "
    "Ограничения: без обещаний дохода."
)
PROMPT_ANSWER = json.dumps({
    "prompt_text": "Сгенерированный моделью промпт для поста про курсы.",
    "parts": [{
        "artifact_kind": "text_prompt",
        "title": "Промпт",
        "text": "Сгенерированный моделью промпт для поста про курсы.",
    }],
    "warnings": [],
}, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Mock transport (OpenAI-compatible: /models и /chat/completions)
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


def models_listing(ids: list[str]) -> httpx.Response:
    return httpx.Response(200, json={
        "object": "list",
        "data": [
            {"id": model_id, "object": "model", "created": 0, "owned_by": "test"}
            for model_id in ids
        ],
    })


def make_handler(*, models=("gpt-4o-mini", "gpt-4o"), models_status=200,
                 chat_content=PROMPT_ANSWER, chat_status=200, calls=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append({"method": request.method, "path": request.url.path,
                          "body": request.read().decode("utf-8", "ignore")})
        if request.url.path.endswith("/models"):
            if models_status != 200:
                return httpx.Response(models_status, json={"error": {"message": "denied"}})
            return models_listing(list(models))
        if request.url.path.endswith("/chat/completions"):
            if chat_status != 200:
                return httpx.Response(chat_status, json={"error": {"message": "boom"}})
            return chat_completion(chat_content)
        return httpx.Response(404, json={"error": {"message": "not found"}})
    return handler


def make_app(
    tmp_path: Path,
    *,
    allow_live: bool = True,
    handler=None,
    auth_config=None,
):
    data_dir = tmp_path / ".gepa_studio"
    transport_handler = handler or make_handler()
    app = create_app(
        data_dir=data_dir,
        demo_mode=False,
        port=PORT,
        secret_store=FileSecretStore(data_dir / "secrets.json"),
        allow_live=allow_live,
        provider_transport_factory=lambda: httpx.MockTransport(transport_handler),
        auth_config=auth_config,
    )
    return TestClient(app, base_url=f"http://127.0.0.1:{PORT}")


def sec():
    return {
        "X-Studio-Request": "1",
        "Origin": f"http://127.0.0.1:{PORT}",
        "Content-Type": "application/json",
    }


def post(client, url, body=None):
    return client.post(url, json=body, headers=sec())


def make_ready_task(client) -> str:
    response = post(client, "/api/tasks", {"raw_request": READY_REQUEST})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["status"] == "ready"
    return data["task_id"]


def create_openai_connection(client, *, price_in=None, price_out=None,
                             provider="openai", default_model="gpt-4o-mini",
                             api_key=FAKE_KEY, max_calls=None,
                             max_retries=None,
                             base_url="https://api.example.invalid/v1"):
    body = {
        "name": "Тестовое подключение",
        "provider": provider,
        "base_url": base_url,
        "default_model": default_model,
        "api_key": api_key,
    }
    if price_in is not None:
        body["price_input_per_1m"] = price_in
    if price_out is not None:
        body["price_output_per_1m"] = price_out
    if max_calls is not None:
        body["max_calls"] = max_calls
    if max_retries is not None:
        body["max_retries"] = max_retries
    response = post(client, "/api/connections", body)
    assert response.status_code == 201, response.text
    return response.json()["id"]


# ---------------------------------------------------------------------------
# 1. Каталог провайдеров: данные для автозаполнения
# ---------------------------------------------------------------------------

class TestProviderCatalogAutofill:
    def test_catalog_contains_autofill_metadata(self, tmp_path):
        client = make_app(tmp_path)
        data = client.get("/api/providers").json()
        by_name = {item["name"]: item for item in data["providers"]}

        openai = by_name["openai"]
        assert openai["base_url"] == "https://api.openai.com/v1"
        assert openai["default_model"] == "gpt-4o-mini"
        assert openai["auth_type"] == "bearer"
        assert openai["adapter_supported"] is True
        assert openai["price_state"] == "declared"
        assert openai["price_input_per_1m"] == 0.15
        assert openai["price_output_per_1m"] == 0.60

        anthropic = by_name["anthropic"]
        assert anthropic["auth_type"] == "x-api-key"
        assert anthropic["default_headers"] == {"anthropic-version": "2023-06-01"}
        assert anthropic["adapter_supported"] is True

        for unsupported in ("gigachat", "yandexgpt"):
            item = by_name[unsupported]
            assert item["adapter_supported"] is False
            assert item["base_url"] == ""
            assert "адаптер не реализован" in item["notes"].lower()

        assert FAKE_KEY not in json.dumps(data)


# ---------------------------------------------------------------------------
# 2. «Проверить подключение» и «Получить модели»
# ---------------------------------------------------------------------------

class TestLiveConnectionActions:
    def test_gate_closed_blocks_without_network(self, tmp_path):
        calls: list = []
        handler = make_handler(calls=calls)
        client = make_app(tmp_path, allow_live=False, handler=handler)
        conn_id = create_openai_connection(client)
        check = post(client, f"/api/connections/{conn_id}/check")
        assert check.status_code == 400
        assert "Живые вызовы отключены" in check.json()["detail"]
        fetch = post(client, f"/api/connections/{conn_id}/fetch-models")
        assert fetch.status_code == 400
        assert "Живые вызовы отключены" in fetch.json()["detail"]
        assert calls == []  # zero network requests

    def test_missing_key_rejected_before_any_request(self, tmp_path):
        calls: list = []
        client = make_app(tmp_path, handler=make_handler(calls=calls))
        conn_id = create_openai_connection(client, api_key=None)
        response = post(client, f"/api/connections/{conn_id}/check")
        assert response.status_code == 400
        assert "ключ" in response.json()["detail"].lower()
        assert calls == []

    def test_unsupported_adapter_rejected(self, tmp_path):
        client = make_app(tmp_path)
        conn_id = create_openai_connection(
            client, provider="gigachat", base_url="https://gigachat.invalid/v1",
            default_model="GigaChat-2",
        )
        response = post(client, f"/api/connections/{conn_id}/check")
        assert response.status_code == 400
        assert "адаптер не реализован" in response.json()["detail"].lower()

    def test_demo_connection_rejected(self, tmp_path):
        client = make_app(tmp_path)
        response = post(client, "/api/connections/demo-task/check")
        assert response.status_code == 400
        assert "демо" in response.json()["detail"].lower()

    def test_unknown_connection_404(self, tmp_path):
        client = make_app(tmp_path)
        assert post(client, "/api/connections/ghost/check").status_code == 404

    def test_check_and_fetch_succeed_with_unknown_price(self, tmp_path):
        calls: list = []
        client = make_app(tmp_path, handler=make_handler(calls=calls))
        conn_id = create_openai_connection(client)  # цены не заданы (unknown)

        check = post(client, f"/api/connections/{conn_id}/check")
        assert check.status_code == 200, check.text
        data = check.json()
        assert data["ok"] is True
        assert data["models_count"] == 2
        assert set(data["sample"]) == {"gpt-4o-mini", "gpt-4o"}
        assert FAKE_KEY not in check.text

        fetch = post(client, f"/api/connections/{conn_id}/fetch-models")
        assert fetch.status_code == 200, fetch.text
        payload = fetch.json()
        assert payload["models"] == ["gpt-4o", "gpt-4o-mini"]
        assert payload["count"] == 2
        assert FAKE_KEY not in fetch.text
        assert len(calls) == 2  # ровно два запроса GET /models

    def test_check_failure_is_honest(self, tmp_path):
        client = make_app(
            tmp_path, handler=make_handler(models_status=401),
        )
        conn_id = create_openai_connection(client)
        check = post(client, f"/api/connections/{conn_id}/check")
        assert check.status_code == 200
        data = check.json()
        assert data["ok"] is False
        assert "авторизац" in data["detail"].lower()
        assert FAKE_KEY not in check.text

        fetch = post(client, f"/api/connections/{conn_id}/fetch-models")
        assert fetch.status_code == 502
        assert "авторизац" in fetch.json()["detail"].lower()
        assert FAKE_KEY not in fetch.text

    def test_connection_call_limit_blocks_metadata_request(self, tmp_path):
        calls: list = []
        client = make_app(tmp_path, handler=make_handler(calls=calls))
        conn_id = create_openai_connection(client, max_calls=0)
        response = post(client, f"/api/connections/{conn_id}/check")
        assert response.status_code == 400
        assert "бюджет" in response.json()["detail"].lower()
        assert calls == []


# ---------------------------------------------------------------------------
# 3. Модельная генерация промпта (generator="provider")
# ---------------------------------------------------------------------------

class TestProviderPromptGeneration:
    def test_gate_closed_400(self, tmp_path):
        client = make_app(tmp_path, allow_live=False)
        task_id = make_ready_task(client)
        conn_id = create_openai_connection(client)
        response = post(client, f"/api/tasks/{task_id}/prompt", {
            "generator": "provider",
            "selection": {"connection_id": conn_id, "model_id": "gpt-4o-mini"},
        })
        assert response.status_code == 400
        assert "Живые вызовы отключены" in response.json()["detail"]

    def test_selection_required(self, tmp_path):
        client = make_app(tmp_path)
        task_id = make_ready_task(client)
        response = post(client, f"/api/tasks/{task_id}/prompt", {
            "generator": "provider",
        })
        assert response.status_code == 400
        assert "модель" in response.json()["detail"].lower()

    def test_unknown_price_blocked(self, tmp_path):
        calls: list = []
        client = make_app(tmp_path, handler=make_handler(calls=calls))
        conn_id = create_openai_connection(client)  # цены не заданы
        post(client, f"/api/connections/{conn_id}/models", {"model_id": "gpt-4o-mini"})
        task_id = make_ready_task(client)
        response = post(client, f"/api/tasks/{task_id}/prompt", {
            "generator": "provider",
            "selection": {"connection_id": conn_id, "model_id": "gpt-4o-mini"},
        })
        assert response.status_code == 400
        assert "цена модели неизвестна" in response.json()["detail"]
        assert calls == []  # nothing sent, count stays 0

    def test_paid_generation_requires_confirmation_then_works(self, tmp_path):
        calls: list = []
        client = make_app(tmp_path, handler=make_handler(calls=calls))
        conn_id = create_openai_connection(client, price_in=0.15, price_out=0.60)
        post(client, f"/api/connections/{conn_id}/models", {"model_id": "gpt-4o-mini"})
        task_id = make_ready_task(client)
        body = {
            "generator": "provider",
            "quality": "fast",  # тест про подтверждение оплаты, не про 2 прохода
            "selection": {"connection_id": conn_id, "model_id": "gpt-4o-mini"},
            "allow_not_ready": False,
        }
        first = post(client, f"/api/tasks/{task_id}/prompt", body)
        assert first.status_code == 403, first.text
        planned = first.json()["planned"]
        assert planned["hash"]
        assert planned["roles"][0]["role"] == "prompt_generator"
        assert planned["roles"][0]["price_state"] == "declared"
        assert FAKE_KEY not in first.text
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
        prompt = done.json()
        assert prompt["prompt_text"] == "Сгенерированный моделью промпт для поста про курсы."
        assert str(prompt["generation_method"]).startswith("provider:")
        assert prompt["version_id"]
        assert prompt["version_number"] >= 1
        assert FAKE_KEY not in done.text
        assert len(calls) == 1
        assert calls[0]["path"].endswith("/chat/completions")

        versions = client.get(f"/api/tasks/{task_id}/versions").json()["versions"]
        model_versions = [v for v in versions if v["source"] == "model"]
        assert len(model_versions) == 1
        assert model_versions[0]["version_id"] == prompt["version_id"]

    def test_provider_error_returns_502_without_secret(self, tmp_path):
        client = make_app(tmp_path, handler=make_handler(chat_status=500))
        # max_retries=0: проверяем именно ошибку провайдера 5xx (502), не
        # подменяя её отказом политики UNKNOWN при повторе после sent-провала.
        conn_id = create_openai_connection(
            client, price_in=0.15, price_out=0.60, max_retries=0,
        )
        post(client, f"/api/connections/{conn_id}/models", {"model_id": "gpt-4o-mini"})
        task_id = make_ready_task(client)
        body = {
            "generator": "provider",
            "selection": {"connection_id": conn_id, "model_id": "gpt-4o-mini"},
        }
        planned = post(client, f"/api/tasks/{task_id}/prompt", body).json()["planned"]
        response = post(client, f"/api/tasks/{task_id}/prompt", {
            **body, "confirm_paid": True, "confirm_hash": planned["hash"],
        })
        assert response.status_code == 502
        assert "модел" in response.json()["detail"].lower()
        assert FAKE_KEY not in response.text

    def test_invalid_json_answer_returns_502(self, tmp_path):
        client = make_app(tmp_path, handler=make_handler(chat_content="не JSON вовсе"))
        conn_id = create_openai_connection(client, price_in=0.15, price_out=0.60)
        post(client, f"/api/connections/{conn_id}/models", {"model_id": "gpt-4o-mini"})
        task_id = make_ready_task(client)
        body = {
            "generator": "provider",
            "selection": {"connection_id": conn_id, "model_id": "gpt-4o-mini"},
        }
        planned = post(client, f"/api/tasks/{task_id}/prompt", body).json()["planned"]
        response = post(client, f"/api/tasks/{task_id}/prompt", {
            **body, "confirm_paid": True, "confirm_hash": planned["hash"],
        })
        assert response.status_code == 502
        assert "JSON" in response.json()["detail"]

    def test_model_prompt_then_pro_run_with_mock_transport(self, tmp_path):
        """Full user path: provider prompt -> PRO run by that immutable version."""
        client = make_app(tmp_path, handler=make_handler())
        conn_id = create_openai_connection(client, price_in=0.15, price_out=0.60)
        post(client, f"/api/connections/{conn_id}/models", {"model_id": "gpt-4o-mini"})
        task_id = make_ready_task(client)
        sel = {"connection_id": conn_id, "model_id": "gpt-4o-mini"}

        gen_body = {"generator": "provider", "selection": sel}
        planned = post(client, f"/api/tasks/{task_id}/prompt", gen_body).json()["planned"]
        generated = post(client, f"/api/tasks/{task_id}/prompt", {
            **gen_body, "confirm_paid": True, "confirm_hash": planned["hash"],
        })
        assert generated.status_code == 200, generated.text
        version_id = generated.json()["version_id"]

        run_body = {
            "task_id": task_id,
            "mode": "PRO",
            "prompt_version_id": version_id,
            "selection": {"reflection": sel},
            "budget": {"max_metric_calls": 2},
        }
        first = post(client, "/api/runs", run_body)
        assert first.status_code == 403, first.text
        run_plan = first.json()["planned"]
        started = post(client, "/api/runs", {
            **run_body, "confirm_paid": True, "confirm_hash": run_plan["hash"],
        })
        assert started.status_code == 202, started.text
        run_id = started.json()["run_id"]
        import time
        deadline = time.monotonic() + 60
        final = {}
        while time.monotonic() < deadline:
            response = client.get(f"/api/runs/{run_id}")
            final = response.json()
            if final["status"] not in ("queued", "running"):
                break
            time.sleep(0.05)
        assert final["status"] in ("completed", "stopped_by_budget"), final
        assert final["prompt_version_id"] == version_id
        assert final["seed_prompt_text"] == "Сгенерированный моделью промпт для поста про курсы."


# ---------------------------------------------------------------------------
# 4. Favicon: публичные иконки, остальное закрыто
# ---------------------------------------------------------------------------

class TestFaviconPublicAccess:
    def _auth_client(self, tmp_path):
        auth = AuthConfig(
            username="owner",
            password_hash=hash_password("owner-test-password", iterations=1000),
            session_secret=b"test-session-secret-0123456789abcdef",
        )
        return make_app(tmp_path, allow_live=False, auth_config=auth)

    def test_icon_files_exist_and_valid(self):
        static = Path(__file__).resolve().parent.parent / "src" / "gepa_studio" / "app" / "static"
        svg = (static / "favicon.svg").read_text(encoding="utf-8")
        assert "<svg" in svg and "viewBox" in svg
        assert "#8b5cf6" in svg and "#5b21b6" in svg  # colors from styles.css
        ico_path = static / "favicon.ico"
        assert ico_path.is_file() and ico_path.stat().st_size > 100
        # ICO contains 16/32/48 entries
        raw = ico_path.read_bytes()
        assert raw[:4] == b"\x00\x00\x01\x00"
        count = int.from_bytes(raw[4:6], "little")
        sizes = set()
        for index in range(count):
            offset = 6 + index * 16
            width = raw[offset] or 256
            sizes.add(width)
        assert {16, 32, 48} <= sizes
        png = static / "apple-touch-icon.png"
        assert png.is_file()
        png_bytes = png.read_bytes()
        assert png_bytes[:8] == b"\x89PNG\r\n\x1a\n"
        # IHDR width/height = 180
        width = int.from_bytes(png_bytes[16:20], "big")
        height = int.from_bytes(png_bytes[20:24], "big")
        assert (width, height) == (180, 180)

    def test_icons_public_without_login_and_correct_content_types(self, tmp_path):
        client = self._auth_client(tmp_path)
        expectations = {
            "/favicon.ico": "image/x-icon",
            "/favicon.svg": "image/svg+xml",
            "/apple-touch-icon.png": "image/png",
        }
        for path, media in expectations.items():
            response = client.get(path)
            assert response.status_code == 200, path
            assert response.headers["content-type"].startswith(media)
            assert "max-age" in response.headers.get("cache-control", "")
            assert len(response.content) > 20

    def test_rest_remains_closed(self, tmp_path):
        client = self._auth_client(tmp_path)
        for path in ("/", "/app.js", "/styles.css", "/static/favicon.svg",
                     "/api/state", "/api/tasks"):
            response = client.get(path, follow_redirects=False)
            assert response.status_code in (302, 401), path
        assert client.get("/login").status_code == 200

    def test_markup_links_icons_with_cache_busting(self, tmp_path):
        client = self._auth_client(tmp_path)
        login_html = client.get("/login").text
        for needle in ('/favicon.ico', '/favicon.svg', '/apple-touch-icon.png'):
            assert needle in login_html
        # index.html (static file) links the same icons
        static = Path(__file__).resolve().parent.parent / "src" / "gepa_studio" / "app" / "static"
        index_html = (static / "index.html").read_text(encoding="utf-8")
        for needle in ('/favicon.ico?v=1', '/favicon.svg?v=1', '/apple-touch-icon.png?v=1'):
            assert needle in index_html
        assert 'rel="icon"' in index_html
        assert 'rel="apple-touch-icon"' in index_html
