"""Build runtime providers from saved connections.

This is the execution path for BOTH preconfigured providers and Custom API
Provider connections: a ConnectionConfig (created/edited/deleted via
ConnectionStore, e.g. from the future UI) is turned into a live
OpenAICompatibleProvider with its own key, headers, limits and metering.

Custom API is an additive mechanism: connections are independent objects in
the store, not env-var overrides of built-in providers.
"""

from __future__ import annotations

from typing import Optional

from .connections import ConnectionConfig, ConnectionStore
from .pricing import CostTracker
from .providers.openai_compatible import OpenAICompatibleProvider
from .types import AuthType, BudgetConfig, ProviderConfig


def build_provider(
    cfg: ConnectionConfig,
    store: ConnectionStore,
    *,
    tracker: Optional[CostTracker] = None,
    model: Optional[str] = None,
) -> OpenAICompatibleProvider:
    """Instantiate a provider from a saved connection (key pulled from SecretStore)."""
    if not cfg.enabled:
        raise ValueError(f"Connection '{cfg.name}' is disabled")
    api_key = store.get_api_key(cfg.id)
    budget = BudgetConfig(
        max_cost_usd=cfg.max_cost_usd,
        max_calls=cfg.max_calls,
        timeout_seconds=cfg.timeout_seconds,
        max_retries=cfg.max_retries,
    )
    tracker = tracker or CostTracker(budget=budget)
    config = ProviderConfig(
        name=cfg.name,
        base_url=cfg.base_url,
        default_model=cfg.default_model,
        capabilities=cfg.capability_set(),
        price_input_per_1m=cfg.price_input_per_1m,
        price_output_per_1m=cfg.price_output_per_1m,
        auth_style=cfg.auth_type.value,
        default_headers=dict(cfg.extra_headers),
        auth_header_name=cfg.auth_header_name,
        notes="Built from saved connection " + cfg.id,
    )
    return OpenAICompatibleProvider(
        config,
        api_key=api_key,
        model=model or cfg.default_model,
        base_url=cfg.base_url,
        budget=budget,
        tracker=tracker,
        extra_headers=cfg.extra_headers,
        default_temperature=cfg.temperature,
        default_max_tokens=cfg.max_tokens,
    )
