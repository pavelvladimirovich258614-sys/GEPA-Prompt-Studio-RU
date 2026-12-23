"""Revision 4 regression tests — reproductions of the 8 defects confirmed by
the independent review, plus the test-infrastructure fix.

All checks are autonomous: fake keys ("sk-fake", FAKE_CHAIN_SECRET),
substituted HTTP transports (httpx.MockTransport / custom transports),
project-local temp dirs. NO live API calls.

Mapping to the review remarks:
- R1 parallel requests bypass max_calls (in-flight calls not reserved)
- R2 connection/model budgets mix across the shared tracker (no scoping)
- R3 model override inherits another model's price
- R4 unknown-cost policy skipped without a cap (A); per-attempt cost
  uncertainty lost on retry (B)
- R5 double release removes ANOTHER reservation (amount-based reservations)
- R6 secret survives in the standard traceback via __cause__
- R7 structurally corrupted store silently disappears
- R8 non-Windows plaintext enabled automatically
- TI tmp_path still depends on the system temp directory
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import threading
import traceback
from pathlib import Path

import httpx
import pytest

from gepa_studio.connections import ConnectionConfig, ConnectionStore
from gepa_studio.errors import ProviderError
from gepa_studio.factory import build_provider
from gepa_studio.models import ModelRegistry
from gepa_studio.pricing import CostTracker
from gepa_studio.secrets import (
    FileSecretStore,
    SecretStoreError,
    StoreCorruptedError,
)
from gepa_studio.types import (
    BudgetConfig,
    BudgetExceededError,
    CostState,
    UnknownCostError,
    UsageRecord,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent

FAKE_KEY = "FAKE_CHAIN_SECRET"
FAKE_HEADER_SECRET = "HEADER_CHAIN_SECRET"


def make_store(tmp_path: Path) -> ConnectionStore:
    return ConnectionStore(
        root=tmp_path,
        secret_store=FileSecretStore(tmp_path / ".gepa_studio" / "secrets.json"),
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


def make_provider(tmp_path: Path, handler, *, budget=None, extra_cfg: dict = None,
                  async_transport=None):
    store = make_store(tmp_path)
    cfg_kwargs = dict(extra_cfg or {})
    cfg = store.create(make_cfg(**cfg_kwargs), api_key="sk-fake")
    provider = build_provider(
        store.get(cfg.id), store,
        transport=httpx.MockTransport(handler),
        async_transport=async_transport or httpx.MockTransport(handler),
    )
    if budget is not None:
        provider.budget = budget
        provider.tracker.budget = budget
    return provider, store, cfg


# ============================================================================
# R1 — parallel requests bypass max_calls
# ============================================================================

class TestR1ParallelCallLimit:
    def test_parallel_chats_only_one_reaches_transport(self, tmp_path):
        """max_calls=1 with a shared tracker: while call #1 is in flight
        (waiting at the transport), call #2 must be refused BEFORE the
        transport — not counted only after completion."""
        reached = []
        barrier = threading.Barrier(2)

        def handler(req):
            reached.append(req)
            try:
                barrier.wait(timeout=2.0)
            except threading.BrokenBarrierError:
                # Only one request arrived (expected under the fix):
                # respond normally instead of simulating a provider failure.
                return chat_response()
            return chat_response()

        store = make_store(tmp_path)
        cfg_a = store.create(make_cfg(name="p-a"), api_key="sk-fake")
        cfg_b = store.create(make_cfg(name="p-b"), api_key="sk-fake")
        shared = CostTracker(budget=BudgetConfig(max_calls=1))
        pa = build_provider(store.get(cfg_a.id), store, tracker=shared,
                            transport=httpx.MockTransport(handler))
        pb = build_provider(store.get(cfg_b.id), store, tracker=shared,
                            transport=httpx.MockTransport(handler))

        outcomes = {}

        def run(provider, idx):
            try:
                outcomes[idx] = ("ok", provider.chat([{"role": "user", "content": "x"}]))
            except Exception as exc:  # noqa: BLE001
                outcomes[idx] = ("err", exc)

        threads = [threading.Thread(target=run, args=(pa, 1)),
                   threading.Thread(target=run, args=(pb, 2))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        budget_errors = [e for s, e in outcomes.values()
                         if s == "err" and isinstance(e, BudgetExceededError)]
        assert len(budget_errors) == 1, f"expected exactly one budget refusal, got {outcomes}"
        assert len(reached) == 1, (
            f"max_calls=1 but {len(reached)} requests reached the transport"
        )
        assert shared.sent_call_count == 1

    def test_parallel_chats_reserve_token_limits(self, tmp_path):
        """max_prompt_tokens must also be reserved while a call is in flight."""
        reached = []
        gate = threading.Barrier(2)

        def handler(req):
            reached.append(req)
            try:
                gate.wait(timeout=2.0)
            except threading.BrokenBarrierError:
                # Only one request arrived (expected under the fix).
                return chat_response()
            return chat_response()

        store = make_store(tmp_path)
        cfg = store.create(make_cfg(), api_key="sk-fake")
        shared = CostTracker(budget=BudgetConfig(max_prompt_tokens=300))
        p1 = build_provider(store.get(cfg.id), store, tracker=shared,
                            transport=httpx.MockTransport(handler))
        p2 = build_provider(store.get(cfg.id), store, tracker=shared,
                            transport=httpx.MockTransport(handler))
        # ~1000 chars -> ~250 estimated prompt tokens: two in flight cannot fit 100.
        big = "x" * 1000
        outcomes = {}

        def run(provider, idx):
            try:
                outcomes[idx] = ("ok", provider.chat([{"role": "user", "content": big}]))
            except Exception as exc:  # noqa: BLE001
                outcomes[idx] = ("err", exc)

        threads = [threading.Thread(target=run, args=(p1, 1)),
                   threading.Thread(target=run, args=(p2, 2))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        budget_errors = [e for s, e in outcomes.values()
                         if s == "err" and isinstance(e, BudgetExceededError)]
        assert len(budget_errors) == 1
        assert len(reached) == 1

    def test_parallel_achats_only_one_reaches_transport(self, tmp_path):
        """Same for async: concurrent achat() tasks must respect max_calls."""
        state = {"arrived": 0}
        gate = asyncio.Event()

        class GateTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request):
                state["arrived"] += 1
                if state["arrived"] < 2:
                    try:
                        await asyncio.wait_for(gate.wait(), timeout=2.0)
                    except asyncio.TimeoutError:
                        # Only one request arrived (expected under the fix).
                        return chat_response()
                else:
                    gate.set()
                return chat_response()

            async def aclose(self):
                pass

        async def run():
            store = make_store(tmp_path)
            cfg_a = store.create(make_cfg(name="p-a"), api_key="sk-fake")
            cfg_b = store.create(make_cfg(name="p-b"), api_key="sk-fake")
            shared = CostTracker(budget=BudgetConfig(max_calls=1))
            pa = build_provider(store.get(cfg_a.id), store, tracker=shared,
                                async_transport=GateTransport())
            pb = build_provider(store.get(cfg_b.id), store, tracker=shared,
                                async_transport=GateTransport())
            outcomes = {}

            async def call(provider, idx):
                try:
                    outcomes[idx] = ("ok", await provider.achat([{"role": "user", "content": "x"}]))
                except Exception as exc:  # noqa: BLE001
                    outcomes[idx] = ("err", exc)

            await asyncio.gather(call(pa, 1), call(pb, 2))
            return outcomes, shared, state["arrived"]

        outcomes, shared, arrived = asyncio.run(run())
        budget_errors = [e for s, e in outcomes.values()
                         if s == "err" and isinstance(e, BudgetExceededError)]
        assert len(budget_errors) == 1, f"expected one budget refusal, got {outcomes}"
        assert arrived == 1
        assert shared.sent_call_count == 1


# ============================================================================
# R2 — connection/model budgets must not mix through the shared tracker
# ============================================================================

class TestR2BudgetScopes:
    def test_connection_budget_counts_only_its_own_connection(self, tmp_path):
        """Connection A (max_calls=1) must not consume connection B's budget."""
        store = make_store(tmp_path)
        cfg_a = store.create(make_cfg(name="conn-a", max_calls=1), api_key="sk-fake")
        cfg_b = store.create(make_cfg(name="conn-b", max_calls=2), api_key="sk-fake")
        shared = CostTracker(budget=BudgetConfig(max_calls=100))
        pa = build_provider(store.get(cfg_a.id), store, tracker=shared,
                            transport=httpx.MockTransport(lambda req: chat_response()))
        pb = build_provider(store.get(cfg_b.id), store, tracker=shared,
                            transport=httpx.MockTransport(lambda req: chat_response()))

        pa.chat([{"role": "user", "content": "hi"}])   # A: 1/1 — exhausted
        pb.chat([{"role": "user", "content": "hi"}])   # B: must NOT see A's limit
        pb.chat([{"role": "user", "content": "hi"}])   # B: 2/2 — exhausted
        with pytest.raises(BudgetExceededError):
            pa.chat([{"role": "user", "content": "hi"}])  # A's own limit
        with pytest.raises(BudgetExceededError):
            pb.chat([{"role": "user", "content": "hi"}])  # B's own limit

    def test_model_budgets_are_independent(self, tmp_path):
        """A spend limit of model m1 (connection 1) must not restrict model
        m2 (connection 2). Each model has a known price on its own
        connection (per R3: a tariff belongs to the concrete model)."""
        store = make_store(tmp_path)
        cfg1 = store.create(make_cfg(name="conn-1", default_model="m1"), api_key="sk-fake")
        cfg2 = store.create(make_cfg(name="conn-2", default_model="m2",
                                     price_input_per_1m=3.0, price_output_per_1m=4.0),
                            api_key="sk-fake")
        shared = CostTracker(budget=BudgetConfig(max_cost_usd=1.0))
        reg = ModelRegistry()
        e1 = reg.add_model(cfg1.id, "m1", max_cost_usd=0.000001)  # tiny limit
        e2 = reg.add_model(cfg2.id, "m2")                          # no model limit
        p1 = build_provider(store.get(cfg1.id), store, tracker=shared, model_entry=e1,
                            transport=httpx.MockTransport(lambda req: chat_response()))
        p2 = build_provider(store.get(cfg2.id), store, tracker=shared, model_entry=e2,
                            transport=httpx.MockTransport(lambda req: chat_response()))
        with pytest.raises(BudgetExceededError):
            p1.chat([{"role": "user", "content": "hi"}])  # m1's own tiny budget
        p2.chat([{"role": "user", "content": "hi"}])      # m2 unaffected
        p2.chat([{"role": "user", "content": "hi"}])      # m2 still unaffected

    def test_rebuild_does_not_duplicate_budgets(self, tmp_path):
        """Building a provider twice for the same connection on one tracker
        must not stack two identical connection budgets."""
        store = make_store(tmp_path)
        cfg = store.create(make_cfg(name="conn-a", max_calls=50), api_key="sk-fake")
        shared = CostTracker(budget=BudgetConfig(max_cost_usd=1.0))
        build_provider(store.get(cfg.id), store, tracker=shared,
                       transport=httpx.MockTransport(lambda req: chat_response()))
        build_provider(store.get(cfg.id), store, tracker=shared,
                       transport=httpx.MockTransport(lambda req: chat_response()))
        budgets = shared.summary()["budgets"]
        assert len(budgets) == 2, f"expected run + ONE connection budget, got {budgets}"


# ============================================================================
# R3 — model override must not inherit another model's price
# ============================================================================

class TestR3ModelPriceBinding:
    def test_chat_model_override_is_refused_not_priced_with_default(self, tmp_path):
        """chat(model='unknown-price-expensive') must not silently reuse the
        bound model's (cheap) tariff. The instance is bound to one model."""
        bodies = []

        def handler(req):
            bodies.append(json.loads(req.content.decode("utf-8")))
            return chat_response()

        provider, _, _ = make_provider(
            tmp_path, handler,
            extra_cfg={"default_model": "cheap", "price_input_per_1m": 1.0,
                       "price_output_per_1m": 2.0},
        )
        with pytest.raises(ProviderError):
            provider.chat([{"role": "user", "content": "hi"}],
                          model="unknown-price-expensive")
        assert bodies == []  # nothing was sent with the foreign price

    def test_achat_model_override_is_refused(self, tmp_path):
        sent = []

        def handler(req):
            sent.append(json.loads(req.content.decode("utf-8")))
            return chat_response()

        async def run():
            provider, _, _ = make_provider(
                tmp_path, handler,
                extra_cfg={"default_model": "cheap"},
            )
            with pytest.raises(ProviderError):
                await provider.achat([{"role": "user", "content": "hi"}],
                                     model="unknown-price-expensive")
        asyncio.run(run())
        assert sent == []  # nothing was sent (and no real network was touched)

    def test_build_with_other_model_gets_unknown_price(self, tmp_path):
        """build_provider(model='other') must not carry the connection's
        declared price over to 'other'; unknown price blocks by default."""
        sent = []

        def handler(req):
            sent.append(req)
            return chat_response()

        store = make_store(tmp_path)
        cfg = store.create(make_cfg(default_model="cheap",
                                    price_input_per_1m=1.0, price_output_per_1m=2.0),
                           api_key="sk-fake")
        provider = build_provider(store.get(cfg.id), store, model="expensive-model",
                                  transport=httpx.MockTransport(handler))
        with pytest.raises(UnknownCostError):
            provider.chat([{"role": "user", "content": "hi"}])
        assert sent == []

    def test_model_entry_with_other_model_id_gets_unknown_price(self, tmp_path):
        sent = []

        def handler(req):
            sent.append(req)
            return chat_response()

        store = make_store(tmp_path)
        cfg = store.create(make_cfg(default_model="cheap",
                                    price_input_per_1m=1.0, price_output_per_1m=2.0),
                           api_key="sk-fake")
        reg = ModelRegistry()
        entry = reg.add_model(cfg.id, "expensive-model")
        provider = build_provider(store.get(cfg.id), store, model_entry=entry,
                                  transport=httpx.MockTransport(handler))
        with pytest.raises(UnknownCostError):
            provider.chat([{"role": "user", "content": "hi"}])
        assert sent == []

    def test_model_and_model_entry_contradiction_refused(self, tmp_path):
        store = make_store(tmp_path)
        cfg = store.create(make_cfg(), api_key="sk-fake")
        reg = ModelRegistry()
        entry = reg.add_model(cfg.id, "model-b")
        with pytest.raises(ValueError):
            build_provider(store.get(cfg.id), store, model="model-a", model_entry=entry,
                           transport=httpx.MockTransport(lambda req: chat_response()))

    def test_disabled_model_not_bypassable_via_model_override(self, tmp_path):
        store = make_store(tmp_path)
        cfg = store.create(make_cfg(default_model="m1"), api_key="sk-fake")
        reg = ModelRegistry()
        reg.add_model(cfg.id, "m1")
        reg.add_model(cfg.id, "disabled-one")
        reg.set_enabled(cfg.id, "disabled-one", False)
        provider = build_provider(store.get(cfg.id), store,
                                  transport=httpx.MockTransport(lambda req: chat_response()))
        with pytest.raises(ProviderError):
            provider.chat([{"role": "user", "content": "hi"}], model="disabled-one")

    def test_http_body_carries_the_bound_model(self, tmp_path):
        bodies = []

        def handler(req):
            bodies.append(json.loads(req.content.decode("utf-8")))
            return chat_response()

        provider, _, _ = make_provider(tmp_path, handler,
                                       extra_cfg={"default_model": "m1"})
        provider.chat([{"role": "user", "content": "hi"}])
        assert bodies and bodies[0]["model"] == "m1"


# ============================================================================
# R4 — unknown-cost policy without a cap; per-attempt accounting on retry
# ============================================================================

class TestR4UnknownAndRetries:
    def test_past_unknown_blocks_next_call_even_without_cost_cap(self, tmp_path):
        """BudgetConfig() has no max_cost_usd, but the unknown-cost policy
        must still apply to the call following an UNKNOWN record."""
        responses = [chat_response(with_usage=False), chat_response(with_usage=True)]
        provider, _, _ = make_provider(tmp_path, lambda req: responses.pop(0))
        provider.chat([{"role": "user", "content": "first"}])   # -> UNKNOWN
        assert provider.tracker.has_unknown_cost is True
        with pytest.raises(UnknownCostError):
            provider.chat([{"role": "user", "content": "second"}])

    def test_each_sent_attempt_is_recorded(self, tmp_path):
        """Retry after a sent-failed attempt: the failed attempt keeps its
        UNKNOWN cost — success of the last attempt does not erase it."""
        calls = []

        def handler(req):
            calls.append(1)
            if len(calls) == 1:
                return httpx.Response(500, json={"error": "boom"})
            return chat_response()

        provider, _, _ = make_provider(
            tmp_path, handler,
            budget=BudgetConfig(max_retries=1, unknown_cost_policy="allow"),
        )
        result = provider.chat([{"role": "user", "content": "hi"}])
        assert result == "ok"
        records = provider.tracker.records
        assert len(records) == 2, f"expected per-attempt records, got {records}"
        first, second = records
        assert first.sent is True and first.success is False
        assert first.cost_state is CostState.UNKNOWN and first.cost_usd is None
        assert second.success is True and second.cost_state is CostState.CONFIRMED
        assert provider.tracker.has_unknown_cost is True
        assert provider.tracker.total_attempts == 2

    def test_retry_refused_after_unknown_attempt_under_block_policy(self, tmp_path):
        """Default policy ('block'): before a retry the unknown-cost policy is
        re-checked — a sent-failed attempt (unknown billing) stops the call."""
        calls = []

        def handler(req):
            calls.append(1)
            return httpx.Response(500, json={"error": "boom"})

        provider, _, _ = make_provider(tmp_path, handler,
                                       budget=BudgetConfig(max_retries=3))
        with pytest.raises(UnknownCostError):
            provider.chat([{"role": "user", "content": "hi"}])
        assert len(calls) == 1, "retry must not be sent under the block policy"


# ============================================================================
# R5 — reservations must be idempotent by identity, not by amount
# ============================================================================

class TestR5ReservationIdentity:
    def test_double_release_keeps_other_reservation(self):
        tracker = CostTracker(budget=BudgetConfig(max_cost_usd=10.0))
        r1 = tracker.preflight(1_000_000, 0, 1.0, 1.0)   # ~$1.0
        r2 = tracker.preflight(1_000_000, 0, 1.0, 1.0)   # ~$1.0
        assert tracker.reserved_cost_usd == pytest.approx(2.0)
        tracker.release_reservation(r1)
        tracker.release_reservation(r1)  # double release of the SAME reservation
        assert tracker.reserved_cost_usd == pytest.approx(1.0), (
            "double release must not consume the OTHER reservation"
        )

    def test_release_after_record_is_noop(self):
        tracker = CostTracker(budget=BudgetConfig(max_cost_usd=10.0))
        r1 = tracker.preflight(1_000_000, 0, 1.0, 1.0)
        r2 = tracker.preflight(1_000_000, 0, 1.0, 1.0)
        tracker.record(UsageRecord(
            provider="p", model="m", role=None, prompt_tokens=1_000_000,
            completion_tokens=0, cost_usd=1.0, latency_seconds=0.1,
            success=True, cost_state=CostState.CONFIRMED,
        ), reservation=r1)
        tracker.release_reservation(r1)  # already finalized by record
        assert tracker.reserved_cost_usd == pytest.approx(1.0)

    def test_equal_amounts_released_in_parallel(self):
        tracker = CostTracker(budget=BudgetConfig(max_cost_usd=100.0))
        reservations = [tracker.preflight(1_000_000, 0, 1.0, 1.0) for _ in range(4)]
        assert tracker.reserved_cost_usd == pytest.approx(4.0)
        errors = []

        def release(res):
            try:
                for _ in range(3):
                    tracker.release_reservation(res)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=release, args=(r,)) for r in reservations]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == []
        assert tracker.reserved_cost_usd == pytest.approx(0.0)


# ============================================================================
# R6 — secrets must not survive in the standard traceback / logging
# ============================================================================

class TestR6SecretInTraceback:
    def _provider(self, tmp_path, handler):
        store = make_store(tmp_path)
        cfg = make_cfg(safe_header_names=["X-Safe-Thing"], max_retries=0)
        cfg = store.create(cfg, api_key=FAKE_KEY,
                           secret_header_values={"x-tenant-token": FAKE_HEADER_SECRET})
        # BOTH transports substituted — async paths never touch the network.
        return build_provider(store.get(cfg.id), store,
                              transport=httpx.MockTransport(handler),
                              async_transport=httpx.MockTransport(handler))

    def _assert_clean(self, exc):
        text = str(exc)
        tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        stream = io.StringIO()
        logger = logging.getLogger("test.rev4.secret")
        logger.propagate = False
        handler = logging.StreamHandler(stream)
        logger.addHandler(handler)
        try:
            logger.exception("call failed", exc_info=exc)
        finally:
            logger.removeHandler(handler)
        for where, blob in (("str(exc)", text), ("traceback", tb), ("logging", stream.getvalue())):
            assert FAKE_KEY not in blob, f"API key leaked into {where}"
            assert FAKE_HEADER_SECRET not in blob, f"secret header leaked into {where}"

    def test_chat_error_chain_is_clean(self, tmp_path):
        def handler(req):
            return httpx.Response(400, json={
                "error": {"message": f"invalid key {FAKE_KEY} token {FAKE_HEADER_SECRET}"}})

        provider = self._provider(tmp_path, handler)
        with pytest.raises(ProviderError) as ei:
            provider.chat([{"role": "user", "content": "hi"}])
        self._assert_clean(ei.value)

    def test_auth_error_chain_is_clean(self, tmp_path):
        def handler(req):
            return httpx.Response(401, json={
                "error": {"message": f"bad key {FAKE_KEY}"}})

        provider = self._provider(tmp_path, handler)
        with pytest.raises(ProviderError) as ei:
            provider.chat([{"role": "user", "content": "hi"}])
        self._assert_clean(ei.value)

    def test_achat_error_chain_is_clean(self, tmp_path):
        def handler(req):
            return httpx.Response(400, json={
                "error": {"message": f"invalid key {FAKE_KEY} token {FAKE_HEADER_SECRET}"}})

        provider = self._provider(tmp_path, handler)

        async def run():
            with pytest.raises(ProviderError) as ei:
                await provider.achat([{"role": "user", "content": "hi"}])
            return ei.value

        self._assert_clean(asyncio.run(run()))

    def test_list_models_error_chain_is_clean(self, tmp_path):
        def handler(req):
            if req.url.path.endswith("/models"):
                return httpx.Response(400, json={
                    "error": {"message": f"no access {FAKE_KEY} {FAKE_HEADER_SECRET}"}})
            return chat_response()

        provider = self._provider(tmp_path, handler)
        with pytest.raises(ProviderError) as ei:
            provider.list_models()
        self._assert_clean(ei.value)

    def test_alist_models_error_chain_is_clean(self, tmp_path):
        def handler(req):
            if req.url.path.endswith("/models"):
                return httpx.Response(400, json={
                    "error": {"message": f"no access {FAKE_KEY} {FAKE_HEADER_SECRET}"}})
            return chat_response()

        provider = self._provider(tmp_path, handler)

        async def run():
            with pytest.raises(ProviderError) as ei:
                await provider.alist_models()
            return ei.value

        self._assert_clean(asyncio.run(run()))


# ============================================================================
# R7 — structurally corrupted stores must fail loudly
# ============================================================================

class TestR7StructuralCorruption:
    def _write(self, tmp_path: Path, data) -> Path:
        store_dir = tmp_path / ".gepa_studio"
        store_dir.mkdir(parents=True, exist_ok=True)
        path = store_dir / "connections.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_entry_without_name_is_corruption_not_gap(self, tmp_path):
        path = self._write(tmp_path, {"broken": {"id": "lost"}})
        store = ConnectionStore(root=tmp_path,
                                secret_store=FileSecretStore(tmp_path / ".gepa_studio" / "secrets.json"))
        with pytest.raises(StoreCorruptedError):
            store.list()
        with pytest.raises(StoreCorruptedError):
            store.get("broken")
        # A later write must NOT silently overwrite the corrupted file.
        with pytest.raises(StoreCorruptedError):
            store.create(make_cfg())
        assert json.loads(path.read_text(encoding="utf-8")) == {"broken": {"id": "lost"}}

    def test_valid_entry_plus_broken_entry_raises(self, tmp_path):
        good = {"id": "good", "name": "good", "provider": "custom",
                "base_url": "https://api.example.com/v1", "default_model": "m1",
                "auth_type": "bearer", "created_at": "t", "updated_at": "t"}
        self._write(tmp_path, {"good": good, "bad": {"name": 42}})
        store = ConnectionStore(root=tmp_path,
                                secret_store=FileSecretStore(tmp_path / ".gepa_studio" / "secrets.json"))
        with pytest.raises(StoreCorruptedError):
            store.list()

    def test_unknown_field_in_record_raises(self, tmp_path):
        good = {"id": "good", "name": "good", "base_url": "https://x/v1",
                "auth_type": "bearer", "future_field": 1}
        self._write(tmp_path, {"good": good})
        store = ConnectionStore(root=tmp_path,
                                secret_store=FileSecretStore(tmp_path / ".gepa_studio" / "secrets.json"))
        with pytest.raises(StoreCorruptedError):
            store.list()

    def test_model_registry_load_is_atomic(self, tmp_path):
        reg = ModelRegistry()
        reg.add_model("c1", "keep-me")
        path = tmp_path / "models.json"
        path.write_text(json.dumps({"version": 1, "models": [
            {"connection_id": "c2", "model_id": "good"},
            {"connection_id": "c2"},  # broken: model_id missing
        ]}), encoding="utf-8")
        with pytest.raises(ValueError):
            reg.load(path)
        # The previously loaded state must survive a failed load untouched.
        assert reg.get("c1", "keep-me") is not None
        assert reg.list_models() [0].model_id == "keep-me"

    def test_model_registry_rejects_non_list_models(self, tmp_path):
        path = tmp_path / "models.json"
        path.write_text(json.dumps({"version": 1, "models": {"c2": "not-a-list"}}),
                        encoding="utf-8")
        reg = ModelRegistry()
        reg.add_model("c1", "keep-me")
        with pytest.raises(ValueError):
            reg.load(path)
        assert reg.get("c1", "keep-me") is not None


# ============================================================================
# R8 — non-Windows must not silently fall back to plaintext
# ============================================================================

class TestR8ExplicitSecretBackend:
    def test_default_store_without_dpapi_requires_explicit_choice(self, tmp_path, monkeypatch):
        from gepa_studio import secrets as secrets_mod
        monkeypatch.setattr(secrets_mod, "_dpapi_available", lambda: False)
        with pytest.raises(SecretStoreError):
            secrets_mod.default_secret_store(tmp_path)

    def test_connection_store_without_backend_raises_when_no_dpapi(self, tmp_path, monkeypatch):
        from gepa_studio import secrets as secrets_mod
        monkeypatch.setattr(secrets_mod, "_dpapi_available", lambda: False)
        with pytest.raises(SecretStoreError):
            ConnectionStore(root=tmp_path)  # no explicit store -> error, not plaintext

    @pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI default")
    def test_windows_default_is_dpapi(self, tmp_path):
        from gepa_studio.secrets import DpapiSecretStore, default_secret_store
        store = default_secret_store(tmp_path)
        assert isinstance(store, DpapiSecretStore)


# ============================================================================
# TI — tmp_path must be allocated directly in the allowed location
# ============================================================================

class TestTmpPathInfrastructure:
    def test_tmp_path_lives_under_project(self, tmp_path):
        assert tmp_path.exists()
        assert tmp_path.resolve().is_relative_to(PROJECT_ROOT.resolve())

    def test_tmp_path_dirs_are_unique(self, tmp_path):
        marker = tmp_path / "marker.txt"
        marker.write_text("x", encoding="utf-8")
        assert marker.exists()
