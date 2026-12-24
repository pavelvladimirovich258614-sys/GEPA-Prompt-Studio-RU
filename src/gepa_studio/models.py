"""Model registry — revision 3: working integration, safe failover, persistence.

Revision 3 fixes:
- FAILOVER REWORK: request_failover() first selects the concrete fallback
  model (enabled, not the source model), THEN evaluates that model's price
  via the injected price lookup. External claims like fallback_is_paid=False
  are no longer trusted. Unknown price is treated as NOT free: automatic
  failover to a paid OR unknown-price model is denied by default. Explicit
  approval must name the exact model being switched to
  (approved_model_id), so approval applies to a specific switch only.
- No hidden failover exists in the adapter or retry logic (verified by
  design: the adapter never calls ModelRegistry).
- PERSISTENCE: save()/load() persist models, roles, primary/fallback and
  limits across restarts (atomic JSON write; corrupted file raises instead
  of silently resetting).
- GET /models import marks entries added_manually=False and leaves
  availability UNKNOWN — importing a list never confirms generation.
"""

from __future__ import annotations

import json
import os
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Callable, Optional

from .types import ModelRole


class Availability(str, Enum):
    """Model availability — UNKNOWN until a real live check verifies it."""

    UNKNOWN = "unknown"          # never checked
    AVAILABLE = "available"      # verified by a real call
    UNAVAILABLE = "unavailable"  # verified absent/failed by a real call


class FailoverNotAllowedError(RuntimeError):
    """Automatic failover to a paid/unknown-price fallback without approval."""


# Price lookup signature: (connection_id, model_id) -> Optional[tuple[input_per_1m, output_per_1m]]
# None = price unknown. Injected so the registry never guesses prices.
PriceLookup = Callable[[str, str], Optional[tuple[float, float]]]


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class FailoverPolicy:
    """Failover safety policy (default deny for paid/unknown-price targets)."""

    allow_automatic_paid_failover: bool = False

    def check(self, *, target_price_known: bool, target_is_paid: bool,
              approved_for_model: bool) -> None:
        if approved_for_model:
            return  # explicit approval for THIS model switch
        if not target_price_known:
            raise FailoverNotAllowedError(
                "Failover target has UNKNOWN price; unknown is not free. "
                "Automatic failover denied without explicit user approval."
            )
        if target_is_paid and not self.allow_automatic_paid_failover:
            raise FailoverNotAllowedError(
                "Automatic failover to a PAID model is forbidden without "
                "explicit user approval (owner requirement)."
            )


def _validate_context_window(value, *, field_name: str = "context_window") -> Optional[int]:
    """Per-model context window: positive int or None (not reported)."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field_name} must be a positive integer or None")
    return value


def _validate_optional_price(value, name: str) -> Optional[float]:
    """Per-model declared price per 1M tokens: finite number >= 0 or None."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or math.isnan(value) or math.isinf(value) or value < 0:
        raise ValueError(f"{name} must be a finite number >= 0 or None")
    return float(value)


@dataclass
class ModelEntry:
    """One model attached to a connection.

    Metadata fields (context_window, prices, capabilities, metadata) belong
    to THIS concrete model only and are never inherited from another model
    or from the connection-level default model. All new fields are optional
    so older models.json files load unchanged.
    """

    connection_id: str
    model_id: str
    enabled: bool = True
    is_primary: bool = False
    is_fallback: bool = False
    roles: set[ModelRole] = field(default_factory=set)
    availability: Availability = Availability.UNKNOWN
    added_manually: bool = True
    max_cost_usd: Optional[float] = None  # per-model spend limit (enforced via factory)
    last_checked_at: Optional[str] = None
    # --- per-model metadata (reported by the provider API or catalog) ---
    context_window: Optional[int] = None
    context_source: Optional[str] = None
    price_input_per_1m: Optional[float] = None
    price_output_per_1m: Optional[float] = None
    price_source: Optional[str] = None
    price_declared_at: Optional[str] = None
    capabilities: list[str] = field(default_factory=list)
    metadata: dict = field(default_factory=dict)

    def public_dict(self) -> dict:
        return {
            "connection_id": self.connection_id,
            "model_id": self.model_id,
            "enabled": self.enabled,
            "is_primary": self.is_primary,
            "is_fallback": self.is_fallback,
            "roles": sorted(r.value for r in self.roles),
            "availability": self.availability.value,
            "added_manually": self.added_manually,
            "max_cost_usd": self.max_cost_usd,
            "last_checked_at": self.last_checked_at,
            "context_window": self.context_window,
            "context_source": self.context_source,
            "price_input_per_1m": self.price_input_per_1m,
            "price_output_per_1m": self.price_output_per_1m,
            "price_source": self.price_source,
            "price_declared_at": self.price_declared_at,
            "capabilities": list(self.capabilities),
            "metadata": dict(self.metadata),
        }

    def to_dict(self) -> dict:
        d = self.public_dict()
        d["roles"] = sorted(r.value for r in self.roles)
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "ModelEntry":
        capabilities = d.get("capabilities") or []
        if not isinstance(capabilities, list) or any(
            not isinstance(item, str) for item in capabilities
        ):
            raise ValueError("capabilities must be a list of strings")
        metadata = d.get("metadata") or {}
        if not isinstance(metadata, dict):
            raise ValueError("metadata must be an object")
        return cls(
            connection_id=d["connection_id"],
            model_id=d["model_id"],
            enabled=bool(d.get("enabled", True)),
            is_primary=bool(d.get("is_primary", False)),
            is_fallback=bool(d.get("is_fallback", False)),
            roles={ModelRole(r) for r in d.get("roles", [])},
            availability=Availability(d.get("availability", "unknown")),
            added_manually=bool(d.get("added_manually", True)),
            max_cost_usd=d.get("max_cost_usd"),
            last_checked_at=d.get("last_checked_at"),
            context_window=_validate_context_window(d.get("context_window")),
            context_source=d.get("context_source"),
            price_input_per_1m=_validate_optional_price(
                d.get("price_input_per_1m"), "price_input_per_1m"
            ),
            price_output_per_1m=_validate_optional_price(
                d.get("price_output_per_1m"), "price_output_per_1m"
            ),
            price_source=d.get("price_source"),
            price_declared_at=d.get("price_declared_at"),
            capabilities=list(capabilities),
            metadata=dict(metadata),
        )


class ModelRegistry:
    """Model registry with persistence and price-aware failover."""

    def __init__(
        self,
        failover_policy: Optional[FailoverPolicy] = None,
        price_lookup: Optional[PriceLookup] = None,
        storage_path: Optional[Path] = None,
    ):
        self._models: dict[tuple[str, str], ModelEntry] = {}
        self.failover_policy = failover_policy or FailoverPolicy()
        # Injected price lookup; default = everything unknown (safe default).
        self._price_lookup: PriceLookup = price_lookup or (lambda cid, mid: None)
        self.storage_path = storage_path
        if storage_path is not None and storage_path.exists():
            self.load(storage_path)

    @staticmethod
    def _key(connection_id: str, model_id: str) -> tuple[str, str]:
        return (connection_id, model_id)

    # ------------------------------------------------------------------
    # Persistence (atomic; corrupted file raises, never silently resets)
    # ------------------------------------------------------------------

    def save(self, path: Optional[Path] = None) -> Path:
        path = path or self.storage_path
        if path is None:
            raise ValueError("no storage path configured")
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "version": 1,
            "saved_at": _utcnow(),
            "models": [e.to_dict() for e in self._models.values()],
        }
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)  # atomic on POSIX and Windows
        return path

    def load(self, path: Optional[Path] = None) -> None:
        """Load the registry from disk (revision 4: validate-then-swap).

        The new data is FULLY validated into a separate dict first; the
        current in-memory state is replaced only after every entry parsed
        successfully. A corrupted entry raises and leaves the existing
        registry untouched (no partially cleared state).
        """
        path = path or self.storage_path
        if path is None:
            raise ValueError("no storage path configured")
        raw = path.read_text(encoding="utf-8")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"Model registry file '{path}' is corrupted: {exc}. "
                f"Refusing to silently reset the registry."
            ) from exc
        if not isinstance(data, dict) or "models" not in data:
            raise ValueError(f"Model registry file '{path}' has unexpected structure")
        models_raw = data["models"]
        if not isinstance(models_raw, list):
            raise ValueError(
                f"Model registry file '{path}': 'models' must be a list, "
                f"got {type(models_raw).__name__}"
            )
        new_models: dict[tuple[str, str], ModelEntry] = {}
        for i, d in enumerate(models_raw):
            if not isinstance(d, dict):
                raise ValueError(
                    f"Model registry file '{path}': entry #{i} is not an object"
                )
            try:
                entry = ModelEntry.from_dict(d)
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(
                    f"Model registry file '{path}': entry #{i} is invalid: {exc}"
                ) from exc
            key = self._key(entry.connection_id, entry.model_id)
            if key in new_models:
                raise ValueError(
                    f"Model registry file '{path}': duplicate entry for {key}"
                )
            new_models[key] = entry
        # Full validation succeeded — only now replace the state.
        self._models = new_models

    # ------------------------------------------------------------------
    # Model management
    # ------------------------------------------------------------------

    def add_model(
        self,
        connection_id: str,
        model_id: str,
        *,
        added_manually: bool = True,
        max_cost_usd: Optional[float] = None,
        context_window: Optional[int] = None,
        context_source: Optional[str] = None,
        price_input_per_1m: Optional[float] = None,
        price_output_per_1m: Optional[float] = None,
        price_source: Optional[str] = None,
        price_declared_at: Optional[str] = None,
        capabilities: Optional[list[str]] = None,
        metadata: Optional[dict] = None,
    ) -> ModelEntry:
        if not model_id.strip():
            raise ValueError("model_id is empty")
        if max_cost_usd is not None and max_cost_usd < 0:
            raise ValueError("max_cost_usd must be >= 0")
        key = self._key(connection_id, model_id)
        if key in self._models:
            raise ValueError(f"Model '{model_id}' already registered on connection '{connection_id}'")
        entry = ModelEntry(
            connection_id=connection_id, model_id=model_id,
            added_manually=added_manually, max_cost_usd=max_cost_usd,
        )
        self.set_model_metadata(
            connection_id, model_id,
            context_window=context_window,
            context_source=context_source,
            price_input_per_1m=price_input_per_1m,
            price_output_per_1m=price_output_per_1m,
            price_source=price_source,
            price_declared_at=price_declared_at,
            capabilities=capabilities,
            metadata=metadata,
            entry=entry,
        )
        self._models[key] = entry
        return entry

    def set_model_metadata(
        self,
        connection_id: str,
        model_id: str,
        *,
        context_window: Optional[int] = None,
        context_source: Optional[str] = None,
        price_input_per_1m: Optional[float] = None,
        price_output_per_1m: Optional[float] = None,
        price_source: Optional[str] = None,
        price_declared_at: Optional[str] = None,
        capabilities: Optional[list[str]] = None,
        metadata: Optional[dict] = None,
        entry: Optional[ModelEntry] = None,
    ) -> ModelEntry:
        """Set per-model metadata on an existing entry (validated first).

        Explicit None keeps the current value: callers pass only the fields
        they actually provide, so re-saving does not erase provider metadata.
        """
        target = entry if entry is not None else self.get(connection_id, model_id)
        if context_window is not None:
            target.context_window = _validate_context_window(context_window)
        if context_source is not None:
            target.context_source = str(context_source)
        if price_input_per_1m is not None:
            target.price_input_per_1m = _validate_optional_price(
                price_input_per_1m, "price_input_per_1m"
            )
        if price_output_per_1m is not None:
            target.price_output_per_1m = _validate_optional_price(
                price_output_per_1m, "price_output_per_1m"
            )
        if price_source is not None:
            target.price_source = str(price_source)
        if price_declared_at is not None:
            target.price_declared_at = str(price_declared_at)
        if capabilities is not None:
            if not isinstance(capabilities, list) or any(
                not isinstance(item, str) for item in capabilities
            ):
                raise ValueError("capabilities must be a list of strings")
            target.capabilities = list(dict.fromkeys(capabilities))
        if metadata is not None:
            if not isinstance(metadata, dict):
                raise ValueError("metadata must be an object")
            target.metadata = dict(metadata)
        return target

    def add_models_from_api(self, connection_id: str, model_ids: list[str]) -> list[ModelEntry]:
        """Register models fetched via GET /models.

        Importing a list NEVER confirms generation: availability stays
        UNKNOWN and added_manually=False.
        """
        entries = []
        for mid in model_ids:
            key = self._key(connection_id, mid)
            if key not in self._models:
                entries.append(self.add_model(connection_id, mid, added_manually=False))
        return entries

    def get(self, connection_id: str, model_id: str) -> ModelEntry:
        key = self._key(connection_id, model_id)
        if key not in self._models:
            raise KeyError(f"Model '{model_id}' not registered on '{connection_id}'")
        return self._models[key]

    def remove_model(self, connection_id: str, model_id: str) -> None:
        key = self._key(connection_id, model_id)
        if key not in self._models:
            raise KeyError(f"Model '{model_id}' not registered on '{connection_id}'")
        del self._models[key]

    def set_enabled(self, connection_id: str, model_id: str, enabled: bool) -> None:
        self.get(connection_id, model_id).enabled = enabled

    def set_primary(self, connection_id: str, model_id: str) -> None:
        entry = self.get(connection_id, model_id)
        for (cid, _), e in self._models.items():
            if cid == connection_id:
                e.is_primary = False
        entry.is_primary = True

    def primary_of(self, connection_id: str) -> Optional[ModelEntry]:
        for (cid, _), e in self._models.items():
            if cid == connection_id and e.is_primary:
                return e
        return None

    # ------------------------------------------------------------------
    # Roles
    # ------------------------------------------------------------------

    def assign_role(self, connection_id: str, model_id: str, role: ModelRole) -> None:
        self.get(connection_id, model_id).roles.add(role)

    def unassign_role(self, connection_id: str, model_id: str, role: ModelRole) -> None:
        self.get(connection_id, model_id).roles.discard(role)

    def models_for_role(self, role: ModelRole) -> list[ModelEntry]:
        return [e for e in self._models.values() if role in e.roles and e.enabled]

    # ------------------------------------------------------------------
    # Availability (live check is explicit; never assumed)
    # ------------------------------------------------------------------

    def mark_availability(
        self, connection_id: str, model_id: str, availability: Availability
    ) -> None:
        entry = self.get(connection_id, model_id)
        entry.availability = availability
        entry.last_checked_at = _utcnow()

    # ------------------------------------------------------------------
    # Failover — price-aware, approval bound to the specific target model
    # ------------------------------------------------------------------

    def request_failover(
        self,
        connection_id: str,
        from_model_id: str,
        *,
        approved_model_id: Optional[str] = None,
    ) -> ModelEntry:
        """Select a fallback with price-aware policy enforcement.

        1. Select the concrete fallback FIRST: enabled, marked is_fallback,
           and NOT the source model itself.
        2. Look up THAT model's price via the injected price lookup.
        3. Unknown price is treated as not-free: denied without approval.
        4. Approval is valid only when approved_model_id names the exact
           selected target model.
        """
        source = self.get(connection_id, from_model_id)  # validate source exists
        candidates = [
            e for (cid, _), e in self._models.items()
            if cid == connection_id
            and e.is_fallback
            and e.enabled
            and e.model_id != from_model_id
        ]
        if not candidates:
            raise RuntimeError(
                f"No enabled fallback model on connection '{connection_id}' "
                f"(source '{from_model_id}' cannot be its own fallback)"
            )
        target = candidates[0]
        price = self._price_lookup(connection_id, target.model_id)
        price_known = price is not None
        target_is_paid = price_known and (price[0] > 0 or price[1] > 0)
        approved = approved_model_id is not None and approved_model_id == target.model_id
        self.failover_policy.check(
            target_price_known=price_known,
            target_is_paid=target_is_paid,
            approved_for_model=approved,
        )
        return target

    # ------------------------------------------------------------------
    # Views
    # ------------------------------------------------------------------

    def list_models(self, connection_id: Optional[str] = None) -> list[ModelEntry]:
        return [
            e for (cid, _), e in self._models.items()
            if connection_id is None or cid == connection_id
        ]

    def enabled_models(self, connection_id: str) -> list[ModelEntry]:
        return [e for e in self.list_models(connection_id) if e.enabled]
