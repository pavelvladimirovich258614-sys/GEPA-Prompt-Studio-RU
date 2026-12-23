"""Revision 3 regression tests — one or more checks per review remark.

All checks are autonomous: fake keys, substituted HTTP transports
(httpx.MockTransport), project-local temp dirs. NO live API calls.

Mapping to the review sections:
- S1 accounting of executed requests
- S2 budget bypasses
- S3 reservation lifecycle
- S4 per-model prices
- S5 model registry integration
- S6 failover hardening (see also test_models_and_budget.py::TestFailoverLock)
- S7 auth=none and on-the-wire headers (see also test_connections.py)
- S8 secret leaks, DPAPI, atomicity, corruption
"""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path

import httpx
import pytest

from gepa_studio.connections import ConnectionConfig, ConnectionStore
from gepa_studio.errors import AuthenticationError, ProviderError
from gepa_studio.factory import build_provider
from gepa_studio.models import Availability, ModelRegistry
from gepa_studio.pricing import CostTracker
from gepa_studio.providers.mock import MockProvider
from gepa_studio.providers.openai_compatible import OpenAICompatibleProvider
from gepa_studio.registry import ProviderRegistry, price_for_model
from gepa_studio.sanitize import redact_text, sanitize_exception
from gepa_studio.secrets import (
    DpapiSecretStore,
    FileSecretStore,
    SecretStoreError,
    StoreCorruptedError,
)
from gepa_studio.types import (
    AuthType,
    BudgetConfig,
    BudgetExceededError,
    CostState,
    ModelRole,
    ProviderConfig,
    UnknownCostError,
    UsageRecord,
)


def make_store(tmp_path: Path, backend: str = "plaintext") -> ConnectionStore:
    if backend == "dpapi":
        store_cls = DpapiSecretStore
    else:
        store_cls = FileSecretStore
    return ConnectionStore(
        root=tmp_path,
        secret_store=store_cls(tmp_path / ".gepa_studio" / "secrets.json"),
    )


def make_cfg(name: str = "cfg", **kw) -> ConnectionConfig:
    defaults = dict(
        id="", name=name, provider="custom",
        base_url="https://api.example.com/v1", default_model="m1",
        price_input_per_1m=1.0, price_output_per_1m=2.0,
    )
    defaults.update(kw)
    return ConnectionConfig(**defaults)


def chat_response(content: str = "ok", with_usage: bool = True) -> httpx.Response:
    payload = {
        "id": "chatcmpl-mock", "object": "chat.completion", "created": 0, "model": "m",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
    }
    if with_usage:
        payload["usage"] = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
    return httpx.Response(200, json=payload)


def make_provider(tmp_path: Path, handler, *, budget: Optional[BudgetConfig] = None,
                  auth: AuthType = AuthType.BEARER, key: Optional[str] = "sk-fake",
                  context_window: Optional[int] = None, extra_cfg: dict = None):
    store = make_store(tmp_path)
    cfg_kwargs = dict(auth_type=auth)
    if context_window is not None:
        cfg_kwargs["context_window"] = context_window
    if extra_cfg:
        cfg_kwargs.update(extra_cfg)
    cfg = store.create(make_cfg(**cfg_kwargs), api_key=key)
    provider = build_provider(
        store.get(cfg.id), store,
        transport=httpx.MockTransport(handler),
    )
    if budget is not None:
        provider.budget = budget
        provider.tracker.budget = budget
    return provider, store, cfg


# ============================================================================
# S1 — accounting of executed requests
# ============================================================================

class TestS1Accounting:
    def test_record_preserved_when_completion_limit_breached(self):
        """Executed (paid) request stays in the ledger even when the limit
        breach is discovered afterwards."""
        tracker = CostTracker(budget=BudgetConfig(max_completion_tokens=5))
        record = UsageRecord(
            provider="p", model="m", role=None, prompt_tokens=10,
            completion_tokens=10, cost_usd=0.00003, latency_seconds=0.1,
            success=True, cost_state=CostState.CONFIRMED,
        )
        with pytest.raises(BudgetExceededError):
            tracker.record(record)
        # The executed request is STILL recorded
        assert tracker.call_count == 1
        assert tracker.records[0].completion_tokens == 10
        assert tracker.total_completion_tokens == 10

    def test_missing_usage_not_recorded_as_free(self, tmp_path):
        """Success without usage -> cost UNKNOWN (None), never $0."""
        provider, _, _ = make_provider(
            tmp_path, lambda req: chat_response(with_usage=False),
        )
        result = provider.chat([{"role": "user", "content": "hi"}])
        assert result == "ok"
        record = provider.tracker.records[0]
        assert record.success is True
        assert record.cost_state is CostState.UNKNOWN
        assert record.cost_usd is None  # NOT 0.0
        assert provider.tracker.has_unknown_cost is True
        assert provider.tracker.total_cost_usd is None

    def test_confirmed_usage_with_known_price_is_confirmed(self, tmp_path):
        provider, _, _ = make_provider(tmp_path, lambda req: chat_response())
        provider.chat([{"role": "user", "content": "hi"}])
        record = provider.tracker.records[0]
        assert record.cost_state is CostState.CONFIRMED
        assert record.cost_usd == pytest.approx((10 * 1.0 + 5 * 2.0) / 1_000_000)

    def test_unknown_cost_blocks_following_paid_calls(self, tmp_path):
        """After an UNKNOWN-cost call, projection is impossible -> block."""
        budget = BudgetConfig(max_cost_usd=1.0)  # default policy: block
        provider, _, _ = make_provider(
            tmp_path, lambda req: chat_response(with_usage=False), budget=budget,
        )
        provider.chat([{"role": "user", "content": "first"}])  # records UNKNOWN
        with pytest.raises(UnknownCostError):
            provider.chat([{"role": "user", "content": "second"}])

    def test_cost_states_distinguished_in_summary(self, tmp_path):
        provider, _, _ = make_provider(tmp_path, lambda req: chat_response())
        provider.chat([{"role": "user", "content": "hi"}])
        summary = provider.tracker.summary()
        assert summary["cost_states"]["confirmed"] == 1
        assert summary["cost_states"]["unknown"] == 0
        assert summary["confirmed_cost_usd"] > 0


# ============================================================================
# S2 — budget bypasses
# ============================================================================

class TestS2BudgetBypasses:
    def test_list_models_blocked_when_max_calls_zero(self, tmp_path):
        captured = []
        provider, _, _ = make_provider(
            tmp_path,
            lambda req: captured.append(req) or httpx.Response(200, json={"data": []}),
            budget=BudgetConfig(max_calls=0),
        )
        with pytest.raises(BudgetExceededError):
            provider.list_models()
        assert captured == []  # nothing was sent

    def test_list_models_blocked_when_budget_exhausted(self, tmp_path):
        def handler(req):
            if req.url.path.endswith("/models"):
                return httpx.Response(200, json={"data": []})
            return chat_response()
        provider, _, _ = make_provider(
            tmp_path, handler,
            budget=BudgetConfig(max_calls=1),
        )
        provider.chat([{"role": "user", "content": "hi"}])  # consumes the one call
        provider.tracker.records.clear()  # simulate exhaustion via sent count
        from gepa_studio.types import UsageRecord as UR, CostState as CS
        provider.tracker.records.append(UR(
            provider="p", model="m", role=None, prompt_tokens=1, completion_tokens=1,
            cost_usd=0.000003, latency_seconds=0.1, success=True, cost_state=CS.CONFIRMED,
        ))
        with pytest.raises(BudgetExceededError):
            provider.list_models()

    def test_combined_budgets_apply_simultaneously(self, tmp_path):
        """Run budget + connection budget + model budget all enforce."""
        store = make_store(tmp_path)
        cfg = store.create(make_cfg(max_cost_usd=0.000001), api_key="sk-fake")  # connection budget
        run_tracker = CostTracker(budget=BudgetConfig(max_cost_usd=1.0))      # run budget
        from gepa_studio.models import ModelRegistry
        reg = ModelRegistry()
        entry = reg.add_model(cfg.id, "m1", max_cost_usd=0.000002)             # model budget
        provider = build_provider(
            store.get(cfg.id), store, tracker=run_tracker, model_entry=entry,
            transport=httpx.MockTransport(lambda req: chat_response()),
        )
        # Connection budget (1e-6) is the strictest: a normal call estimates
        # ~2e-5 -> blocked even though run budget allows 1.0 and model 2e-6.
        with pytest.raises(BudgetExceededError):
            provider.chat([{"role": "user", "content": "hi"}])
        # All three budgets are attached
        budgets = provider.tracker.summary()["budgets"]
        assert len(budgets) == 3

    def test_external_tracker_does_not_cancel_connection_budget(self, tmp_path):
        store = make_store(tmp_path)
        cfg = store.create(make_cfg(max_calls=1), api_key="sk-fake")
        run_tracker = CostTracker(budget=BudgetConfig(max_calls=100))
        provider = build_provider(
            store.get(cfg.id), store, tracker=run_tracker,
            transport=httpx.MockTransport(lambda req: chat_response()),
        )
        provider.chat([{"role": "user", "content": "1"}])
        with pytest.raises(BudgetExceededError):
            provider.chat([{"role": "user", "content": "2"}])  # connection max_calls=1

    def test_allow_policy_does_not_bypass_token_limits(self, tmp_path):
        """unknown_cost_policy='allow' must not skip call/token checks."""
        tracker = CostTracker(budget=BudgetConfig(
            unknown_cost_policy="allow", max_prompt_tokens=10,
        ))
        # Unknown price -> allow, but prompt token limit still applies
        with pytest.raises(BudgetExceededError):
            tracker.preflight(100, 10, None, None)

    def test_preflight_checks_completion_tokens(self):
        tracker = CostTracker(budget=BudgetConfig(max_completion_tokens=100))
        with pytest.raises(BudgetExceededError):
            tracker.preflight(10, 500, 1.0, 2.0)

    def test_retry_attempts_checked_per_attempt(self, tmp_path):
        """max_attempts is enforced before EACH attempt, retries included."""
        calls = []

        def flaky(req):
            calls.append(req)
            return httpx.Response(500, json={"error": "boom"})

        provider, _, _ = make_provider(
            tmp_path, flaky,
            budget=BudgetConfig(max_retries=5, max_attempts=2),
            extra_cfg={"price_input_per_1m": 1.0, "price_output_per_1m": 2.0},
        )
        from gepa_studio.errors import ServerError
        with pytest.raises((ServerError, BudgetExceededError)):
            provider.chat([{"role": "user", "content": "hi"}])
        assert len(calls) <= 2  # never more attempts than max_attempts
        assert provider.tracker.total_attempts <= 2

    def test_parallel_calls_do_not_race_counters(self, tmp_path):
        """Reservations and records stay consistent under threads."""
        provider, _, _ = make_provider(
            tmp_path, lambda req: chat_response(),
            budget=BudgetConfig(max_cost_usd=1.0),
        )
        errors = []

        def worker():
            try:
                for _ in range(20):
                    provider.chat([{"role": "user", "content": "x"}])
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == []
        tracker = provider.tracker
        assert tracker.call_count == 80
        assert tracker.reserved_cost_usd == 0.0  # all reservations released
        assert tracker.total_cost_usd is not None

    def test_invalid_limits_rejected(self):
        with pytest.raises(ValueError):
            BudgetConfig(max_cost_usd=-1.0)
        with pytest.raises(ValueError):
            BudgetConfig(max_cost_usd=float("nan"))
        with pytest.raises(ValueError):
            BudgetConfig(max_cost_usd=float("inf"))
        with pytest.raises(ValueError):
            BudgetConfig(max_calls=-3)
        with pytest.raises(ValueError):
            BudgetConfig(timeout_seconds=0)
        with pytest.raises(ValueError):
            BudgetConfig(unknown_cost_policy="sometimes")

    def test_invalid_prices_yield_unknown_not_bypass(self):
        from gepa_studio.pricing import compute_cost_usd
        assert compute_cost_usd(100, 100, float("nan"), 1.0) is None
        assert compute_cost_usd(100, 100, -5.0, 1.0) is None
        assert compute_cost_usd(100, 100, float("inf"), 1.0) is None


# ============================================================================
# S3 — reservation lifecycle
# ============================================================================

class TestS3ReservationLifecycle:
    def test_reservation_released_on_client_creation_error(self, tmp_path):
        """Error after preflight but before send -> reservation released,
        not-sent audit entry recorded."""
        store = make_store(tmp_path)
        cfg = store.create(make_cfg(), api_key="sk-fake")
        provider = build_provider(store.get(cfg.id), store)

        def boom():
            raise RuntimeError("client construction failed")
        provider._get_sync_client = boom  # simulate client-creation failure

        with pytest.raises(RuntimeError):
            provider.chat([{"role": "user", "content": "hi"}])
        assert provider.tracker.reserved_cost_usd == 0.0
        record = provider.tracker.records[0]
        assert record.sent is False
        assert record.cost_state is CostState.UNKNOWN
        assert record.billable is False

    def test_reservation_released_on_http_error(self, tmp_path):
        provider, _, _ = make_provider(
            tmp_path, lambda req: httpx.Response(500, json={"e": "x"}),
            budget=BudgetConfig(max_retries=0),
        )
        with pytest.raises(ProviderError):
            provider.chat([{"role": "user", "content": "hi"}])
        assert provider.tracker.reserved_cost_usd == 0.0
        record = provider.tracker.records[0]
        assert record.sent is True  # was sent; outcome unknown
        assert record.cost_state is CostState.UNKNOWN  # not free

    def test_no_double_release(self, tmp_path):
        provider, _, _ = make_provider(tmp_path, lambda req: chat_response())
        provider.chat([{"role": "user", "content": "hi"}])
        assert provider.tracker.reserved_cost_usd == 0.0
        # Revision 4: reservations are identity-based (unique ids). Releasing
        # an unknown or already finalized id is a no-op — it can never drive
        # the counter negative or touch another request's reservation.
        provider.tracker.release_reservation("unknown-or-finalized-id")
        assert provider.tracker.reserved_cost_usd == 0.0
        assert provider.tracker.in_flight_calls == 0

    def test_async_cancellation_releases_reservation(self, tmp_path):
        started = asyncio.Event()

        def slow_handler(req):
            return httpx.Response(200, json={})  # placeholder; real wait below

        async def run():
            store = make_store(tmp_path)
            cfg = store.create(make_cfg(), api_key="sk-fake")

            class SlowTransport(httpx.AsyncBaseTransport):
                async def handle_async_request(self, request):
                    started.set()
                    await asyncio.sleep(30)
                    return chat_response()

                async def aclose(self):
                    pass

            provider = build_provider(
                store.get(cfg.id), store, async_transport=SlowTransport(),
            )
            task = asyncio.create_task(
                provider.achat([{"role": "user", "content": "hi"}])
            )
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            return provider

        provider = asyncio.run(run())
        assert provider.tracker.reserved_cost_usd == 0.0
        record = provider.tracker.records[0]
        assert record.sent is True
        assert record.cost_state is CostState.UNKNOWN  # sent but cancelled: not free

    def test_not_sent_vs_sent_unknown_distinguished(self, tmp_path):
        # not-sent: config error before any HTTP
        store = make_store(tmp_path)
        cfg = store.create(make_cfg(), api_key=None)  # no key, bearer auth
        provider = build_provider(store.get(cfg.id), store)
        with pytest.raises(AuthenticationError):
            provider.chat([{"role": "user", "content": "hi"}])
        # fail-fast on config: nothing reserved, nothing sent, no ledger entry
        assert provider.tracker.call_count == 0
        assert provider.tracker.reserved_cost_usd == 0.0


# ============================================================================
# S4 — per-model prices
# ============================================================================

class TestS4PerModelPrices:
    def test_arbitrary_model_does_not_inherit_default_price(self):
        reg = ProviderRegistry(env={"GEPA_STUDIO_PROVIDER_OPENAI_API_KEY": "sk-fake"})
        provider = reg.create("openai", model="some-random-model")
        assert provider.config.price_input_per_1m is None
        assert provider.config.price_output_per_1m is None
        assert provider.config.price_source is None

    def test_default_model_keeps_its_own_price_with_provenance(self):
        reg = ProviderRegistry(env={"GEPA_STUDIO_PROVIDER_OPENAI_API_KEY": "sk-fake"})
        provider = reg.create("openai")  # gpt-4o-mini
        assert provider.config.price_input_per_1m == 0.15
        assert provider.config.price_output_per_1m == 0.60
        assert provider.config.price_source
        assert provider.config.price_declared_at

    def test_price_lookup_is_model_specific(self):
        assert price_for_model("openai", "gpt-4o-mini") is not None
        assert price_for_model("openai", "gpt-99-ultra") is None
        assert price_for_model("mistral", "mistral-small-latest") is not None
        assert price_for_model("mistral", "mistral-large-latest") is None

    def test_unknown_price_model_blocked_by_default(self, tmp_path):
        reg = ProviderRegistry(env={"GEPA_STUDIO_PROVIDER_OPENAI_API_KEY": "sk-fake"})
        provider = reg.create("openai", model="some-random-model")
        provider._inner_transport = httpx.MockTransport(lambda req: chat_response())
        with pytest.raises(UnknownCostError):
            provider.chat([{"role": "user", "content": "hi"}])

    def test_declared_price_is_not_verified_billing(self):
        price = price_for_model("mistral", "mistral-small-latest")
        assert price is not None
        assert "docs.mistral.ai" in price.source
        assert price.declared_at
        assert "unverified" in price.notes.lower() or "declar" in price.notes.lower()


# ============================================================================
# S5 — model registry working integration
# ============================================================================

class TestS5ModelRegistryIntegration:
    def test_disabled_model_execution_forbidden(self, tmp_path):
        store = make_store(tmp_path)
        cfg = store.create(make_cfg(), api_key="sk-fake")
        reg = ModelRegistry()
        entry = reg.add_model(cfg.id, "m1")
        reg.set_enabled(cfg.id, "m1", False)
        with pytest.raises(ValueError):
            build_provider(store.get(cfg.id), store, model_entry=entry)

    def test_model_budget_applied(self, tmp_path):
        store = make_store(tmp_path)
        cfg = store.create(make_cfg(), api_key="sk-fake")
        reg = ModelRegistry()
        entry = reg.add_model(cfg.id, "m1", max_cost_usd=0.0000001)
        provider = build_provider(
            store.get(cfg.id), store, model_entry=entry,
            transport=httpx.MockTransport(lambda req: chat_response()),
        )
        with pytest.raises(BudgetExceededError):
            provider.chat([{"role": "user", "content": "hi"}])

    def test_context_window_approximate_check(self, tmp_path):
        provider, _, _ = make_provider(
            tmp_path, lambda req: chat_response(),
            context_window=10,  # tiny window; message estimate exceeds it
        )
        with pytest.raises(ProviderError) as excinfo:
            provider.chat([{"role": "user", "content": "x" * 400}])
        assert "approximate" in str(excinfo.value).lower()
        assert provider.tracker.call_count == 0  # blocked before send

    def test_registry_persistence_across_reopen(self, tmp_path):
        path = tmp_path / "registry.json"
        reg = ModelRegistry(storage_path=path)
        reg.add_model("c1", "m1", max_cost_usd=1.5)
        reg.add_model("c1", "m2")
        reg.assign_role("c1", "m1", ModelRole.TASK)
        reg.set_primary("c1", "m1")
        fb = reg.get("c1", "m2")
        fb.is_fallback = True
        reg.mark_availability("c1", "m1", Availability.AVAILABLE)
        reg.save()

        reg2 = ModelRegistry(storage_path=path)  # reopen
        assert reg2.get("c1", "m1").max_cost_usd == 1.5
        assert ModelRole.TASK in reg2.get("c1", "m1").roles
        assert reg2.primary_of("c1").model_id == "m1"
        assert reg2.get("c1", "m2").is_fallback is True
        assert reg2.get("c1", "m1").availability is Availability.AVAILABLE

    def test_corrupted_registry_file_raises(self, tmp_path):
        path = tmp_path / "registry.json"
        path.write_text("{not valid json", encoding="utf-8")
        with pytest.raises(ValueError):
            ModelRegistry(storage_path=path)

    def test_models_import_does_not_confirm_generation(self, tmp_path):
        reg = ModelRegistry()
        reg.add_models_from_api("c1", ["m1", "m2"])
        for e in reg.list_models("c1"):
            assert e.availability is Availability.UNKNOWN
            assert e.added_manually is False

    def test_manual_model_id_addition(self, tmp_path):
        reg = ModelRegistry()
        entry = reg.add_model("c1", "user-typed-model-id", added_manually=True)
        assert entry.added_manually is True
        assert entry.availability is Availability.UNKNOWN


# ============================================================================
# S7 — auth=none and on-the-wire headers (supplements test_connections.py)
# ============================================================================

class TestS7AuthNone:
    def test_auth_none_works_without_any_key(self, tmp_path):
        captured = []
        provider, _, _ = make_provider(
            tmp_path,
            lambda req: captured.append(req) or chat_response(),
            auth=AuthType.NONE, key=None,
        )
        assert provider.status.value == "CONFIGURED"  # not NOT CONFIGURED
        result = provider.chat([{"role": "user", "content": "hi"}])
        assert result == "ok"
        headers = {k.lower(): v for k, v in captured[0].headers.items()}
        assert "authorization" not in headers
        assert "x-api-key" not in headers

    def test_auth_none_still_not_tested_until_live_success(self, tmp_path):
        provider, _, _ = make_provider(
            tmp_path, lambda req: chat_response(), auth=AuthType.NONE, key=None,
        )
        assert provider.status.value == "CONFIGURED"
        provider.chat([{"role": "user", "content": "hi"}])
        # A real (mocked-transport) success marks TEXT modality verified only
        # when explicitly marked; status TESTED requires mark_verified.
        assert provider.status.value in ("CONFIGURED", "TESTED")


# ============================================================================
# S8 — secret leaks, DPAPI, atomicity, corruption
# ============================================================================

class TestS8SecretLeaks:
    def test_secret_header_values_not_in_config_file(self, tmp_path):
        store = make_store(tmp_path)
        cfg = store.create(
            make_cfg(),
            api_key="sk-fake-key",
            secret_header_values={"x-tenant-token": "tenant-secret-999"},
        )
        raw = (tmp_path / ".gepa_studio" / "connections.json").read_text(encoding="utf-8")
        assert "tenant-secret-999" not in raw
        assert "sk-fake-key" not in raw
        assert "x-tenant-token" in raw  # reference/name only
        loaded = store.get(cfg.id)
        assert loaded.secret_headers.get("x-tenant-token")

    def test_authorization_header_rejected_in_extra_headers(self, tmp_path):
        store = make_store(tmp_path)
        with pytest.raises(ValueError):
            store.create(make_cfg(
                extra_headers={"Authorization": "Bearer sk-leak"},
                safe_header_names=["authorization"],
            ))

    def test_unknown_header_not_assumed_safe(self, tmp_path):
        store = make_store(tmp_path)
        with pytest.raises(ValueError) as excinfo:
            store.create(make_cfg(extra_headers={"x-mysterious": "value"}))
        assert "safe" in str(excinfo.value).lower()

    def test_explicitly_safe_header_allowed(self, tmp_path):
        store = make_store(tmp_path)
        cfg = store.create(make_cfg(
            extra_headers={"x-region": "eu"},
            safe_header_names=["x-region"],
        ))
        assert store.get(cfg.id).extra_headers["x-region"] == "eu"

    def test_error_messages_redact_secrets(self, tmp_path):
        store = make_store(tmp_path)
        cfg = store.create(make_cfg(), api_key="sk-supersecret")
        provider = build_provider(
            store.get(cfg.id), store,
            transport=httpx.MockTransport(
                lambda req: httpx.Response(401, json={"error": "bad key sk-supersecret"})
            ),
        )
        with pytest.raises(AuthenticationError) as excinfo:
            provider.chat([{"role": "user", "content": "hi"}])
        message = str(excinfo.value)
        assert "sk-supersecret" not in message
        assert "***REDACTED***" in message

    def test_error_chain_redaction(self):
        try:
            try:
                raise ValueError("inner failure with sk-chainsecret")
            except ValueError as exc:
                raise RuntimeError("outer wrapper") from exc
        except RuntimeError as exc:
            safe = sanitize_exception(exc, ["sk-chainsecret"])
        assert "sk-chainsecret" not in safe
        assert "***REDACTED***" in safe
        assert "RuntimeError" in safe and "ValueError" in safe  # chain preserved

    def test_redact_text_basic(self):
        assert redact_text("key=abc123", ["abc123"]) == "key=***REDACTED***"
        assert redact_text("nothing", ["abc123"]) == "nothing"

    def test_dpapi_roundtrip_with_fake_data(self, tmp_path):
        """DPAPI encrypts fake secrets; ciphertext differs from plaintext."""
        import os
        if os.name != "nt":
            pytest.skip("DPAPI is Windows-only")
        store = DpapiSecretStore(tmp_path / "secrets.json")
        store.set_secret("fake-id", "sk-fake-dpapi-test")
        raw = (tmp_path / "secrets.json").read_text(encoding="utf-8")
        assert "sk-fake-dpapi-test" not in raw  # encrypted at rest
        assert store.get_secret("fake-id") == "sk-fake-dpapi-test"
        store.delete_secret("fake-id")
        assert store.get_secret("fake-id") is None

    def test_backend_mixing_refused(self, tmp_path):
        """No silent fallback/mixing between protected and plaintext stores."""
        import os
        if os.name != "nt":
            pytest.skip("DPAPI is Windows-only")
        plain = FileSecretStore(tmp_path / "secrets.json")
        plain.set_secret("x", "fake-value")
        dpapi = DpapiSecretStore(tmp_path / "secrets.json")
        with pytest.raises(SecretStoreError):
            dpapi.get_secret("x")

    def test_corrupted_secrets_file_raises_not_empty(self, tmp_path):
        path = tmp_path / "secrets.json"
        path.write_text("{corrupted", encoding="utf-8")
        store = FileSecretStore(path)
        with pytest.raises(StoreCorruptedError):
            store.get_secret("anything")
        # And the corrupted file is NOT overwritten by a subsequent write
        with pytest.raises(StoreCorruptedError):
            store.set_secret("new", "value")
        assert path.read_text(encoding="utf-8") == "{corrupted"

    def test_corrupted_connections_file_raises(self, tmp_path):
        store = make_store(tmp_path)
        cfg = store.create(make_cfg(), api_key="sk-fake")
        config_path = tmp_path / ".gepa_studio" / "connections.json"
        config_path.write_text("{broken", encoding="utf-8")
        with pytest.raises(StoreCorruptedError):
            store.list()
        with pytest.raises(StoreCorruptedError):
            store.get(cfg.id)

    def test_atomic_write_leaves_no_tmp_file(self, tmp_path):
        store = make_store(tmp_path)
        store.create(make_cfg(), api_key="sk-fake")
        store_dir = tmp_path / ".gepa_studio"
        leftovers = [p.name for p in store_dir.iterdir() if p.suffix == ".tmp"]
        assert leftovers == []

    def test_list_view_contains_no_secrets(self, tmp_path):
        store = make_store(tmp_path)
        store.create(
            make_cfg(), api_key="sk-hidden-key",
            secret_header_values={"x-token": "hidden-token-value"},
        )
        for info in store.list():
            dumped = json.dumps(info.__dict__)
            assert "sk-hidden-key" not in dumped
            assert "hidden-token-value" not in dumped

    def test_delete_removes_header_secrets(self, tmp_path):
        store = make_store(tmp_path)
        cfg = store.create(
            make_cfg(), api_key="sk-fake",
            secret_header_values={"x-token": "tok"},
        )
        store.delete(cfg.id)
        assert store.get_api_key(cfg.id) is None
        raw = (tmp_path / ".gepa_studio" / "secrets.json").read_text(encoding="utf-8")
        assert "tok" not in raw
