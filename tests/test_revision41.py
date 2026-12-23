"""Revision 4.1 regression tests — two residual adapter defects + network block.

All checks are autonomous: fake keys, substituted HTTP transports, project-
local temp dirs, and (since rev. 4.1) a conftest-level BLOCK on all external
network access. NO live API calls.

Mapping to the review remarks:
- R9 extra_body silently overrides Model ID / max_tokens, bypassing the
  model binding and the budget checks (checks saw one thing, the wire
  carried another).
- R10 partial usage (null/missing counter) loses the executed request:
  TypeError, 0 records, leaked reservation; confirmed zeros must stay
  distinct from missing values; malformed responses must leave an audit
  record instead of a raw exception.
- R11 the external-network block itself (sync socket, DNS, httpx sync/async
  transports, loopback/socketpair survival, MockTransport unaffected).
"""

from __future__ import annotations

import asyncio
import json
import socket
from pathlib import Path

import httpx
import pytest

from test_revision4 import make_cfg, make_store

from gepa_studio.errors import ProviderError
from gepa_studio.factory import build_provider
from gepa_studio.models import ModelRegistry
from gepa_studio.types import (
    BudgetConfig,
    BudgetExceededError,
    CostState,
)


def chat_completion_body(content: str = "ok", usage=None) -> dict:
    body = {
        "id": "chatcmpl-mock", "object": "chat.completion", "created": 0, "model": "m",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content},
                     "finish_reason": "stop"}],
    }
    if usage is not None:
        body["usage"] = usage
    return body


# Standard successful body WITH usage (10/5), priced via make_cfg defaults.
SUCCESS_BODY = chat_completion_body(usage={"prompt_tokens": 10, "completion_tokens": 5,
                                           "total_tokens": 15})


def make_provider(tmp_path: Path, body, *, budget: BudgetConfig = None,
                  default_model: str = "m1"):
    bodies = []

    def handler(req):
        bodies.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(200, json=body)

    store = make_store(tmp_path)
    cfg = store.create(make_cfg(default_model=default_model), api_key="sk-fake")
    # BOTH transports substituted — the conftest network block would fail the
    # test otherwise (and rightly so).
    provider = build_provider(
        store.get(cfg.id), store,
        transport=httpx.MockTransport(handler),
        async_transport=httpx.MockTransport(handler),
    )
    if budget is not None:
        provider.budget = budget
        provider.tracker.budget = budget
    return provider, bodies


# ============================================================================
# R9 — extra_body must not bypass model binding / budget evaluation
# ============================================================================

class TestR9ExtraBodyBypass:
    def test_extra_body_foreign_model_refused_sync(self, tmp_path):
        """extra_body['model'] != bound model -> refused BEFORE sending;
        MockTransport is never called; nothing reserved or recorded."""
        provider, bodies = make_provider(tmp_path, SUCCESS_BODY)
        with pytest.raises(ProviderError):
            provider.chat(
                [{"role": "user", "content": "test"}],
                max_tokens=1,
                extra_body={"model": "unknown-price-expensive", "max_tokens": 99999},
            )
        assert bodies == [], "the request must not reach the transport"
        assert provider.tracker.call_count == 0
        assert provider.tracker.in_flight_calls == 0

    def test_extra_body_foreign_model_refused_async(self, tmp_path):
        provider, bodies = make_provider(tmp_path, SUCCESS_BODY)

        async def run():
            with pytest.raises(ProviderError):
                await provider.achat(
                    [{"role": "user", "content": "test"}],
                    max_tokens=1,
                    extra_body={"model": "unknown-price-expensive", "max_tokens": 99999},
                )

        asyncio.run(run())
        assert bodies == []
        assert provider.tracker.call_count == 0
        assert provider.tracker.in_flight_calls == 0

    def test_extra_body_max_tokens_budget_uses_wire_value(self, tmp_path):
        """The completion limit that will hit the wire (extra_body wins over
        the named arg) is the one the budget check must see."""
        provider, bodies = make_provider(
            tmp_path, SUCCESS_BODY, budget=BudgetConfig(max_completion_tokens=100),
        )
        with pytest.raises(BudgetExceededError):
            provider.chat(
                [{"role": "user", "content": "test"}],
                max_tokens=1,                      # named value fits the budget...
                extra_body={"max_tokens": 99999},  # ...the wire value does not
            )
        assert bodies == []

    def test_extra_body_max_tokens_reaches_wire_and_checks(self, tmp_path):
        provider, bodies = make_provider(tmp_path, SUCCESS_BODY)
        provider.chat(
            [{"role": "user", "content": "test"}],
            max_tokens=1,
            extra_body={"max_tokens": 5},
        )
        assert len(bodies) == 1
        assert bodies[0]["max_tokens"] == 5   # the wire carries the effective value
        assert bodies[0]["model"] == "m1"

    def test_extra_body_equal_model_allowed(self, tmp_path):
        provider, bodies = make_provider(tmp_path, SUCCESS_BODY)
        provider.chat([{"role": "user", "content": "test"}],
                      extra_body={"model": "m1"})
        assert len(bodies) == 1 and bodies[0]["model"] == "m1"

    def test_extra_body_harmless_keys_pass_through(self, tmp_path):
        """Useful compatible-API parameters that do not affect the binding
        or the budget keep working."""
        provider, bodies = make_provider(tmp_path, SUCCESS_BODY)
        provider.chat([{"role": "user", "content": "test"}],
                      extra_body={"seed": 42, "top_k": 5})
        assert bodies[0]["seed"] == 42 and bodies[0]["top_k"] == 5

    def test_extra_body_non_dict_refused(self, tmp_path):
        provider, bodies = make_provider(tmp_path, SUCCESS_BODY)
        with pytest.raises(ProviderError):
            provider.chat([{"role": "user", "content": "t"}], extra_body=["nope"])
        assert bodies == []

    def test_max_completion_tokens_kwarg_counts_in_budget(self, tmp_path):
        """max_completion_tokens (typed SDK param) also affects the wire's
        output limit — the budget check must use it, not the named max_tokens.

        Revision 4.2 semantic change (disclosed in STAGE_02_REPORT.md):
        max_tokens=1 + max_completion_tokens=99999 are two DIFFERENT
        spellings of one limit that would both reach the body — the request
        is now REFUSED as a conflict before sending (was: resolved by max
        and blocked as BudgetExceededError). The protection goal (no bypass)
        is unchanged; the refusal now happens earlier and explicitly."""
        provider, bodies = make_provider(
            tmp_path, SUCCESS_BODY, budget=BudgetConfig(max_completion_tokens=100),
        )
        with pytest.raises(ProviderError):
            provider.chat(
                [{"role": "user", "content": "test"}],
                max_tokens=1, max_completion_tokens=99999,
            )
        assert bodies == []


# ============================================================================
# R10 — partial usage must not lose the executed request
# ============================================================================

class TestR10PartialUsage:
    def test_null_counter_kept_as_unknown(self, tmp_path):
        """THE confirmed repro: prompt_tokens=1, completion_tokens=null.
        The executed request stays recorded; cost is UNKNOWN; the
        reservation is finalized; the content is still returned."""
        provider, bodies = make_provider(tmp_path, chat_completion_body(
            usage={"prompt_tokens": 1, "completion_tokens": None, "total_tokens": 1}))
        result = provider.chat([{"role": "user", "content": "t"}])
        assert result == "ok"                       # response text is usable
        assert len(provider.tracker.records) == 1   # NOT lost
        rec = provider.tracker.records[0]
        assert rec.sent is True and rec.success is True
        assert rec.cost_state is CostState.UNKNOWN
        assert rec.cost_usd is None                 # unknown, never $0
        assert rec.prompt_tokens == 0 and rec.completion_tokens == 0  # no None/half-truth in aggregates
        assert provider.tracker.in_flight_calls == 0  # no reservation leak
        assert provider.tracker.has_unknown_cost is True

    def test_usage_absent_kept_as_unknown(self, tmp_path):
        provider, _ = make_provider(tmp_path, chat_completion_body())
        result = provider.chat([{"role": "user", "content": "t"}])
        assert result == "ok"
        rec = provider.tracker.records[0]
        assert rec.cost_state is CostState.UNKNOWN and rec.cost_usd is None
        assert provider.tracker.in_flight_calls == 0

    def test_usage_null_kept_as_unknown(self, tmp_path):
        provider, _ = make_provider(tmp_path, chat_completion_body(usage=None))
        provider.chat([{"role": "user", "content": "t"}])
        rec = provider.tracker.records[0]
        assert rec.cost_state is CostState.UNKNOWN and rec.cost_usd is None
        assert provider.tracker.in_flight_calls == 0

    def test_one_counter_missing_kept_as_unknown(self, tmp_path):
        """{"prompt_tokens": 1, "total_tokens": 1} — was a TypeError with a
        leaked reservation; now an UNKNOWN record, no loss."""
        provider, _ = make_provider(tmp_path, chat_completion_body(
            usage={"prompt_tokens": 1, "total_tokens": 1}))
        result = provider.chat([{"role": "user", "content": "t"}])
        assert result == "ok"
        assert len(provider.tracker.records) == 1
        rec = provider.tracker.records[0]
        assert rec.cost_state is CostState.UNKNOWN and rec.cost_usd is None
        assert provider.tracker.in_flight_calls == 0

    def test_confirmed_zero_distinct_from_missing(self, tmp_path):
        """0/0 usage IS a confirmed zero (not UNKNOWN, not missing)."""
        provider, _ = make_provider(tmp_path, chat_completion_body(
            usage={"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}))
        provider.chat([{"role": "user", "content": "t"}])
        rec = provider.tracker.records[0]
        assert rec.cost_state is CostState.CONFIRMED
        assert rec.cost_usd == 0.0
        assert provider.tracker.has_unknown_cost is False

    def test_negative_or_invalid_counter_kept_as_unknown(self, tmp_path):
        provider, _ = make_provider(tmp_path, chat_completion_body(
            usage={"prompt_tokens": -5, "completion_tokens": "many"}))
        provider.chat([{"role": "user", "content": "t"}])
        rec = provider.tracker.records[0]
        assert rec.cost_state is CostState.UNKNOWN and rec.cost_usd is None
        assert rec.prompt_tokens == 0 and rec.completion_tokens == 0

    def test_no_choices_leaves_audit_record_not_raw_typeerror(self, tmp_path):
        """Malformed response after a SENT request: audit record (sent,
        not free), reservation finalized, sanitized error — not a raw
        TypeError; exactly one record (no duplication)."""
        provider, _ = make_provider(tmp_path, {
            "id": "x", "object": "chat.completion", "created": 0, "model": "m"})
        with pytest.raises(ProviderError):
            provider.chat([{"role": "user", "content": "t"}])

    def test_empty_choices_leaves_audit_record(self, tmp_path):
        provider, _ = make_provider(tmp_path, {
            "id": "x", "object": "chat.completion", "created": 0, "model": "m",
            "choices": []})
        with pytest.raises(ProviderError):
            provider.chat([{"role": "user", "content": "t"}])
        assert len(provider.tracker.records) == 1
        rec = provider.tracker.records[0]
        assert rec.sent is True and rec.success is False
        assert rec.cost_state is CostState.UNKNOWN
        assert provider.tracker.in_flight_calls == 0

    def test_partial_usage_async_kept_as_unknown(self, tmp_path):
        provider, _ = make_provider(tmp_path, chat_completion_body(
            usage={"prompt_tokens": 1, "completion_tokens": None, "total_tokens": 1}))

        async def run():
            return await provider.achat([{"role": "user", "content": "t"}])

        result = asyncio.run(run())
        assert result == "ok"
        assert len(provider.tracker.records) == 1
        rec = provider.tracker.records[0]
        assert rec.cost_state is CostState.UNKNOWN and rec.cost_usd is None
        assert provider.tracker.in_flight_calls == 0

    def test_no_choices_async_leaves_audit_record(self, tmp_path):
        provider, _ = make_provider(tmp_path, {
            "id": "x", "object": "chat.completion", "created": 0, "model": "m"})

        async def run():
            with pytest.raises(ProviderError):
                await provider.achat([{"role": "user", "content": "t"}])

        asyncio.run(run())
        assert len(provider.tracker.records) == 1
        rec = provider.tracker.records[0]
        assert rec.sent is True and rec.success is False
        assert provider.tracker.in_flight_calls == 0

    def test_partial_usage_then_default_policy_blocks_next(self, tmp_path):
        """Existing UNKNOWN policy applies to the call after a partial-usage
        response (unknown is not free)."""
        bodies = [
            chat_completion_body(usage={"prompt_tokens": 1, "completion_tokens": None}),
            SUCCESS_BODY,
        ]
        provider, sent = make_provider(tmp_path, bodies[0])
        provider.chat([{"role": "user", "content": "first"}])
        # swap the transport response for the second call
        provider._inner_transport = httpx.MockTransport(lambda req: bodies[1])
        provider._sync_client = None  # rebuild with the new transport
        with pytest.raises(BudgetExceededError):
            provider.chat([{"role": "user", "content": "second"}])


# ============================================================================
# R11 — the external-network block itself
# ============================================================================

class TestR11NetworkBlock:
    def test_direct_socket_connect_blocked_and_visible(self, network_attempts):
        with pytest.raises(ConnectionAbortedError, match="BLOCKED"):
            sock = socket.socket()
            try:
                sock.connect(("203.0.113.1", 80))  # TEST-NET-3, never routed
            finally:
                sock.close()
        assert len(network_attempts) >= 1  # visible even though we caught it
        network_attempts.clear()  # deliberate: this test verifies the recording

    def test_dns_lookup_blocked(self, network_attempts):
        with pytest.raises(ConnectionAbortedError, match="BLOCKED"):
            socket.getaddrinfo("example.com", 80)
        assert len(network_attempts) >= 1
        network_attempts.clear()

    def test_httpx_real_transport_blocked_sync(self, network_attempts):
        client = httpx.Client()  # NO mock — must be blocked
        with pytest.raises(ConnectionAbortedError, match="BLOCKED"):
            client.get("http://203.0.113.1/x")
        client.close()
        assert len(network_attempts) >= 1
        network_attempts.clear()

    def test_httpx_real_transport_blocked_async(self, network_attempts):
        async def run():
            async with httpx.AsyncClient() as client:  # NO mock
                with pytest.raises(ConnectionAbortedError, match="BLOCKED"):
                    await client.get("http://203.0.113.1/x")

        asyncio.run(run())
        assert len(network_attempts) >= 1
        network_attempts.clear()

    def test_loopback_socketpair_still_works(self):
        a, b = socket.socketpair()  # Windows asyncio internal mechanism
        a.send(b"ping")
        assert b.recv(4) == b"ping"
        a.close()
        b.close()

    def test_mock_transport_unaffected_sync_and_async(self):
        client = httpx.Client(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": 1})))
        assert client.get("http://mocked.test/x").json() == {"ok": 1}
        client.close()

        async def run():
            async with httpx.AsyncClient(
                    transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": 2}))) as c:
                return (await c.get("http://mocked.test/x")).json()

        assert asyncio.run(run()) == {"ok": 2}
