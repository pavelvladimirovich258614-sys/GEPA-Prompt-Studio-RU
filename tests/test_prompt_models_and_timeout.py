"""Backend: таймаут генератора промпта, коды ошибок, чатовые модели.

Сессия models-timeout-fix (B1). Проверки идут через HTTP API с подменённым
сетевым транспортом (httpx.MockTransport внутри существующего адаптера) —
без реальной сети и без платных вызовов; tests/conftest.py блокирует сеть.

Покрытие:
1) фабрика/биндинги: timeout_override доходит до бюджета подключения
   (180 при 60, 300 при 300), а роут генерации промпта ставит max_calls=2
   на pro и 1 на fast/improve;
2) UnknownCostError при ЗАЯВЛЕННОЙ цене → 400 code=PROVIDER_TIMEOUT_RETRY_BLOCKED
   с честным русским текстом (таймаут/«Быстро»), реальными ценами и без
   утечки текста исключения; модель без цены → UNKNOWN_MODEL_PRICE;
   политика unknown_cost_policy="block" остаётся дефолтной;
3) фильтр is_chat_model_details: явный флаг completion_chat решает, fallback
   по model_id исключает embed/ocr/tts/transcribe/fim/... (оба формата);
4) POST /api/prompt-model-choices: только чатовые live-модели + записи
   реестра, реестр не растёт, is_primary/roles не меняются, сбой /v1/models →
   200 stale=true + registry + warning без секретов, без авторизации — 401;
5) _ensure_prompt_model_registered: регистрирует ровно одну выбранную
   чатовую модель с реальными метаданными, не трогает primary/роли/цены,
   произвольную строку и нечатовую модель не регистрирует, сохраняет на диск.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from gepa_studio.app import create_app
from gepa_studio.app.auth import AuthConfig, hash_password
from gepa_studio.app.chat_models import (
    PROMPT_CHAT_MODELS_TTL_SECONDS,
    _ensure_prompt_model_registered,
    is_chat_model_details,
)
from gepa_studio.connections import ConnectionConfig, ConnectionStore
from gepa_studio.factory import build_provider
from gepa_studio.models import ModelRegistry
from gepa_studio.secrets import FileSecretStore
from gepa_studio.types import BudgetConfig, UnknownCostError

PORT = 8765
FAKE_KEY = "FAKE_SECRET_TIMEOUT_FIX_123456"
SECRET_PROVIDER_BODY = "SECRET_PROVIDER_BODY_MARKER_777"

READY_REQUEST = (
    "Напиши продающий пост для Telegram-канала о новых курсах. "
    "Цель: записать людей на вебинар. Аудитория: владельцы малого бизнеса. "
    "Формат: пост до 800 символов. Язык: русский. "
    "Критерии: есть призыв к действию, простые предложения. "
    "Ограничения: без обещаний дохода."
)

PROMPT_ANSWER = json.dumps({
    "prompt_text": "Промпт: напиши продающий пост о курсах.",
    "parts": [{
        "artifact_kind": "text_prompt",
        "title": "Промпт",
        "text": "Промпт: напиши продающий пост о курсах.",
    }],
    "warnings": [],
    "assumptions": ["Аудитория — владельцы малого бизнеса"],
}, ensure_ascii=False)

CHAT_MODEL_PAYLOAD = [
    {
        "id": "deepseek-v4-1-flash-1017",
        "capabilities": {"completion_chat": True, "completion_fim": False},
        "max_model_len": 1048576,
    },
    {
        "id": "mistral-5-flash",
        "capabilities": {"completion_chat": True, "completion_fim": False},
        "max_model_len": 1048576,
    },
    {
        "id": "mistral-5-nano",
        "capabilities": {"completion_chat": True, "completion_fim": False},
        "max_model_len": 1048576,
    },
    {
        "id": "mistral-embed",
        "capabilities": {"completion_chat": False, "completion_fim": False},
        "max_model_len": 8192,
    },
    {
        "id": "mistral-ocr-4",
        "capabilities": {"completion_chat": False, "completion_fim": False},
        "max_model_len": 16384,
    },
]


# ---------------------------------------------------------------------------
# Fake transport / app helpers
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


def make_handler(
    *,
    models_status: int = 200,
    models: list | None = None,
    chat_status: int = 200,
    calls: list | None = None,
):
    payload = CHAT_MODEL_PAYLOAD if models is None else models

    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append({
                "method": request.method,
                "path": request.url.path,
                "body": request.read().decode("utf-8", "ignore"),
            })
        if request.url.path.endswith("/models"):
            if models_status != 200:
                return httpx.Response(
                    models_status,
                    json={"error": {"message": SECRET_PROVIDER_BODY}},
                )
            return httpx.Response(200, json={"object": "list", "data": payload})
        if request.url.path.endswith("/chat/completions"):
            if chat_status != 200:
                return httpx.Response(
                    chat_status,
                    json={"error": {"message": SECRET_PROVIDER_BODY}},
                )
            return chat_completion(PROMPT_ANSWER)
        return httpx.Response(404, json={"error": {"message": "not found"}})

    return handler


def sec() -> dict:
    return {
        "X-Studio-Request": "1",
        "Origin": f"http://127.0.0.1:{PORT}",
        "Content-Type": "application/json",
    }


def post(client, url, body=None):
    return client.post(url, json=body, headers=sec())


def patch(client, url, body=None):
    return client.patch(url, json=body, headers=sec())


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
    client = TestClient(app, base_url=f"http://127.0.0.1:{PORT}")
    return client, app


def create_connection(
    client,
    *,
    api_key: str = FAKE_KEY,
    timeout_seconds: float | None = 60.0,
    max_retries: int | None = None,
) -> str:
    body: dict = {
        "name": "Тестовое подключение",
        "provider": "openai",
        "base_url": "https://api.example.invalid/v1",
        "default_model": "gpt-4o-mini",
        "api_key": api_key,
    }
    if timeout_seconds is not None:
        body["timeout_seconds"] = timeout_seconds
    if max_retries is not None:
        body["max_retries"] = max_retries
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


def make_ready_task(client) -> str:
    response = post(client, "/api/tasks", {"raw_request": READY_REQUEST})
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "ready"
    return response.json()["task_id"]


def confirm_and_generate(client, task_id: str, body: dict):
    first = post(client, f"/api/tasks/{task_id}/prompt", body)
    assert first.status_code == 403, first.text
    planned = first.json()["planned"]
    done = post(client, f"/api/tasks/{task_id}/prompt", {
        **body, "confirm_paid": True, "confirm_hash": planned["hash"],
    })
    assert done.status_code == 200, done.text
    return done.json()


# ---------------------------------------------------------------------------
# 1. Фабрика и таймаут генератора промпта
# ---------------------------------------------------------------------------

class TestTimeoutOverride:
    def _store_with_connection(self, tmp_path: Path, timeout_seconds: float):
        store = ConnectionStore(
            root=tmp_path,
            secret_store=FileSecretStore(tmp_path / ".gepa_studio" / "secrets.json"),
        )
        cfg = store.create(ConnectionConfig(
            id="",
            name="Мой API",
            provider="custom",
            base_url="https://api.example.com/v1",
            default_model="example-model",
            price_input_per_1m=1.0,
            price_output_per_1m=2.0,
            timeout_seconds=timeout_seconds,
        ), api_key="k-timeout")
        return store, store.get(cfg.id)

    def test_build_provider_timeout_override_wins(self, tmp_path):
        store, cfg = self._store_with_connection(tmp_path, 60.0)
        provider = build_provider(cfg, store, timeout_override=180.0)
        assert provider.budget.timeout_seconds == 180.0
        default_provider = build_provider(cfg, store)
        assert default_provider.budget.timeout_seconds == 60.0

    def test_build_provider_timeout_override_above_connection_value(self, tmp_path):
        store, cfg = self._store_with_connection(tmp_path, 300.0)
        provider = build_provider(cfg, store, timeout_override=max(300.0, 180.0))
        assert provider.budget.timeout_seconds == 300.0

    def _spy_build_provider(self, monkeypatch):
        import gepa_studio.factory as factory_mod

        real = factory_mod.build_provider
        calls: list[dict] = []

        def spy(cfg, store, **kwargs):
            calls.append({
                "timeout_override": kwargs.get("timeout_override"),
                "max_calls": getattr(
                    getattr(kwargs.get("tracker"), "budget", None), "max_calls", None
                ),
                "model": kwargs.get("model"),
            })
            return real(cfg, store, **kwargs)

        monkeypatch.setattr(factory_mod, "build_provider", spy)
        return calls

    def test_route_passes_180_timeout_and_two_calls_on_pro(self, tmp_path, monkeypatch):
        client, _app = make_app(tmp_path)
        conn_id = create_connection(client, timeout_seconds=60.0)
        add_model(client, conn_id, price_in=0.15, price_out=0.60)
        task_id = make_ready_task(client)
        calls = self._spy_build_provider(monkeypatch)

        body = {
            "generator": "provider",
            "quality": "pro",
            "selection": {"connection_id": conn_id, "model_id": "gpt-4o-mini"},
        }
        prompt = confirm_and_generate(client, task_id, body)
        assert prompt["passes_executed"] == 2
        gen_calls = [c for c in calls if c["model"] == "gpt-4o-mini"]
        assert gen_calls, calls
        assert gen_calls[-1]["timeout_override"] == 180.0
        assert gen_calls[-1]["max_calls"] == 2

    def test_route_keeps_300_timeout_when_connection_is_slower(self, tmp_path, monkeypatch):
        client, _app = make_app(tmp_path)
        conn_id = create_connection(client, timeout_seconds=300.0)
        add_model(client, conn_id, price_in=0.15, price_out=0.60)
        task_id = make_ready_task(client)
        calls = self._spy_build_provider(monkeypatch)

        body = {
            "generator": "provider",
            "quality": "fast",
            "selection": {"connection_id": conn_id, "model_id": "gpt-4o-mini"},
        }
        prompt = confirm_and_generate(client, task_id, body)
        assert prompt["passes_executed"] == 1
        gen_calls = [c for c in calls if c["model"] == "gpt-4o-mini"]
        assert gen_calls[-1]["timeout_override"] == 300.0
        assert gen_calls[-1]["max_calls"] == 1

    def test_route_fast_and_improve_budget_is_one_call(self, tmp_path, monkeypatch):
        client, _app = make_app(tmp_path)
        conn_id = create_connection(client, timeout_seconds=60.0)
        add_model(client, conn_id, price_in=0.15, price_out=0.60)
        task_id = make_ready_task(client)
        calls = self._spy_build_provider(monkeypatch)

        # fast: 1 проход
        body_fast = {
            "generator": "provider",
            "quality": "fast",
            "selection": {"connection_id": conn_id, "model_id": "gpt-4o-mini"},
        }
        confirm_and_generate(client, task_id, body_fast)
        gen_calls = [c for c in calls if c["model"] == "gpt-4o-mini"]
        assert gen_calls[-1]["max_calls"] == 1
        assert gen_calls[-1]["timeout_override"] == 180.0

        # improve (quality=pro игнорируется — всегда один проход)
        calls.clear()
        body_improve = {
            "generator": "provider",
            "quality": "pro",
            "improve": True,
            "base_prompt_text": "Старый промпт: короткий и общий.",
            "selection": {"connection_id": conn_id, "model_id": "gpt-4o-mini"},
        }
        confirm_and_generate(client, task_id, body_improve)
        gen_calls = [c for c in calls if c["model"] == "gpt-4o-mini"]
        assert gen_calls[-1]["max_calls"] == 1
        assert gen_calls[-1]["timeout_override"] == 180.0


# ---------------------------------------------------------------------------
# 2. Коды ошибок генерации промпта
# ---------------------------------------------------------------------------

class TestPromptErrorCodes:
    def test_declared_price_retry_blocked_gives_timeout_code(self, tmp_path):
        """Настоящий путь: 500 от провайдера → попытка ретрая → защита бюджета."""
        client, _app = make_app(
            tmp_path, handler=make_handler(chat_status=500)
        )
        conn_id = create_connection(client, timeout_seconds=60.0, max_retries=1)
        add_model(client, conn_id, price_in=0.15, price_out=0.60)
        task_id = make_ready_task(client)
        body = {
            "generator": "provider",
            "quality": "fast",
            "selection": {"connection_id": conn_id, "model_id": "gpt-4o-mini"},
        }
        first = post(client, f"/api/tasks/{task_id}/prompt", body)
        assert first.status_code == 403, first.text
        planned = first.json()["planned"]
        response = post(client, f"/api/tasks/{task_id}/prompt", {
            **body, "confirm_paid": True, "confirm_hash": planned["hash"],
        })
        assert response.status_code == 400, response.text
        data = response.json()
        assert data["code"] == "PROVIDER_TIMEOUT_RETRY_BLOCKED"
        assert data["model_id"] == "gpt-4o-mini"
        assert data["connection_id"] == conn_id
        assert data["pass_number"] == 1
        detail = data["detail"]
        assert "таймаут" in detail
        assert "Быстро" in detail
        assert "$0.15/$0.6" in detail
        assert "укажите заявленную цену" not in detail
        assert "политикой неизвестной стоимости: укажите" not in detail
        assert "unknown_cost_policy" not in detail
        assert SECRET_PROVIDER_BODY not in json.dumps(data, ensure_ascii=False)
        assert FAKE_KEY not in json.dumps(data, ensure_ascii=False)

    def test_second_pass_blocked_after_unknown_usage(self, tmp_path):
        """Проход 1 без usage → стоимость неизвестна → проход 2 блокируется."""
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/chat/completions"):
                return httpx.Response(200, json={
                    "id": "chatcmpl-mock",
                    "object": "chat.completion",
                    "created": 0,
                    "model": "gpt-4o-mini",
                    "choices": [{
                        "index": 0,
                        "message": {"role": "assistant", "content": PROMPT_ANSWER},
                        "finish_reason": "stop",
                    }],
                    # usage НЕ передан — стоимость прохода 1 честно неизвестна
                })
            return httpx.Response(404, json={"error": {"message": "not found"}})

        client, _app = make_app(tmp_path, handler=handler)
        conn_id = create_connection(client)
        add_model(client, conn_id, price_in=0.15, price_out=0.60)
        task_id = make_ready_task(client)
        body = {
            "generator": "provider",
            "quality": "pro",
            "selection": {"connection_id": conn_id, "model_id": "gpt-4o-mini"},
        }
        first = post(client, f"/api/tasks/{task_id}/prompt", body)
        planned = first.json()["planned"]
        response = post(client, f"/api/tasks/{task_id}/prompt", {
            **body, "confirm_paid": True, "confirm_hash": planned["hash"],
        })
        assert response.status_code == 400, response.text
        data = response.json()
        assert data["code"] == "PROVIDER_TIMEOUT_RETRY_BLOCKED"
        assert data["pass_number"] == 2
        assert "на проходе 2" in data["detail"]
        assert "$0.15/$0.6" in data["detail"]
        assert "Быстро" in data["detail"]

    def test_exception_text_never_leaks(self, tmp_path, monkeypatch):
        client, _app = make_app(tmp_path)
        conn_id = create_connection(client)
        add_model(client, conn_id, price_in=0.15, price_out=0.60)
        task_id = make_ready_task(client)

        def boom(self, *args, **kwargs):
            raise UnknownCostError(
                "A previous attempt was sent SECRET_MARKER_XYZ but its billing is unknown"
            )

        monkeypatch.setattr(
            "gepa_studio.prompt_gen.PromptGenerator.generate", boom
        )
        body = {
            "generator": "provider",
            "quality": "fast",
            "selection": {"connection_id": conn_id, "model_id": "gpt-4o-mini"},
        }
        first = post(client, f"/api/tasks/{task_id}/prompt", body)
        planned = first.json()["planned"]
        response = post(client, f"/api/tasks/{task_id}/prompt", {
            **body, "confirm_paid": True, "confirm_hash": planned["hash"],
        })
        assert response.status_code == 400, response.text
        data = response.json()
        assert data["code"] == "PROVIDER_TIMEOUT_RETRY_BLOCKED"
        assert "SECRET_MARKER_XYZ" not in json.dumps(data, ensure_ascii=False)
        assert "таймаут" in data["detail"]
        assert "Быстро" in data["detail"]
        # Один запланированный проход, завершённых успешных вызовов 0 → проход 1.
        assert data["pass_number"] == 1

    def test_model_without_price_still_unknown_model_price(self, tmp_path):
        calls: list = []
        client, _app = make_app(tmp_path, handler=make_handler(calls=calls))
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
        assert FAKE_KEY not in json.dumps(data, ensure_ascii=False)
        assert calls == []  # ничего не отправлено

    def test_unknown_cost_policy_block_is_the_default(self, tmp_path):
        assert BudgetConfig().unknown_cost_policy == "block"
        assert BudgetConfig(max_calls=2).unknown_cost_policy == "block"
        # В новом коде генерации политика не ослабляется: соединение с
        # дефолтами и трекер роута дают block на подключении и модели.
        client, app = make_app(tmp_path)
        conn_id = create_connection(client)
        ctx = app.state.context
        cfg = ctx.connections.get(conn_id)
        entry = ctx.model_registry.add_model(conn_id, "gpt-4o-mini")
        from gepa_studio.pricing import CostTracker

        tracker = CostTracker(budget=BudgetConfig(max_calls=2))
        provider = build_provider(cfg, ctx.connections, tracker=tracker,
                                  model="gpt-4o-mini", model_entry=entry)
        policies = {b.unknown_cost_policy for b in tracker._all_budgets()}
        assert policies == {"block"}
        assert provider.budget.unknown_cost_policy == "block"
        assert provider.budget.timeout_seconds == 60.0

    def test_budget_exceeded_gives_safe_code(self, tmp_path, monkeypatch):
        client, _app = make_app(tmp_path)
        conn_id = create_connection(client)
        add_model(client, conn_id, price_in=0.15, price_out=0.60)
        task_id = make_ready_task(client)
        from gepa_studio.types import BudgetExceededError

        def boom(self, *args, **kwargs):
            raise BudgetExceededError("Projected spend SECRET_NUMBER exceeds max_cost_usd")

        monkeypatch.setattr(
            "gepa_studio.prompt_gen.PromptGenerator.generate", boom
        )
        body = {
            "generator": "provider",
            "quality": "fast",
            "selection": {"connection_id": conn_id, "model_id": "gpt-4o-mini"},
        }
        first = post(client, f"/api/tasks/{task_id}/prompt", body)
        planned = first.json()["planned"]
        response = post(client, f"/api/tasks/{task_id}/prompt", {
            **body, "confirm_paid": True, "confirm_hash": planned["hash"],
        })
        assert response.status_code == 400, response.text
        data = response.json()
        assert data["code"] == "BUDGET_LIMIT_EXCEEDED"
        assert data["model_id"] == "gpt-4o-mini"
        assert data["connection_id"] == conn_id
        assert "SECRET_NUMBER" not in json.dumps(data, ensure_ascii=False)
        assert "лимит" in data["detail"].lower()


# ---------------------------------------------------------------------------
# 3. Фильтр чатовых моделей
# ---------------------------------------------------------------------------

CHAT_MODEL_IDS = [
    "deepseek-v4-1-flash-1017",
    "mistral-5-flash",
    "mistral-5-0-flash",
    "mistral-5-nano",
    "mistral-5-0-nano",
    "ministral-8b-latest",
    "mistral-large-4",
    "zai-glm-5-3-flash",
    "zai-glm-5-4",
    "magistral-medium-latest",
    "gpt-4o-mini",
]

NON_CHAT_MODEL_IDS = [
    "mistral-embed",
    "codestral-embed",
    "codestral-embed-2505",
    "mistral-ocr-4",
    "voxtral-mini-tts-3",
    "voxtral-mini-transcribe-3-0",
    "mistral-moderation-2603",
    "mistral-code-fim-latest",
]


def detail_with_raw_flags(model_id: str, *, chat: bool, fim: bool = False) -> dict:
    """Формат normalize_model_details(): capabilities-список + metadata."""
    caps_list: list[str] = []
    if chat:
        caps_list.append("completion_chat")
    if fim:
        caps_list.append("completion_fim")
    return {
        "model_id": model_id,
        "capabilities": caps_list,
        "metadata": {"capabilities": {"completion_chat": chat, "completion_fim": fim}},
    }


def detail_without_flags(model_id: str) -> dict:
    return {"model_id": model_id, "capabilities": [], "metadata": {}}


class TestIsChatModelDetails:
    @pytest.mark.parametrize("model_id", CHAT_MODEL_IDS)
    def test_chat_ids_without_flags(self, model_id):
        assert is_chat_model_details(detail_without_flags(model_id)) is True

    @pytest.mark.parametrize("model_id", NON_CHAT_MODEL_IDS)
    def test_non_chat_ids_without_flags(self, model_id):
        assert is_chat_model_details(detail_without_flags(model_id)) is False

    @pytest.mark.parametrize("model_id", CHAT_MODEL_IDS)
    def test_chat_id_with_explicit_true_flag(self, model_id):
        detail = detail_with_raw_flags(model_id, chat=True)
        assert is_chat_model_details(detail) is True

    @pytest.mark.parametrize("model_id", NON_CHAT_MODEL_IDS)
    def test_non_chat_id_with_explicit_false_flag(self, model_id):
        detail = detail_with_raw_flags(model_id, chat=False)
        assert is_chat_model_details(detail) is False

    def test_explicit_flag_overrides_model_id(self):
        # Явный флаг решает: даже «embed» в id не спорит с completion_chat=true.
        detail = detail_with_raw_flags("weird-embed-model", chat=True)
        assert is_chat_model_details(detail) is True
        # И наоборот: явный false у чат-подобного id.
        detail = detail_with_raw_flags("chat-like-model", chat=False)
        assert is_chat_model_details(detail) is False

    def test_raw_metadata_flag_only(self):
        # capabilities-список пуст, но в metadata есть булев completion_chat.
        detail = {
            "model_id": "zai-glm-5-4",
            "capabilities": [],
            "metadata": {"capabilities": {"completion_chat": True}},
        }
        assert is_chat_model_details(detail) is True
        detail_false = {
            "model_id": "mistral-5-flash",
            "capabilities": [],
            "metadata": {"capabilities": {"completion_chat": False}},
        }
        assert is_chat_model_details(detail_false) is False

    def test_completion_fim_without_chat_is_not_chat(self):
        detail = {
            "model_id": "some-code-model",
            "capabilities": ["completion_fim"],
            "metadata": {"capabilities": {"completion_fim": True}},
        }
        assert is_chat_model_details(detail) is False

    def test_empty_and_invalid_inputs(self):
        assert is_chat_model_details({}) is False
        assert is_chat_model_details(None) is False
        assert is_chat_model_details("mistral-5-flash") is False


# ---------------------------------------------------------------------------
# 4. POST /api/prompt-model-choices
# ---------------------------------------------------------------------------

class TestPromptModelChoices:
    def test_returns_chat_models_and_registry_without_writes(self, tmp_path):
        client, app = make_app(tmp_path)
        conn_id = create_connection(client)
        # Заранее зарегистрированная модель с ролью и primary.
        add_model(client, conn_id, "my-saved-model", price_in=0.15, price_out=0.60)
        patch(client, f"/api/connections/{conn_id}/models/my-saved-model",
              {"is_primary": True})
        assign = post(
            client,
            f"/api/connections/{conn_id}/models/my-saved-model/roles",
            {"role": "prompt_generator_model", "assigned": True},
        )
        assert assign.status_code == 200, assign.text

        before = client.get("/api/models").json()["models"]
        response = client.post("/api/prompt-model-choices", json={}, headers=sec())
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["stale"] is False
        assert data["warning"] is None
        assert data["count"] == len(data["choices"])
        model_ids = sorted(item["model_id"] for item in data["choices"])
        assert model_ids == sorted([
            "deepseek-v4-1-flash-1017", "mistral-5-flash", "mistral-5-nano",
            "my-saved-model",
        ])
        by_id = {item["model_id"]: item for item in data["choices"]}
        # нечатовые модели отфильтрованы
        assert "mistral-embed" not in by_id
        assert "mistral-ocr-4" not in by_id
        # реестровая запись приоритетна: primary/roles/цена из реестра
        saved = by_id["my-saved-model"]
        assert saved["is_primary"] is True
        assert saved["roles"] == ["prompt_generator_model"]
        assert saved["price_state"] == "declared"
        assert saved["price_input_per_1m"] == 0.15
        assert saved["price_output_per_1m"] == 0.60
        # live-модель без записи: не primary, без ролей, цена unknown
        flash = by_id["mistral-5-flash"]
        assert flash["connection_id"] == conn_id
        assert flash["connection_name"]
        assert flash["is_primary"] is False
        assert flash["roles"] == []
        assert flash["model_enabled"] is True
        assert flash["enabled"] is True
        assert flash["demo"] is False
        assert flash["adapter_supported"] is True
        assert flash["context_window"] == 1048576
        assert flash["price_state"] in ("declared", "unknown")
        assert FAKE_KEY not in response.text

        # реестр не вырос, primary/roles не изменились
        after = client.get("/api/models").json()["models"]
        assert len(after) == len(before)
        saved_entry = next(m for m in after if m["model_id"] == "my-saved-model")
        assert saved_entry["is_primary"] is True
        assert saved_entry["roles"] == ["prompt_generator_model"]

    def test_post_without_body_works(self, tmp_path):
        client, _app = make_app(tmp_path)
        create_connection(client)
        response = client.post("/api/prompt-model-choices", headers=sec())
        assert response.status_code == 200, response.text
        assert response.json()["count"] >= 3

    def test_refresh_query_ignores_cache(self, tmp_path):
        calls: list = []
        client, app = make_app(tmp_path, handler=make_handler(calls=calls))
        create_connection(client)
        first = client.post("/api/prompt-model-choices", json={}, headers=sec())
        assert first.status_code == 200
        models_calls = [c for c in calls if c["path"].endswith("/models")]
        assert len(models_calls) == 1
        # повторный вызов — из кэша ctx (без нового GET /v1/models)
        second = client.post("/api/prompt-model-choices", json={}, headers=sec())
        assert second.status_code == 200
        assert len([c for c in calls if c["path"].endswith("/models")]) == 1
        cache = app.state.context.prompt_chat_models_cache
        assert cache, "кэш чатовых моделей должен жить на ctx"
        assert PROMPT_CHAT_MODELS_TTL_SECONDS == 60.0
        # refresh=1 игнорирует кэш
        third = client.post("/api/prompt-model-choices?refresh=1", json={}, headers=sec())
        assert third.status_code == 200
        assert len([c for c in calls if c["path"].endswith("/models")]) == 2

    def test_live_failure_returns_stale_with_registry_models(self, tmp_path):
        client, _app = make_app(
            tmp_path, handler=make_handler(models_status=500)
        )
        conn_id = create_connection(client)
        add_model(client, conn_id, "saved-model", price_in=0.1, price_out=0.2)
        response = client.post("/api/prompt-model-choices", json={}, headers=sec())
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["stale"] is True
        assert data["warning"]
        assert "сохранённые модели" in data["warning"]
        assert [c["model_id"] for c in data["choices"]] == ["saved-model"]
        assert data["choices"][0]["is_primary"] in (True, False)
        assert data["choices"][0]["price_state"] == "declared"
        assert SECRET_PROVIDER_BODY not in response.text
        assert FAKE_KEY not in response.text

    def test_connection_without_key_is_excluded(self, tmp_path):
        client, _app = make_app(tmp_path)
        created = post(client, "/api/connections", {
            "name": "Без ключа",
            "provider": "openai",
            "base_url": "https://api.example.invalid/v1",
            "default_model": "gpt-4o-mini",
            "auth_type": "none",
        })
        assert created.status_code == 201, created.text
        response = client.post("/api/prompt-model-choices", json={}, headers=sec())
        assert response.status_code == 200, response.text
        assert response.json()["choices"] == []

    def test_requires_authentication(self, tmp_path):
        auth = AuthConfig(
            username="owner",
            password_hash=hash_password("owner-test-password", iterations=1000),
            session_secret=b"test-session-secret-0123456789abcdef",
        )
        client, _app = make_app(tmp_path, auth_config=auth)
        anonymous = client.post("/api/prompt-model-choices", json={}, headers=sec())
        assert anonymous.status_code in (401, 403), anonymous.text
        assert anonymous.status_code == 401
        login = client.post(
            "/api/auth/login",
            json={"username": "owner", "password": "owner-test-password"},
            headers={"X-Studio-Request": "1"},
        )
        assert login.status_code == 200, login.text
        allowed = client.post("/api/prompt-model-choices", json={}, headers=sec())
        assert allowed.status_code == 200, allowed.text


# ---------------------------------------------------------------------------
# 5. Ленивая регистрация выбранной модели
# ---------------------------------------------------------------------------

class TestEnsurePromptModelRegistered:
    def test_registers_only_selected_valid_chat_model(self, tmp_path):
        client, app = make_app(tmp_path)
        conn_id = create_connection(client)
        add_model(client, conn_id, "existing-model", price_in=0.1, price_out=0.2)
        patch(client, f"/api/connections/{conn_id}/models/existing-model",
              {"is_primary": True})
        ctx = app.state.context
        assign = post(
            client,
            f"/api/connections/{conn_id}/models/existing-model/roles",
            {"role": "task_model", "assigned": True},
        )
        assert assign.status_code == 200, assign.text
        before_entries = {
            m.model_id: (m.is_primary, sorted(r.value for r in m.roles),
                         m.price_input_per_1m, m.price_output_per_1m)
            for m in ctx.model_registry.list_models(conn_id)
        }

        _ensure_prompt_model_registered(
            ctx, {"connection_id": conn_id, "model_id": "mistral-5-flash"}
        )

        entry = ctx.model_registry.get(conn_id, "mistral-5-flash")
        assert entry.added_manually is False
        assert entry.context_window == 1048576
        assert entry.context_source == "max_model_len"
        assert entry.is_primary is False
        assert entry.roles == set()
        assert entry.price_input_per_1m is None
        assert entry.price_output_per_1m is None
        # существующие записи не тронуты
        after_entries = {
            m.model_id: (m.is_primary, sorted(r.value for r in m.roles),
                         m.price_input_per_1m, m.price_output_per_1m)
            for m in ctx.model_registry.list_models(conn_id)
        }
        for model_id, value in before_entries.items():
            assert after_entries[model_id] == value

        # сохранено на диск
        reloaded = ModelRegistry(storage_path=app.state.context.data_dir / "models.json")
        saved = reloaded.get(conn_id, "mistral-5-flash")
        assert saved.added_manually is False
        assert saved.context_window == 1048576

    def test_nonexistent_or_non_chat_model_is_not_registered(self, tmp_path):
        client, app = make_app(tmp_path)
        conn_id = create_connection(client)
        ctx = app.state.context

        _ensure_prompt_model_registered(
            ctx, {"connection_id": conn_id, "model_id": "unknown-nonexistent-model"}
        )
        with pytest.raises(KeyError):
            ctx.model_registry.get(conn_id, "unknown-nonexistent-model")

        _ensure_prompt_model_registered(
            ctx, {"connection_id": conn_id, "model_id": "mistral-embed"}
        )
        with pytest.raises(KeyError):
            ctx.model_registry.get(conn_id, "mistral-embed")

        # демо/битый selection — ничего не делают
        _ensure_prompt_model_registered(ctx, None)
        _ensure_prompt_model_registered(ctx, {})
        _ensure_prompt_model_registered(ctx, {"connection_id": "", "model_id": "x"})
        _ensure_prompt_model_registered(
            ctx, {"connection_id": "demo-task", "model_id": "demo-model"}
        )
        assert ctx.model_registry.list_models(conn_id) == []

    def test_existing_model_is_untouched(self, tmp_path):
        client, app = make_app(tmp_path)
        conn_id = create_connection(client)
        add_model(client, conn_id, "mistral-5-flash", price_in=0.11, price_out=0.22)
        ctx = app.state.context
        _ensure_prompt_model_registered(
            ctx, {"connection_id": conn_id, "model_id": "mistral-5-flash"}
        )
        entry = ctx.model_registry.get(conn_id, "mistral-5-flash")
        assert entry.added_manually is True  # добавлена вручную — не перезаписана
        assert entry.price_input_per_1m == 0.11
        assert entry.price_output_per_1m == 0.22

    def test_callable_injection_and_provider_failure_are_tolerated(self, tmp_path):
        client, app = make_app(tmp_path)
        conn_id = create_connection(client)
        ctx = app.state.context

        def failing(_ctx, _cfg):
            raise RuntimeError("provider list failed")

        _ensure_prompt_model_registered(
            ctx, {"connection_id": conn_id, "model_id": "mistral-5-flash"},
            fetch_chat_details_callable=failing,
        )
        assert ctx.model_registry.list_models(conn_id) == []

        def listing(_ctx, _cfg):
            return ([{
                "model_id": "mistral-5-nano",
                "context_window": 1048576,
                "context_source": "max_model_len",
                "capabilities": ["completion_chat"],
            }], False)

        _ensure_prompt_model_registered(
            ctx, {"connection_id": conn_id, "model_id": "mistral-5-nano"},
            fetch_chat_details_callable=listing,
        )
        entry = ctx.model_registry.get(conn_id, "mistral-5-nano")
        assert entry.added_manually is False
        assert entry.context_window == 1048576

    def test_generation_route_registers_selected_chat_model_lazily(self, tmp_path):
        """Выбрали live-чатовую модель из списка → роут сам её регистрирует."""
        client, app = make_app(tmp_path)
        conn_id = create_connection(client)
        ctx = app.state.context
        # Модель есть в /v1/models, но ещё НЕ в реестре; цены нет → 400
        # UNKNOWN_MODEL_PRICE, но запись уже появилась (ленивая регистрация).
        task_id = make_ready_task(client)
        body = {
            "generator": "provider",
            "selection": {"connection_id": conn_id, "model_id": "mistral-5-flash"},
        }
        response = post(client, f"/api/tasks/{task_id}/prompt", body)
        assert response.status_code == 400, response.text
        assert response.json()["code"] == "UNKNOWN_MODEL_PRICE"
        entry = ctx.model_registry.get(conn_id, "mistral-5-flash")
        assert entry.added_manually is False
        assert entry.context_window == 1048576
        # PRIMARY/роли не назначены автоматически
        assert entry.is_primary is False
        assert entry.roles == set()
