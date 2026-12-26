"""Build runtime providers from saved connections — revision 4.

Revision 4 fixes (independent review):
- SCOPED BUDGETS: the run budget (external tracker's own budget), the
  connection budget and the model budget apply SIMULTANEOUSLY, each in its
  own scope: the connection budget counts only this connection's records,
  the model budget only this (connection, model) pair. A limit of one
  connection/model can never be consumed by another. Re-building a provider
  for the same connection on one tracker REPLACES the scoped budget instead
  of stacking a duplicate.
- PER-MODEL TARIFF: the connection's declared price belongs to ITS default
  model only. Building with another model (model=... or a model_entry with
  a different id) NEVER inherits that tariff: the factory consults the
  declared per-model catalog (MODEL_PRICES) for known providers, otherwise
  the price is UNKNOWN and paid calls are blocked by the default policy
  until the user explicitly provides a price.
- MODEL BINDING: model=... and model_entry with different model ids are a
  contradiction — refused. Disabled models are refused. The provider
  instance refuses mismatching model overrides at call time, so a disabled
  model or its budget cannot be bypassed by passing another Model ID.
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
from .registry import price_for_model
from .types import BudgetConfig, ProviderConfig


def resolve_model_tariff(
    cfg: ConnectionConfig,
    model_id: str,
    model_entry: Optional[ModelEntry] = None,
) -> tuple[Optional[float], Optional[float], Optional[str], Optional[str]]:
    """Declared (input, output, source, declared_at) tariff for ONE model.

    Order:
    1. saved per-model prices (provider API or declared catalog) on the
       model entry of THIS concrete model;
    2. the connection's declared tariff ONLY for its default model;
    3. declared per-model catalog price_for_model(provider, model_id).

    The default model's connection tariff is NEVER inherited by another
    model; a model without any price keeps (None, None) — unknown cost is
    blocked by the default policy, never treated as free.
    """
    if (
        model_entry is not None
        and model_entry.model_id == model_id
        and model_entry.price_input_per_1m is not None
        and model_entry.price_output_per_1m is not None
    ):
        return (
            model_entry.price_input_per_1m,
            model_entry.price_output_per_1m,
            model_entry.price_source,
            model_entry.price_declared_at,
        )
    if model_id == cfg.default_model:
        # The connection's declared tariff belongs to its default model.
        # Without it the price stays unknown (blocked by the default policy)
        # until the user declares one — a catalog entry is not substituted
        # for the connection's own tariff here.
        if (
            cfg.price_input_per_1m is not None
            and cfg.price_output_per_1m is not None
        ):
            return (
                cfg.price_input_per_1m,
                cfg.price_output_per_1m,
                cfg.price_source,
                cfg.price_declared_at,
            )
        return (None, None, None, None)
    # Another model: never inherit the connection tariff. Consult the
    # declared per-model catalog for known providers; otherwise UNKNOWN.
    catalog_price = price_for_model(cfg.provider, model_id or "")
    if catalog_price is not None:
        return (
            catalog_price.input_per_1m,
            catalog_price.output_per_1m,
            catalog_price.source,
            catalog_price.declared_at,
        )
    return (None, None, None, None)


def build_provider(
    cfg: ConnectionConfig,
    store: ConnectionStore,
    *,
    tracker: Optional[CostTracker] = None,
    model: Optional[str] = None,
    model_entry: Optional[ModelEntry] = None,
    transport=None,
    async_transport=None,
    timeout_override: Optional[float] = None,
) -> OpenAICompatibleProvider:
    """Instantiate a provider from a saved connection.

    Budgets that apply simultaneously (each in its own scope):
    1. the external/run tracker's own budget (if a tracker is passed) —
       run scope: everything the tracker sees;
    2. the connection budget (cfg.max_cost_usd / max_calls / timeout /
       retries) — connection scope: only this connection_id;
    3. the model budget (model_entry.max_cost_usd) — model scope: only this
       (connection_id, model_id) pair.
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
        if model is not None and model_entry.model_id != model:
            raise ValueError(
                f"Contradiction: model='{model}' but model_entry is for "
                f"'{model_entry.model_id}'. The model id, its tariff, limit "
                f"and status must be resolved together."
            )
    effective_model = (
        model
        or (model_entry.model_id if model_entry else None)
        or cfg.default_model
    )

    # --- Tariff for the CONCRETE model (declared, not verified billing) ---
    price_input, price_output, price_source, price_declared_at = resolve_model_tariff(
        cfg, effective_model or "", model_entry
    )

    # --- Context window for the CONCRETE model ---
    # The model's own context_window (from the provider API / catalog) goes
    # to the provider pre-send check; the connection-level value is only a
    # fallback when the model itself does not report one.
    context_window = (
        model_entry.context_window
        if model_entry is not None and model_entry.context_window is not None
        else cfg.context_window
    )

    # --- Budgets: run + connection + model, scoped, no duplicates ---
    # The unknown-cost policy of auto-created scoped budgets follows the run
    # tracker's policy when one is passed (predictable opt-in), otherwise
    # the safe default "block".
    policy = tracker.budget.unknown_cost_policy if tracker is not None else "block"
    # PATCH may clear optional connection fields (explicit null); BudgetConfig
    # rejects None for these, so fall back to documented defaults here
    # (coordination note from the stabilization block).
    effective_timeout = (
        float(timeout_override)
        if timeout_override is not None
        else (60.0 if cfg.timeout_seconds is None else cfg.timeout_seconds)
    )
    connection_budget = BudgetConfig(
        max_cost_usd=cfg.max_cost_usd,
        max_calls=cfg.max_calls,
        timeout_seconds=effective_timeout,
        max_retries=3 if cfg.max_retries is None else cfg.max_retries,
        unknown_cost_policy=policy,
        scope_connection_id=cfg.id,
    )
    if tracker is None:
        tracker = CostTracker(budget=connection_budget)
    else:
        # External tracker keeps its own (run) budget; the connection budget
        # is ATTACHED in its own scope — both apply simultaneously, and
        # re-building replaces (not duplicates) the same-scope budget.
        tracker.add_budget(connection_budget)
    if model_entry is not None and model_entry.max_cost_usd is not None:
        tracker.add_budget(BudgetConfig(
            max_cost_usd=model_entry.max_cost_usd,
            unknown_cost_policy=policy,
            scope_connection_id=cfg.id,
            scope_model_id=model_entry.model_id,
        ))

    # Resolve secret header values from the SecretStore (memory only).
    secret_header_values = store.get_secret_headers(cfg.id)

    config = ProviderConfig(
        name=cfg.name,
        base_url=cfg.base_url,
        default_model=effective_model,
        capabilities=cfg.capability_set(),
        price_input_per_1m=price_input,
        price_output_per_1m=price_output,
        price_source=price_source,
        price_declared_at=price_declared_at,
        auth_style=cfg.auth_type.value,
        default_headers=dict(cfg.extra_headers),
        auth_header_name=cfg.auth_header_name,
        context_window=context_window,
        notes="Built from saved connection " + cfg.id,
    )
    return OpenAICompatibleProvider(
        config,
        api_key=store.get_api_key(cfg.id),
        model=effective_model,
        base_url=cfg.base_url,
        budget=connection_budget,
        tracker=tracker,
        extra_headers=cfg.extra_headers,
        secret_header_values=secret_header_values,
        default_temperature=cfg.temperature,
        default_max_tokens=cfg.max_tokens,
        context_window=context_window,
        transport=transport,
        async_transport=async_transport,
        connection_id=cfg.id,
    )
