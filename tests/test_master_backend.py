"""W1 «Backend и API»: мастер-блок проверок.

Проверяется через HTTP API приложения (TestClient, внешняя сеть заблокирована
conftest, транспорт провайдера подменён — платных вызовов нет):

1) Неразрушающий PATCH цены/контекста КОНКРЕТНОЙ модели подключения
   (POST/PATCH /api/connections/{cid}/models/{mid}):
   - правка цены не-default модели не трогает ни тариф подключения, ни другие
     модели (цены, флаги, роли, контекст);
   - PATCH только контекста не трогает цену;
   - явный null сбрасывает цену в «неизвестно» (resolve_model_tariff → None,
     build_provider получает None → платный вызов блокируется политикой);
   - негативная/NaN/Inf цена и невалидный context_window → 422 с русским
     сообщением (не 400 из общего обработчика), ничего не полу-применяется;
   - обновлённые значения реально доходят до build_provider/resolve_model_tariff.

2) Роли в POST /api/connections/save:
   - текстовые 4 роли — только выбранной основной модели (primary_model_id,
     а не DOM/порядок списка);
   - vision_model/audio_model — только при подтверждённых capabilities
     конкретной модели (primary в приоритете, иначе выбранная модель);
   - «мусорные» vision/audio на текстовой модели снимаются при сохранении.

3) Настройки темы сервера (без localStorage):
   GET/PUT /api/ui/preferences, файл data_dir/ui_preferences.json, дефолт
   system, 422 на невалидную тему, выживание после «перезапуска»,
   повреждённый файл не даёт 500.

4) Каталог провайдеров GET /api/providers:
   connected / connection_id берутся из реальных подключений ConnectionStore
   (а не из env-переменных вроде GEPA_STUDIO_PROVIDER_MISTRAL_API_KEY).
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from gepa_studio.app import create_app
from gepa_studio.factory import build_provider, resolve_model_tariff
from gepa_studio.providers.openai_compatible import normalize_model_details
from gepa_studio.secrets import FileSecretStore
from gepa_studio.types import UnknownCostError

PORT = 8765
FAKE_KEY = "FAKE_SECRET_W1_MASTER_BACKEND_123456"
TEXT_ROLES = [
    "evaluator_model",
    "prompt_generator_model",
    "reflection_model",
    "task_model",
]


def make_app(tmp_path: Path, *, data_dir: Path | None = None):
    resolved = data_dir or (tmp_path / ".gepa_studio")
    resolved.mkdir(parents=True, exist_ok=True)

    def handler(request: httpx.Request) -> httpx.Response:
        # Никаких сетевых вызовов в этом блоке быть не должно.
        return httpx.Response(404, json={"error": {"message": "not found"}})

    app = create_app(
        data_dir=resolved,
        demo_mode=False,
        port=PORT,
        secret_store=FileSecretStore(resolved / "secrets.json"),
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


def post(client, url, body=None):
    return client.post(url, json=body, headers=sec())


def put(client, url, body=None):
    return client.put(url, json=body, headers=sec())


def patch(client, url, body=None):
    return client.patch(url, json=body, headers=sec())


def save_connection(client, models, *, primary_model_id=None,
                    base_url="https://custom.example.invalid/v1",
                    connection_id=None, **extra):
    body = {"base_url": base_url, "api_key": FAKE_KEY, "models": models}
    if primary_model_id is not None:
        body["primary_model_id"] = primary_model_id
    if connection_id is not None:
        body["connection_id"] = connection_id
        body.pop("api_key", None)
    body.update(extra)
    response = post(client, "/api/connections/save", body)
    assert response.status_code == 200, response.text
    return response.json()


def models_by_id(client, conn_id):
    listed = client.get(f"/api/models?connection_id={conn_id}").json()["models"]
    return {m["model_id"]: m for m in listed}


def ctx_of(client):
    return client.app.state.context


# ---------------------------------------------------------------------------
# 1. Неразрушающий per-model PATCH цены/контекста
# ---------------------------------------------------------------------------

class TestPerModelPriceAndContextPatch:
    def _two_models(self, tmp_path):
        client = make_app(tmp_path)
        data = save_connection(
            client,
            [
                {"model_id": "model-a", "context_window": 32000,
                 "price_input_per_1m": 1.0, "price_output_per_1m": 2.0},
                {"model_id": "model-b", "context_window": 8192,
                 "price_input_per_1m": 0.3, "price_output_per_1m": 0.9},
            ],
            primary_model_id="model-a",
            # Тариф ПОДКЛЮЧЕНИЯ (принадлежит его default_model = model-a).
            price_input_per_1m=10.0,
            price_output_per_1m=20.0,
            max_calls=7,
        )
        return client, data["connection"]["id"]

    def test_patch_price_of_non_default_model_is_isolated(self, tmp_path):
        client, conn_id = self._two_models(tmp_path)
        ctx = ctx_of(client)
        conn_id = conn_id
        # Дополнительные данные модели B, которые PATCH цены не должен задеть.
        limited = patch(client, f"/api/connections/{conn_id}/models/model-b",
                        {"max_cost_usd": 0.5})
        assert limited.status_code == 200, limited.text
        before_a = models_by_id(client, conn_id)["model-a"]
        before_cfg = ctx.connections.get(conn_id)

        response = patch(client, f"/api/connections/{conn_id}/models/model-b", {
            "price_input_per_1m": 0.55,
            "price_output_per_1m": 1.1,
        })
        assert response.status_code == 200, response.text
        entry = response.json()
        assert entry["price_input_per_1m"] == pytest.approx(0.55)
        assert entry["price_output_per_1m"] == pytest.approx(1.1)
        # Цена задана вручную — происхождение честное (не provider_api).
        assert entry["price_source"] == "manual"
        assert entry["price_declared_at"]
        # Остальные поля модели B не тронуты.
        assert entry["context_window"] == 8192
        assert entry["enabled"] is True
        assert entry["is_primary"] is False
        assert entry["max_cost_usd"] == 0.5

        after = models_by_id(client, conn_id)
        # Модель по умолчанию и её данные не изменились.
        assert after["model-a"] == before_a
        assert after["model-a"]["price_input_per_1m"] == pytest.approx(1.0)
        assert after["model-a"]["price_output_per_1m"] == pytest.approx(2.0)
        assert after["model-a"]["context_window"] == 32000
        assert after["model-a"]["is_primary"] is True

        # Тариф ПОДКЛЮЧЕНИЯ не перезаписан правкой цены модели.
        cfg = ctx.connections.get(conn_id)
        assert cfg.price_input_per_1m == pytest.approx(10.0)
        assert cfg.price_output_per_1m == pytest.approx(20.0)
        assert cfg.max_calls == before_cfg.max_calls == 7
        assert cfg.default_model == "model-a"

        # Новая цена реально участвует в resolve_model_tariff.
        entry_b = ctx.model_registry.get(conn_id, "model-b")
        price_in, price_out, source, declared_at = resolve_model_tariff(
            cfg, "model-b", entry_b
        )
        assert price_in == pytest.approx(0.55)
        assert price_out == pytest.approx(1.1)
        assert source == "manual"
        assert declared_at
        # А модель по умолчанию сохраняет свой тариф.
        entry_a = ctx.model_registry.get(conn_id, "model-a")
        assert resolve_model_tariff(cfg, "model-a", entry_a)[:2] == pytest.approx(
            (1.0, 2.0)
        )

    def test_patch_context_only_does_not_touch_price(self, tmp_path):
        client, conn_id = self._two_models(tmp_path)
        response = patch(client, f"/api/connections/{conn_id}/models/model-b", {
            "context_window": 16384,
            "context_source": "manual",
        })
        assert response.status_code == 200, response.text
        entry = response.json()
        assert entry["context_window"] == 16384
        assert entry["context_source"] == "manual"
        # Цена не тронута (передан только контекст).
        assert entry["price_input_per_1m"] == pytest.approx(0.3)
        assert entry["price_output_per_1m"] == pytest.approx(0.9)
        assert entry["price_source"] is None

        # Сброс контекста в null тоже не трогает цену.
        reset = patch(client, f"/api/connections/{conn_id}/models/model-b", {
            "context_window": None,
        })
        assert reset.status_code == 200, reset.text
        entry = reset.json()
        assert entry["context_window"] is None
        # Источник от старого окна не остаётся висеть.
        assert entry["context_source"] is None
        assert entry["price_input_per_1m"] == pytest.approx(0.3)
        assert entry["price_output_per_1m"] == pytest.approx(0.9)

    def test_price_reset_to_null_means_unknown_and_blocks_paid_call(self, tmp_path):
        client, conn_id = self._two_models(tmp_path)
        ctx = ctx_of(client)
        response = patch(client, f"/api/connections/{conn_id}/models/model-b", {
            "price_input_per_1m": None,
            "price_output_per_1m": None,
        })
        assert response.status_code == 200, response.text
        entry = response.json()
        assert entry["price_input_per_1m"] is None
        assert entry["price_output_per_1m"] is None
        assert entry["price_source"] is None
        assert entry["price_declared_at"] is None

        cfg = ctx.connections.get(conn_id)
        model_entry = ctx.model_registry.get(conn_id, "model-b")
        assert resolve_model_tariff(cfg, "model-b", model_entry) == (
            None, None, None, None
        )

        provider = build_provider(
            cfg, ctx.connections, model="model-b", model_entry=model_entry,
        )
        assert provider.config.price_input_per_1m is None
        assert provider.config.price_output_per_1m is None
        # Неизвестная цена = не бесплатно: политика блокирует вызов.
        with pytest.raises(UnknownCostError):
            provider.chat([{"role": "user", "content": "привет"}])

    def test_reset_default_model_price_falls_back_to_connection_tariff(self, tmp_path):
        client, conn_id = self._two_models(tmp_path)
        ctx = ctx_of(client)
        response = patch(client, f"/api/connections/{conn_id}/models/model-a", {
            "price_input_per_1m": None,
            "price_output_per_1m": None,
        })
        assert response.status_code == 200, response.text
        cfg = ctx.connections.get(conn_id)
        model_entry = ctx.model_registry.get(conn_id, "model-a")
        # Правило resolve_model_tariff сохранено: тариф подключения
        # применяется только к его default_model.
        assert resolve_model_tariff(cfg, "model-a", model_entry)[:2] == (
            pytest.approx(10.0), pytest.approx(20.0)
        )
        assert resolve_model_tariff(cfg, "model-b", ctx.model_registry.get(
            conn_id, "model-b"))[:2] == (pytest.approx(0.3), pytest.approx(0.9))

    def test_patch_price_and_context_reach_build_provider(self, tmp_path):
        client, conn_id = self._two_models(tmp_path)
        ctx = ctx_of(client)
        response = patch(client, f"/api/connections/{conn_id}/models/model-b", {
            "price_input_per_1m": 0.55,
            "price_output_per_1m": 1.1,
            "context_window": 16384,
        })
        assert response.status_code == 200, response.text
        cfg = ctx.connections.get(conn_id)
        entry = ctx.model_registry.get(conn_id, "model-b")
        provider = build_provider(
            cfg, ctx.connections, model="model-b", model_entry=entry,
        )
        assert provider.config.price_input_per_1m == pytest.approx(0.55)
        assert provider.config.price_output_per_1m == pytest.approx(1.1)
        assert provider.context_window == 16384
        # Цена модели по умолчанию не пострадала и в провайдере.
        entry_a = ctx.model_registry.get(conn_id, "model-a")
        provider_a = build_provider(
            cfg, ctx.connections, model="model-a", model_entry=entry_a,
        )
        assert provider_a.config.price_input_per_1m == pytest.approx(1.0)
        assert provider_a.context_window == 32000

    def test_invalid_price_and_context_rejected_with_422_and_nothing_applied(
        self, tmp_path
    ):
        client, conn_id = self._two_models(tmp_path)
        ctx = ctx_of(client)
        url = f"/api/connections/{conn_id}/models/model-b"
        bad_bodies = [
            ({"price_input_per_1m": -0.01}, "отрицательн"),
            ({"price_output_per_1m": -1}, "отрицательн"),
            ({"price_input_per_1m": True}, "число"),
            ({"price_input_per_1m": "0.5"}, "число"),
            ({"context_window": 0}, "нул"),
            ({"context_window": -5}, "контекст"),
            ({"context_window": 1.5}, "контекст"),
            ({"context_window": "100"}, "контекст"),
            ({"context_window": True}, "контекст"),
            ({"context_source": 123}, "строк"),
        ]
        for body, fragment in bad_bodies:
            response = patch(client, url, body)
            assert response.status_code == 422, (body, response.text)
            detail = response.json()["detail"]
            assert fragment in detail.lower(), (body, detail)

        # NaN / Infinity в сыром JSON: тоже 422, не 500 и не 400.
        for raw in (
            '{"price_input_per_1m": NaN}',
            '{"price_output_per_1m": Infinity}',
            '{"price_input_per_1m": -Infinity}',
        ):
            response = client.patch(
                url, content=raw, headers=sec(),
            )
            assert response.status_code == 422, (raw, response.text)
            assert "конечным числом" in response.json()["detail"].lower()

        # Validate-then-apply: валидное поле рядом с невалидным НЕ применилось.
        response = patch(client, url, {"enabled": False, "price_input_per_1m": -1})
        assert response.status_code == 422
        entry = ctx.model_registry.get(conn_id, "model-b")
        assert entry.enabled is True
        assert entry.price_input_per_1m == pytest.approx(0.3)
        assert entry.price_output_per_1m == pytest.approx(0.9)
        # И на диске исходное состояние.
        stored = json.loads(
            (tmp_path / ".gepa_studio" / "models.json").read_text(encoding="utf-8")
        )
        disk_entry = [m for m in stored["models"] if m["model_id"] == "model-b"][0]
        assert disk_entry["enabled"] is True
        assert disk_entry["price_input_per_1m"] == pytest.approx(0.3)

    def test_unknown_field_rejected(self, tmp_path):
        client, conn_id = self._two_models(tmp_path)
        response = patch(client, f"/api/connections/{conn_id}/models/model-b",
                         {"price_per_hour": 1})
        assert response.status_code == 400
        assert response.json()["detail"]


# ---------------------------------------------------------------------------
# 2. Роли в POST /api/connections/save — по capabilities, а не «все шесть»
# ---------------------------------------------------------------------------

class TestCapabilityHonestRoles:
    def test_text_model_without_capabilities_gets_only_text_roles(self, tmp_path):
        client = make_app(tmp_path)
        data = save_connection(
            client,
            [{"model_id": "plain-text-model"}],
            primary_model_id="plain-text-model",
        )
        assert data["primary_model_id"] == "plain-text-model"
        entry = data["models"][0]
        assert entry["is_primary"] is True
        assert sorted(entry["roles"]) == TEXT_ROLES
        assert "vision_model" not in entry["roles"]
        assert "audio_model" not in entry["roles"]

    def test_vision_model_gets_vision_role_primary_keeps_text_roles(self, tmp_path):
        client = make_app(tmp_path)
        data = save_connection(
            client,
            [
                {"model_id": "plain-primary"},
                {"model_id": "vision-model", "capabilities": ["vision",
                                                              "completion_chat"]},
            ],
            primary_model_id="plain-primary",
        )
        by_id = {m["model_id"]: m for m in data["models"]}
        assert sorted(by_id["plain-primary"]["roles"]) == TEXT_ROLES
        assert by_id["vision-model"]["roles"] == ["vision_model"]
        assert by_id["vision-model"]["is_primary"] is False
        # audio-модели с подтверждённой capability нет — роль не назначена.
        for entry in data["models"]:
            assert "audio_model" not in entry["roles"]

    def test_vision_capability_on_primary_assigns_vision_to_primary(self, tmp_path):
        client = make_app(tmp_path)
        data = save_connection(
            client,
            [
                {"model_id": "vision-primary",
                 "capabilities": ["completion_chat", "vision"]},
                {"model_id": "vision-other", "capabilities": ["vision"]},
            ],
            primary_model_id="vision-primary",
        )
        by_id = {m["model_id"]: m for m in data["models"]}
        primary = by_id["vision-primary"]
        assert sorted(primary["roles"]) == sorted(TEXT_ROLES + ["vision_model"])
        assert "audio_model" not in primary["roles"]
        # Роль vision_model не размазана по другим моделям.
        assert by_id["vision-other"]["roles"] == []

    def test_primary_model_id_from_request_is_respected(self, tmp_path):
        client = make_app(tmp_path)
        data = save_connection(
            client,
            [{"model_id": "first-in-list"}, {"model_id": "second-in-list"}],
            primary_model_id="second-in-list",
        )
        assert data["primary_model_id"] == "second-in-list"
        by_id = {m["model_id"]: m for m in data["models"]}
        assert by_id["second-in-list"]["is_primary"] is True
        assert sorted(by_id["second-in-list"]["roles"]) == TEXT_ROLES
        assert by_id["first-in-list"]["is_primary"] is False
        assert by_id["first-in-list"]["roles"] == []
        assert data["connection"]["default_model"] == "second-in-list"

    def test_capabilities_from_normalized_api_answer_gate_media_roles(self, tmp_path):
        client = make_app(tmp_path)
        details = normalize_model_details([
            {"id": "api-vision-model",
             "architecture": {"input_modalities": ["text", "image"],
                              "output_modalities": ["text"]}},
            {"id": "api-audio-model",
             "capabilities": ["chat", "audio"],
             "max_context_length": 4096},
            {"id": "api-text-model", "owned_by": "someone"},
        ])
        by_details = {item["model_id"]: item for item in details}
        assert "input:image" in by_details["api-vision-model"]["capabilities"]
        assert "audio" in by_details["api-audio-model"]["capabilities"]

        data = save_connection(
            client,
            [by_details["api-text-model"], by_details["api-vision-model"],
             by_details["api-audio-model"]],
            primary_model_id="api-text-model",
        )
        by_id = {m["model_id"]: m for m in data["models"]}
        assert sorted(by_id["api-text-model"]["roles"]) == TEXT_ROLES
        assert by_id["api-vision-model"]["roles"] == ["vision_model"]
        assert by_id["api-audio-model"]["roles"] == ["audio_model"]

    def test_junk_media_roles_removed_on_save(self, tmp_path):
        client = make_app(tmp_path)
        data = save_connection(
            client, [{"model_id": "plain-model"}],
            primary_model_id="plain-model",
        )
        ctx = ctx_of(client)
        conn_id = data["connection"]["id"]
        registry = ctx.model_registry
        from gepa_studio.types import ModelRole

        # Имитируем старое поведение: все 6 ролей на текстовой модели.
        for role in ModelRole:
            registry.assign_role(conn_id, "plain-model", role)
        assert "vision_model" in {
            r.value for r in registry.get(conn_id, "plain-model").roles
        }

        # Повторное сохранение снимает «мусорные» роли без capability.
        save_connection(
            client, [{"model_id": "plain-model"}],
            primary_model_id="plain-model", connection_id=conn_id,
        )
        entry = registry.get(conn_id, "plain-model")
        assert sorted(r.value for r in entry.roles) == TEXT_ROLES

    def test_edit_without_primary_keeps_existing_text_roles(self, tmp_path):
        client = make_app(tmp_path)
        data = save_connection(
            client, [{"model_id": "plain-model"}],
            primary_model_id="plain-model",
        )
        conn_id = data["connection"]["id"]
        # Правка ключа/URL с пустым списком моделей: роли не сносятся молча.
        save_connection(client, [], connection_id=conn_id)
        by_id = models_by_id(client, conn_id)
        assert sorted(by_id["plain-model"]["roles"]) == TEXT_ROLES

    def test_switching_primary_moves_text_roles(self, tmp_path):
        client = make_app(tmp_path)
        data = save_connection(
            client,
            [{"model_id": "old-primary"},
             {"model_id": "new-primary", "capabilities": ["vision"]}],
            primary_model_id="old-primary",
        )
        conn_id = data["connection"]["id"]
        save_connection(
            client, [], primary_model_id="new-primary", connection_id=conn_id,
        )
        by_id = models_by_id(client, conn_id)
        assert sorted(by_id["new-primary"]["roles"]) == sorted(
            TEXT_ROLES + ["vision_model"]
        )
        assert by_id["old-primary"]["roles"] == []


# ---------------------------------------------------------------------------
# 3. Настройки темы сервера (ui_preferences.json, без localStorage)
# ---------------------------------------------------------------------------

class TestServerUiPreferences:
    def test_default_is_system_and_get_does_not_create_file(self, tmp_path):
        client = make_app(tmp_path)
        response = client.get("/api/ui/preferences")
        assert response.status_code == 200, response.text
        assert response.json() == {"theme": "system"}
        assert not (tmp_path / ".gepa_studio" / "ui_preferences.json").exists()

    def test_put_saves_dark_atomically_and_survives_restart(self, tmp_path):
        data_dir = tmp_path / ".gepa_studio"
        client = make_app(tmp_path)
        response = put(client, "/api/ui/preferences", {"theme": "dark"})
        assert response.status_code == 200, response.text
        assert response.json() == {"theme": "dark"}
        path = data_dir / "ui_preferences.json"
        assert path.is_file()
        assert json.loads(path.read_text(encoding="utf-8")) == {"theme": "dark"}
        # Атомарная запись: временный файл не остался.
        assert not list(data_dir.glob("ui_preferences.json.*"))
        # Файл лежит в data_dir приложения, а не в корне проекта/домашней папке.

        # «Перезапуск»: новый клиент на том же data_dir читает с диска.
        restarted = make_app(tmp_path, data_dir=data_dir)
        assert restarted.get("/api/ui/preferences").json() == {"theme": "dark"}

        # light и system тоже принимаются.
        assert put(client, "/api/ui/preferences", {"theme": "light"}).json() == {
            "theme": "light"
        }
        assert put(client, "/api/ui/preferences", {"theme": "system"}).json() == {
            "theme": "system"
        }

    def test_invalid_theme_rejected_with_422_russian(self, tmp_path):
        client = make_app(tmp_path)
        put(client, "/api/ui/preferences", {"theme": "dark"})
        for bad in ("neon", "DARK", "", " blue ", "auto"):
            response = put(client, "/api/ui/preferences", {"theme": bad})
            assert response.status_code == 422, (bad, response.text)
            detail = response.json()["detail"]
            assert "тема" in detail.lower()
        # Файл не испорчен отклонёнными запросами.
        stored = (tmp_path / ".gepa_studio" / "ui_preferences.json").read_text(
            encoding="utf-8"
        )
        assert json.loads(stored) == {"theme": "dark"}

    def test_extra_field_and_missing_theme_rejected(self, tmp_path):
        client = make_app(tmp_path)
        extra = put(client, "/api/ui/preferences",
                    {"theme": "dark", "localStorage": True})
        assert extra.status_code == 400, extra.text
        missing = put(client, "/api/ui/preferences", {})
        assert missing.status_code in (400, 422)
        assert not (tmp_path / ".gepa_studio" / "ui_preferences.json").exists()

    def test_corrupted_file_does_not_break_get(self, tmp_path):
        client = make_app(tmp_path)
        path = tmp_path / ".gepa_studio" / "ui_preferences.json"
        path.write_text("{не json", encoding="utf-8")
        response = client.get("/api/ui/preferences")
        assert response.status_code == 200, response.text
        assert response.json() == {"theme": "system"}

        # Структурно чужая тема — тоже честный дефолт, не 500.
        path.write_text(json.dumps({"theme": "neon"}), encoding="utf-8")
        assert client.get("/api/ui/preferences").json() == {"theme": "system"}
        path.write_text(json.dumps(["dark"]), encoding="utf-8")
        assert client.get("/api/ui/preferences").json() == {"theme": "system"}

    def test_put_requires_csrf_header(self, tmp_path):
        client = make_app(tmp_path)
        response = client.put("/api/ui/preferences", json={"theme": "dark"})
        assert response.status_code == 403
        assert not (tmp_path / ".gepa_studio" / "ui_preferences.json").exists()


# ---------------------------------------------------------------------------
# 4. Статус подключений в каталоге провайдеров — из ConnectionStore, не env
# ---------------------------------------------------------------------------

class TestProviderCatalogConnectedState:
    def test_catalog_reports_connected_from_saved_connection(self, tmp_path,
                                                             monkeypatch):
        # env-ключ НЕ должен делать провайдера «подключённым».
        monkeypatch.delenv("GEPA_STUDIO_PROVIDER_MISTRAL_API_KEY", raising=False)
        client = make_app(tmp_path)
        providers = client.get("/api/providers").json()["providers"]
        by_name = {item["name"]: item for item in providers}
        for item in providers:
            assert "connected" in item and "connection_id" in item
            assert item["connected"] is False
            assert item["connection_id"] is None
        assert by_name["mistral"]["status"] == "NOT CONFIGURED"

        # env-ключ задан, но реального подключения нет → всё равно false.
        monkeypatch.setenv("GEPA_STUDIO_PROVIDER_MISTRAL_API_KEY", FAKE_KEY)
        env_only = {i["name"]: i for i in
                    client.get("/api/providers").json()["providers"]}
        assert env_only["mistral"]["status"] == "CONFIGURED"
        assert env_only["mistral"]["connected"] is False
        assert env_only["mistral"]["connection_id"] is None

        # Сохранённое подключение (даже без env-ключа) → connected=true.
        monkeypatch.delenv("GEPA_STUDIO_PROVIDER_MISTRAL_API_KEY", raising=False)
        created = post(client, "/api/connections", {
            "name": "Mistral",
            "provider": "mistral",
            "base_url": "https://api.mistral.ai/v1",
            "default_model": "mistral-small-latest",
            "api_key": FAKE_KEY,
        })
        assert created.status_code == 201, created.text
        conn_id = created.json()["id"]
        response = client.get("/api/providers")
        assert FAKE_KEY not in response.text
        after = {i["name"]: i for i in response.json()["providers"]}
        assert after["mistral"]["connected"] is True
        assert after["mistral"]["connection_id"] == conn_id
        # Другие провайдеры остались неподключёнными.
        assert after["openai"]["connected"] is False
        assert after["openai"]["connection_id"] is None

        # Удаление подключения убирает «Подключено».
        deleted = client.delete(f"/api/connections/{conn_id}", headers=sec())
        assert deleted.status_code == 200, deleted.text
        gone = {i["name"]: i for i in
                client.get("/api/providers").json()["providers"]}
        assert gone["mistral"]["connected"] is False
        assert gone["mistral"]["connection_id"] is None

    def test_base_url_match_ignores_case_and_trailing_slash(self, tmp_path):
        client = make_app(tmp_path)
        created = post(client, "/api/connections", {
            "name": "Мой Mistral",
            "provider": "custom",
            "base_url": "https://API.Mistral.ai/v1/",
            "default_model": "mistral-small-latest",
            "api_key": FAKE_KEY,
        })
        assert created.status_code == 201, created.text
        conn_id = created.json()["id"]
        by_name = {i["name"]: i for i in
                   client.get("/api/providers").json()["providers"]}
        assert by_name["mistral"]["connected"] is True
        assert by_name["mistral"]["connection_id"] == conn_id

    def test_multiple_connections_pick_deterministically(self, tmp_path):
        client = make_app(tmp_path)
        first = post(client, "/api/connections", {
            "name": "Mistral A", "provider": "mistral",
            "base_url": "https://api.mistral.ai/v1",
            "default_model": "mistral-small-latest",
        }).json()["id"]
        second = post(client, "/api/connections", {
            "name": "Mistral B", "provider": "mistral",
            "base_url": "https://api.mistral.ai/v1",
            "default_model": "mistral-small-latest",
            "api_key": FAKE_KEY,
        }).json()["id"]
        # С ключом предпочтительнее, чем без ключа.
        by_name = {i["name"]: i for i in
                   client.get("/api/providers").json()["providers"]}
        assert by_name["mistral"]["connection_id"] == second
        # Детерминированно при повторных запросах.
        again = {i["name"]: i for i in
                 client.get("/api/providers").json()["providers"]}
        assert again["mistral"]["connection_id"] == second
        assert first != second
