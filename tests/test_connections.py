"""Tests for ConnectionStore (CRUD), secret separation and Custom API Provider.

Owner requirements covered:
- creation / editing / deletion / saving of independent connections
- multiple connections of the same provider, multiple keys
- full Custom API parameter set
- secure secret storage (no secrets in config file, never in logs/Git)
- runtime registration of new providers
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from gepa_studio.connections import ConnectionConfig, ConnectionStore
from gepa_studio.factory import build_provider
from gepa_studio.models import ModelRegistry
from gepa_studio.providers.openai_compatible import OpenAICompatibleProvider
from gepa_studio.registry import ProviderRegistry, ProviderSpec
from gepa_studio.secrets import FileSecretStore
from gepa_studio.types import AuthType, CapabilitySet, Modality, ProviderStatus


def make_store(tmp_path: Path) -> ConnectionStore:
    """Explicit plaintext backend for layout tests; DPAPI is tested separately."""
    from gepa_studio.secrets import FileSecretStore
    return ConnectionStore(
        root=tmp_path,
        secret_store=FileSecretStore(tmp_path / ".gepa_studio" / "secrets.json"),
    )


def make_cfg(name: str = "My API", **kw) -> ConnectionConfig:
    defaults = dict(
        id="",
        name=name,
        provider="custom",
        base_url="https://api.example.com/v1",
        default_model="example-model",
        price_input_per_1m=1.0,
        price_output_per_1m=2.0,
    )
    defaults.update(kw)
    return ConnectionConfig(**defaults)


# ============================================================================
# CRUD
# ============================================================================

class TestConnectionCRUD:
    def test_create_and_get(self, tmp_path):
        store = make_store(tmp_path)
        cfg = store.create(make_cfg(), api_key="sk-secret-1")
        assert cfg.id
        loaded = store.get(cfg.id)
        assert loaded.name == "My API"
        assert loaded.base_url == "https://api.example.com/v1"

    def test_create_generates_unique_ids(self, tmp_path):
        store = make_store(tmp_path)
        a = store.create(make_cfg("A"), api_key="k1")
        b = store.create(make_cfg("B"), api_key="k2")
        assert a.id != b.id

    def test_update_configuration(self, tmp_path):
        store = make_store(tmp_path)
        cfg = store.create(make_cfg(), api_key="sk-1")
        store.update(cfg.id, name="Renamed", temperature=0.7, max_tokens=512,
                     timeout_seconds=30, max_retries=1)
        loaded = store.get(cfg.id)
        assert loaded.name == "Renamed"
        assert loaded.temperature == 0.7
        assert loaded.max_tokens == 512
        assert loaded.timeout_seconds == 30
        assert loaded.max_retries == 1

    def test_update_api_key(self, tmp_path):
        store = make_store(tmp_path)
        cfg = store.create(make_cfg(), api_key="old-key")
        store.update(cfg.id, api_key="new-key")
        assert store.get_api_key(cfg.id) == "new-key"

    def test_delete_removes_config_and_secret(self, tmp_path):
        store = make_store(tmp_path)
        cfg = store.create(make_cfg(), api_key="sk-secret")
        store.delete(cfg.id)
        with pytest.raises(KeyError):
            store.get(cfg.id)
        assert store.get_api_key(cfg.id) is None
        assert store.list() == []

    def test_delete_unknown_raises(self, tmp_path):
        store = make_store(tmp_path)
        with pytest.raises(KeyError):
            store.delete("nope")

    def test_validation_rejects_invalid(self, tmp_path):
        store = make_store(tmp_path)
        with pytest.raises(ValueError):
            store.create(make_cfg(name=""))  # empty name
        with pytest.raises(ValueError):
            store.create(make_cfg(base_url=""))  # empty base_url
        with pytest.raises(ValueError):
            store.create(make_cfg(temperature=5.0))  # out of range
        with pytest.raises(ValueError):
            store.create(make_cfg(capabilities=["not_a_modality"]))
        with pytest.raises(ValueError):
            store.create(make_cfg(auth_type=AuthType.CUSTOM_HEADER))  # no header name

    def test_persistence_roundtrip(self, tmp_path):
        store = make_store(tmp_path)
        cfg = store.create(make_cfg(), api_key="sk-persist")
        # New store instance over the same directory sees the same data.
        # Same explicit backend — mixing backends is refused by design.
        from gepa_studio.secrets import FileSecretStore
        store2 = ConnectionStore(
            root=tmp_path,
            secret_store=FileSecretStore(tmp_path / ".gepa_studio" / "secrets.json"),
        )
        assert store2.get(cfg.id).name == "My API"
        assert store2.get_api_key(cfg.id) == "sk-persist"


# ============================================================================
# Multiple connections / keys / same provider
# ============================================================================

class TestMultipleConnections:
    def test_multiple_connections_same_provider(self, tmp_path):
        store = make_store(tmp_path)
        a = store.create(make_cfg("Mistral prod", provider="mistral",
                                  base_url="https://api.mistral.ai/v1"),
                         api_key="key-prod")
        b = store.create(make_cfg("Mistral backup", provider="mistral",
                                  base_url="https://api.mistral.ai/v1"),
                         api_key="key-backup")
        infos = store.list()
        assert len(infos) == 2
        assert store.get_api_key(a.id) == "key-prod"
        assert store.get_api_key(b.id) == "key-backup"
        assert a.id != b.id

    def test_unlimited_custom_connections(self, tmp_path):
        store = make_store(tmp_path)
        for i in range(25):
            store.create(make_cfg(f"Custom {i}", base_url=f"https://api{i}.example.com/v1"),
                         api_key=f"key-{i}")
        assert len(store.list()) == 25

    def test_connections_independent_from_env(self, tmp_path, monkeypatch):
        """Custom connections are store objects, NOT env overrides."""
        monkeypatch.delenv("GEPA_STUDIO_PROVIDER_MISTRAL_API_KEY", raising=False)
        store = make_store(tmp_path)
        cfg = store.create(make_cfg(provider="mistral",
                                    base_url="https://api.mistral.ai/v1"),
                           api_key="store-key")
        reg = ProviderRegistry(env={})
        # Env-based registry still sees NOT CONFIGURED...
        assert reg.status_of("mistral") is ProviderStatus.NOT_CONFIGURED
        # ...while the store connection exists independently
        assert store.get_api_key(cfg.id) == "store-key"


# ============================================================================
# Secret storage security
# ============================================================================

class TestSecretStorage:
    def test_config_file_contains_no_secrets(self, tmp_path):
        store = make_store(tmp_path)
        cfg = store.create(make_cfg(), api_key="sk-top-secret-value")
        raw = (tmp_path / ".gepa_studio" / "connections.json").read_text(encoding="utf-8")
        assert "sk-top-secret-value" not in raw
        assert "api_key" not in raw.lower()

    def test_secret_stored_separately(self, tmp_path):
        store = make_store(tmp_path)
        cfg = store.create(make_cfg(), api_key="sk-top-secret-value")
        secrets_raw = (tmp_path / ".gepa_studio" / "secrets.json").read_text(encoding="utf-8")
        assert "sk-top-secret-value" in secrets_raw

    def test_list_view_has_no_secrets(self, tmp_path):
        store = make_store(tmp_path)
        store.create(make_cfg(), api_key="sk-hidden")
        for info in store.list():
            dumped = json.dumps(info.__dict__)
            assert "sk-hidden" not in dumped
            assert info.has_api_key is True

    def test_empty_secret_rejected(self, tmp_path):
        store = FileSecretStore(tmp_path / "s.json")
        with pytest.raises(ValueError):
            store.set_secret("x", "")

    def test_get_api_key_returns_none_when_absent(self, tmp_path):
        store = make_store(tmp_path)
        cfg = store.create(make_cfg())  # no key
        assert store.get_api_key(cfg.id) is None
        assert store.list()[0].has_api_key is False


# ============================================================================
# Custom API Provider — full parameter set and factory
# ============================================================================

class TestCustomAPIProvider:
    def test_full_parameter_set(self, tmp_path):
        store = make_store(tmp_path)
        cfg = store.create(ConnectionConfig(
            id="", name="My Custom API", provider="custom",
            base_url="https://my-gateway.example.com/v1",
            default_model="my-model-v2",
            auth_type=AuthType.X_API_KEY,
            extra_headers={"x-custom": "yes", "anthropic-version": "2023-06-01"},
            safe_header_names=["x-custom", "anthropic-version"],
            temperature=0.3,
            max_tokens=1024,
            context_window=128000,
            timeout_seconds=45,
            max_retries=2,
            capabilities=["text", "streaming", "tool_calling"],
            max_cost_usd=5.0,
            max_calls=100,
            price_input_per_1m=0.5,
            price_output_per_1m=1.5,
        ), api_key="sk-custom",
            secret_header_values={"x-tenant-token": "tenant-secret-123"})
        loaded = store.get(cfg.id)
        assert loaded.auth_type is AuthType.X_API_KEY
        assert loaded.extra_headers["x-custom"] == "yes"
        assert "x-tenant-token" in loaded.secret_headers  # reference only
        assert store.get_secret_headers(cfg.id)["x-tenant-token"] == "tenant-secret-123"
        assert loaded.temperature == 0.3
        assert loaded.max_tokens == 1024
        assert loaded.context_window == 128000
        assert loaded.timeout_seconds == 45
        assert loaded.max_retries == 2
        assert set(loaded.capabilities) == {"text", "streaming", "tool_calling"}
        assert loaded.max_cost_usd == 5.0
        assert loaded.max_calls == 100

    def test_build_provider_from_connection(self, tmp_path):
        store = make_store(tmp_path)
        cfg = store.create(make_cfg(), api_key="sk-build")
        provider = build_provider(store.get(cfg.id), store)
        assert isinstance(provider, OpenAICompatibleProvider)
        assert provider.api_key == "sk-build"
        assert provider.model == "example-model"
        assert provider._base_url == "https://api.example.com/v1"
        assert provider.status is ProviderStatus.CONFIGURED  # key present, not tested
        assert provider.budget.timeout_seconds == 60.0

    def test_build_provider_applies_connection_limits(self, tmp_path):
        store = make_store(tmp_path)
        cfg = store.create(make_cfg(max_cost_usd=1.5, max_calls=7,
                                    timeout_seconds=15, max_retries=0),
                           api_key="sk-limits")
        provider = build_provider(store.get(cfg.id), store)
        assert provider.budget.max_cost_usd == 1.5
        assert provider.budget.max_calls == 7
        assert provider.budget.timeout_seconds == 15
        assert provider.budget.max_retries == 0

    def test_build_provider_disabled_connection_raises(self, tmp_path):
        store = make_store(tmp_path)
        cfg = store.create(make_cfg(), api_key="sk-x")
        store.update(cfg.id, enabled=False)
        with pytest.raises(ValueError):
            build_provider(store.get(cfg.id), store)

    def test_build_provider_auth_styles(self, tmp_path):
        """Verify ACTUAL HTTP headers via a substituted MockTransport.

        Revision 3: header correctness is checked on the wire, not via a
        helper method. No network is involved.
        """
        import httpx

        store = make_store(tmp_path)

        def make_capturing_transport(captured: list) -> httpx.MockTransport:
            def handler(request: httpx.Request) -> httpx.Response:
                captured.append(request)
                return httpx.Response(200, json={
                    "id": "chatcmpl-mock", "object": "chat.completion",
                    "created": 0, "model": "m",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                })
            return httpx.MockTransport(handler)

        cases = [
            (AuthType.BEARER, "sk-auth", {"authorization": "Bearer sk-auth"}, {"x-api-key"}),
            (AuthType.X_API_KEY, "sk-auth", {"x-api-key": "sk-auth"}, {"authorization"}),
            (AuthType.CUSTOM_HEADER, "sk-auth", {"x-my-auth": "sk-auth"}, {"authorization"}),
            (AuthType.NONE, None, {}, {"authorization", "x-api-key"}),
        ]
        for style, key, expected_present, expected_absent in cases:
            captured: list = []
            cfg = store.create(make_cfg(
                name=f"auth-{style.value}",
                auth_type=style,
                auth_header_name="x-my-auth" if style is AuthType.CUSTOM_HEADER else None,
                price_input_per_1m=1.0, price_output_per_1m=2.0,
            ), api_key=key)
            provider = build_provider(
                store.get(cfg.id), store,
                transport=make_capturing_transport(captured),
            )
            if style is AuthType.NONE:
                assert provider.status is ProviderStatus.CONFIGURED  # no key needed
            result = provider.chat([{"role": "user", "content": "hi"}])
            assert result == "ok"
            assert len(captured) == 1
            headers = {k.lower(): v for k, v in captured[0].headers.items()}
            for name, value in expected_present.items():
                assert headers.get(name) == value, f"{style}: expected {name}={value}, got {headers}"
            for name in expected_absent:
                assert name not in headers, f"{style}: unexpected header {name} in {headers}"
            # The SDK placeholder key must never leak onto the wire
            assert "sdk-placeholder" not in str(headers)

    def test_capability_set_from_connection(self, tmp_path):
        store = make_store(tmp_path)
        cfg = store.create(make_cfg(capabilities=["text", "image_input"]), api_key="k")
        provider = build_provider(store.get(cfg.id), store)
        assert provider.capabilities.supports(Modality.TEXT)
        assert provider.capabilities.supports(Modality.IMAGE_INPUT)
        assert not provider.capabilities.supports(Modality.VIDEO_INPUT)


# ============================================================================
# Runtime provider registration
# ============================================================================

class TestProviderRegistration:
    def test_register_new_provider(self):
        reg = ProviderRegistry(env={"GEPA_STUDIO_PROVIDER_MYAPI_API_KEY": "k"})
        reg.register_provider(ProviderSpec(
            name="myapi", protocol="openai_compatible",
            base_url="https://myapi.example.com/v1",
            default_model="my-model",
            api_key_env="GEPA_STUDIO_PROVIDER_MYAPI_API_KEY",
            capabilities=CapabilitySet(declared=frozenset({Modality.TEXT})),
            price_input_per_1m=1.0, price_output_per_1m=2.0,
            docs_url="https://myapi.example.com/docs",
        ))
        assert reg.status_of("myapi") is ProviderStatus.CONFIGURED
        provider = reg.create("myapi")
        assert provider.model == "my-model"
        assert provider._base_url == "https://myapi.example.com/v1"

    def test_registered_custom_required_stays_not_configured(self):
        reg = ProviderRegistry(env={"GEPA_STUDIO_PROVIDER_MYAPI_API_KEY": "k"})
        reg.register_provider(ProviderSpec(
            name="myapi", protocol="custom_required",
            base_url=None, default_model="m",
            api_key_env="GEPA_STUDIO_PROVIDER_MYAPI_API_KEY",
            capabilities=CapabilitySet(),
            price_input_per_1m=None, price_output_per_1m=None,
            docs_url=None,
        ))
        assert reg.status_of("myapi") is ProviderStatus.NOT_CONFIGURED

    def test_invalid_spec_rejected(self):
        reg = ProviderRegistry(env={})
        with pytest.raises(ValueError):
            reg.register_provider(ProviderSpec(
                name="", protocol="", base_url=None, default_model=None,
                api_key_env="", capabilities=CapabilitySet(),
                price_input_per_1m=None, price_output_per_1m=None, docs_url=None,
            ))

    def test_catalog_has_13_providers(self):
        from gepa_studio.registry import KNOWN_PROVIDERS
        expected = {
            "mistral", "openai", "openrouter", "anthropic", "gemini",
            "deepseek", "qwen", "minimax", "kimi", "glm", "groq",
            "gigachat", "yandexgpt",
        }
        assert expected == set(KNOWN_PROVIDERS)
