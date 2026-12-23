"""Revision 4.2 regression tests — output-limit conflict resolution.

The SDK merges extra_body OVER typed parameters PER KEY, while
max_tokens / max_completion_tokens are two spellings of one output limit
that can both remain in the body with different values. The pre-send checks
must see exactly the limits that will hit the wire; conflicting/ambiguous
limits are refused BEFORE sending.

All checks are autonomous: fake keys, httpx.MockTransport (sync+async),
project-local temp dirs, conftest network block. NO live API calls.

Chosen resolution rule (see STAGE_02_REPORT.md, REVISION 4.2):
1. wire value per key = extra_body[key] if the key is present there, else
   the typed value (presence by `in`, never truthiness);
2. explicit null (extra_body null or typed None for max_completion_tokens)
   reaches the body as null — refused (null is not absence);
3. invalid values (bool / non-int / < 1) — refused;
4. both spellings in the body with DIFFERENT values — refused before send
   (which one the provider applies is provider-defined);
5. budget/context checks use the limit that actually remains in the body;
   the provider default (connection max_tokens) is only merged into the body
   when no max_completion_tokens is present.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from test_revision41 import chat_completion_body

from gepa_studio.errors import ProviderError
from gepa_studio.factory import build_provider
from gepa_studio.types import BudgetConfig, BudgetExceededError

SUCCESS_BODY = chat_completion_body(usage={"prompt_tokens": 10, "completion_tokens": 5,
                                           "total_tokens": 15})


def make_provider(tmp_path: Path, *, budget=None, default_max_tokens=None):
    bodies = []

    def handler(req):
        bodies.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(200, json=SUCCESS_BODY)

    from test_revision4 import make_cfg, make_store
    store = make_store(tmp_path)
    cfg = store.create(make_cfg(default_model="cheap", max_tokens=default_max_tokens),
                       api_key="sk-fake")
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
# The confirmed reproduction
# ============================================================================

class TestR42Repro:
    def test_typed_1_eb_99999_refused_before_send(self, tmp_path):
        """THE repro: typed max_completion_tokens=1, extra_body 99999 — the
        checks saw 1 while the wire got 99999. Now refused; MockTransport is
        never called."""
        provider, bodies = make_provider(tmp_path, budget=BudgetConfig(max_completion_tokens=10))
        with pytest.raises(ProviderError):
            provider.chat(
                [{"role": "user", "content": "test"}],
                max_tokens=1,
                max_completion_tokens=1,
                extra_body={"max_completion_tokens": 99999},
            )
        assert bodies == [], "the request must not reach the transport"
        assert provider.tracker.call_count == 0
        assert provider.tracker.in_flight_calls == 0

    def test_repro_async_refused_before_send(self, tmp_path):
        provider, bodies = make_provider(tmp_path, budget=BudgetConfig(max_completion_tokens=10))

        async def run():
            with pytest.raises(ProviderError):
                await provider.achat(
                    [{"role": "user", "content": "test"}],
                    max_tokens=1,
                    max_completion_tokens=1,
                    extra_body={"max_completion_tokens": 99999},
                )

        asyncio.run(run())
        assert bodies == []
        assert provider.tracker.call_count == 0
        assert provider.tracker.in_flight_calls == 0


# ============================================================================
# Per-key resolution: extra_body wins per key (matches the SDK merge)
# ============================================================================

class TestR42PerKeyResolution:
    def test_typed_99999_eb_1_wire_is_1(self, tmp_path):
        """typed=99999, extra_body=1: the wire carries 1 (extra_body wins per
        key) and the check uses 1 — the request goes out."""
        provider, bodies = make_provider(tmp_path, budget=BudgetConfig(max_completion_tokens=10))
        provider.chat([{"role": "user", "content": "test"}],
                      max_completion_tokens=99999,
                      extra_body={"max_completion_tokens": 1})
        assert len(bodies) == 1
        assert bodies[0]["max_completion_tokens"] == 1

    def test_typed_1_eb_99999_max_tokens_spelling_budget_sees_99999(self, tmp_path):
        """max_tokens spelling: named 1, extra_body 99999 — the budget check
        must see the WIRE value (99999), not the named one."""
        provider, bodies = make_provider(tmp_path, budget=BudgetConfig(max_completion_tokens=10))
        with pytest.raises(BudgetExceededError):
            provider.chat([{"role": "user", "content": "test"}],
                          max_tokens=1, extra_body={"max_tokens": 99999})
        assert bodies == []

    def test_eb_max_tokens_reaches_wire_when_budget_fits(self, tmp_path):
        provider, bodies = make_provider(tmp_path, budget=BudgetConfig(max_completion_tokens=100))
        provider.chat([{"role": "user", "content": "test"}],
                      max_tokens=1, extra_body={"max_tokens": 3})
        assert len(bodies) == 1
        assert bodies[0]["max_tokens"] == 3


# ============================================================================
# Both spellings / conflicts
# ============================================================================

class TestR42SpellingConflicts:
    def test_equal_values_ok(self, tmp_path):
        """Both spellings with EQUAL values: allowed, both reach the body."""
        provider, bodies = make_provider(tmp_path)
        provider.chat([{"role": "user", "content": "test"}],
                      max_tokens=5, max_completion_tokens=5)
        assert len(bodies) == 1
        assert bodies[0]["max_tokens"] == 5
        assert bodies[0]["max_completion_tokens"] == 5

    def test_typed_spellings_different_refused(self, tmp_path):
        provider, bodies = make_provider(tmp_path)
        with pytest.raises(ProviderError):
            provider.chat([{"role": "user", "content": "test"}],
                          max_tokens=1, max_completion_tokens=5)
        assert bodies == []

    def test_eb_spellings_different_refused(self, tmp_path):
        provider, bodies = make_provider(tmp_path)
        with pytest.raises(ProviderError):
            provider.chat([{"role": "user", "content": "test"}],
                          extra_body={"max_tokens": 1, "max_completion_tokens": 99999})
        assert bodies == []

    def test_named_vs_eb_spellings_different_refused(self, tmp_path):
        provider, bodies = make_provider(tmp_path)
        with pytest.raises(ProviderError):
            provider.chat([{"role": "user", "content": "test"}],
                          max_tokens=1, extra_body={"max_completion_tokens": 99999})
        assert bodies == []


# ============================================================================
# Conflict with the provider default (connection max_tokens)
# ============================================================================

class TestR42DefaultMaxTokens:
    def test_default_superseded_by_mct_no_artificial_conflict(self, tmp_path):
        """A connection default (max_tokens=5) must not create a conflict
        with an explicit max_completion_tokens: the modern spelling
        supersedes the deprecated one in the body."""
        provider, bodies = make_provider(tmp_path, default_max_tokens=5)
        provider.chat([{"role": "user", "content": "test"}], max_completion_tokens=50)
        assert len(bodies) == 1
        assert bodies[0]["max_completion_tokens"] == 50
        assert "max_tokens" not in bodies[0]  # default NOT merged alongside mct

    def test_budget_check_uses_mct_over_default(self, tmp_path):
        provider, bodies = make_provider(tmp_path, default_max_tokens=5,
                                         budget=BudgetConfig(max_completion_tokens=10))
        with pytest.raises(BudgetExceededError):
            provider.chat([{"role": "user", "content": "test"}], max_completion_tokens=50)
        assert bodies == []

    def test_default_used_when_no_limits(self, tmp_path):
        provider, bodies = make_provider(tmp_path, default_max_tokens=5)
        provider.chat([{"role": "user", "content": "test"}])
        assert len(bodies) == 1
        assert bodies[0]["max_tokens"] == 5

    def test_budget_check_sees_default(self, tmp_path):
        provider, bodies = make_provider(tmp_path, default_max_tokens=50,
                                         budget=BudgetConfig(max_completion_tokens=10))
        with pytest.raises(BudgetExceededError):
            provider.chat([{"role": "user", "content": "test"}])
        assert bodies == []

    def test_eb_max_tokens_overrides_default_in_checks(self, tmp_path):
        provider, bodies = make_provider(tmp_path, default_max_tokens=5,
                                         budget=BudgetConfig(max_completion_tokens=10))
        with pytest.raises(BudgetExceededError):
            provider.chat([{"role": "user", "content": "test"}],
                          extra_body={"max_tokens": 99999})
        assert bodies == []


# ============================================================================
# Presence, null, invalid values (no truthiness anywhere)
# ============================================================================

class TestR42NullAndInvalid:
    @pytest.mark.parametrize("bad_kwargs", [
        {"extra_body": {"max_completion_tokens": 0}},
        {"extra_body": {"max_completion_tokens": -5}},
        {"extra_body": {"max_completion_tokens": True}},
        {"extra_body": {"max_completion_tokens": "99999"}},
        {"extra_body": {"max_completion_tokens": None}},     # explicit null
        {"max_completion_tokens": 0},
        {"max_completion_tokens": None},                      # explicit null -> body null
        {"max_tokens": 0},
        {"max_tokens": -1},
        {"max_tokens": True},
        {"extra_body": {"max_tokens": None}},                 # null wipes the default
        {"extra_body": {"max_tokens": 2.5}},
    ])
    def test_null_and_invalid_refused(self, tmp_path, bad_kwargs):
        provider, bodies = make_provider(tmp_path, default_max_tokens=5)
        with pytest.raises(ProviderError):
            provider.chat([{"role": "user", "content": "test"}], **bad_kwargs)
        assert bodies == [], f"nothing must be sent for {bad_kwargs}"
        assert provider.tracker.call_count == 0
        assert provider.tracker.in_flight_calls == 0

    def test_omitted_is_not_null(self, tmp_path):
        """Omitting max_completion_tokens is absence (works); explicitly
        passing None is null (refused) — distinct handling."""
        provider, bodies = make_provider(tmp_path)
        provider.chat([{"role": "user", "content": "test"}])  # neither present
        assert len(bodies) == 1
        assert "max_tokens" not in bodies[0]
        assert "max_completion_tokens" not in bodies[0]

    def test_async_null_refused(self, tmp_path):
        provider, bodies = make_provider(tmp_path, default_max_tokens=5)

        async def run():
            with pytest.raises(ProviderError):
                await provider.achat([{"role": "user", "content": "test"}],
                                     extra_body={"max_completion_tokens": None})

        asyncio.run(run())
        assert bodies == []

    def test_async_positive_path_wire_body(self, tmp_path):
        provider, bodies = make_provider(tmp_path)
        provider2 = provider  # alias for clarity

        async def run():
            await provider2.achat([{"role": "user", "content": "test"}],
                                  max_completion_tokens=7)

        asyncio.run(run())
        assert len(bodies) == 1
        assert bodies[0]["max_completion_tokens"] == 7
