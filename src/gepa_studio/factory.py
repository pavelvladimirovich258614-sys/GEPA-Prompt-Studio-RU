"""Build runtime providers from saved connections — revision 3.

Revision 3 fixes:
- COMBINED BUDGETS: the run budget (external tracker), the connection budget
  and the model budget apply SIMULTANEOUSLY. Passing an external tracker
  never cancels the connection/model budgets: they are attached to the
  tracker as extra_budgets, and every check iterates all of them.
- MODEL INTEGRATION: build_provider(..., model_entry=...) refuses disabled
  models and attaches the model's own spend limit as an extra budget.
- CONTEXT WINDOW: ConnectionConfig.context_window is passed to the provider,
  which performs an APPROXIMATE pre-send check (estimated tokens, ~4
  chars/token — flagged as estimate, not a guarantee).
- SECRET HEADERS: secret header values are resolved from the SecretStore at
  build time and held in memory only; configs keep references, not values.
"""

from __future__ import annotations

from typing import Optional

from .connections import ConnectionConfig, ConnectionStore
from .models import ModelEntry
from .pricing import CostTracker
from .providers.openai_compatible import OpenAICompatibleProvider
from .types import AuthType, BudgetConfig, ProviderConfig


def build_provider(
    cfg: ConnectionConfig,
    store: ConnectionStore,
    *,
    tracker: Optional[CostTracker] = None,
    model: Optional[str] = None,
    model_entry: Optional[ModelEntry] = None,
    transport=None,
    async_transport=None,
) -> OpenAICompatibleProvider:
    """Instantiate a provider from a saved connection.

    Budgets that apply simultaneously:
    1. the external/run tracker's own budget (if a tracker is passed),
    2. the connection budget (cfg.max_cost_usd / max_calls / timeout / retries),
    3. the model budget (model_entry.max_cost_usd), when a model entry is given.
    """
    if not cfg.enabled:
        raise ValueError(f"Connection '{cfg.name}' is disabled")
    if model_entry is not None:
        if not model_entry.enabled:
            raise ValueError(
                f"Model '{model_entry.model_id}' is disabled; execution forbidden"
            )
        if model_entry.connection_id != cfg.id:
            raise ValueError(
                f"Model entry belongs to connection '{model_entry.connection_id}', "
                f"not '{cfg.id}'"
            )
    api_key = store.get_api_key(cfg.id)
    connection_budget = BudgetConfig(
        max_cost_usd=cfg.max_cost_usd,
        max_calls=cfg.max_calls,
        timeout_seconds=cfg.timeout_seconds,
        max_retries=cfg.max_retries,
    )
    if tracker is None:
        tracker = CostTracker(budget=connection_budget)
    else:
        # External tracker keeps its own (run) budget; the connection budget
        # is ATTACHED, not replaced — both apply simultaneously.
        tracker.add_budget(connection_budget)
    if model_entry is not None and model_entry.max_cost_usd is not None:
        tracker.add_budget(BudgetConfig(max_cost_usd=model_entry.max_cost_usd))

    # Resolve secret header values from the SecretStore (memory only).
    secret_header_values = store.get_secret_headers(cfg.id)

    config = ProviderConfig(
        name=cfg.name,
        base_url=cfg.base_url,
        default_model=cfg.default_model,
        capabilities=cfg.capability_set(),
        price_input_per_1m=cfg.price_input_per_1m,
        price_output_per_1m=cfg.price_output_per_1m,
        price_source=cfg.price_source,
        price_declared_at=cfg.price_declared_at,
        auth_style=cfg.auth_type.value,
        default_headers=dict(cfg.extra_headers),
        auth_header_name=cfg.auth_header_name,
        context_window=cfg.context_window,
        notes="Built from saved connection " + cfg.id,
    )
    return OpenAICompatibleProvider(
        config,
        api_key=api_key,
        model=model or (model_entry.model_id if model_entry else None) or cfg.default_model,
        base_url=cfg.base_url,
        budget=connection_budget,
        tracker=tracker,
        extra_headers=cfg.extra_headers,
        secret_header_values=secret_header_values,
        default_temperature=cfg.temperature,
        default_max_tokens=cfg.max_tokens,
        context_window=cfg.context_window,
        transport=transport,
        async_transport=async_transport,
    )
