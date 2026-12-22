"""Model registry: models per connection, roles, primary/fallback, safety locks.

Owner requirements (2026-12-23):
- Multiple providers simultaneously, multiple keys, multiple models per key.
- Manual Model ID addition; availability checking (live check is a separate
  explicit action — status stays UNKNOWN until a real call verifies it).
- Role assignment, primary model selection, fallback models, disable models.
- Per-provider cost control (via each connection's own CostTracker/budget).
- FORBIDDEN: automatic failover to paid fallback models without explicit
  user approval. FailoverPolicy enforces this in code.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Optional

from .types import ModelRole


class Availability(str, Enum):
    """Model availability — UNKNOWN until a real live check verifies it."""

    UNKNOWN = "unknown"          # never checked
    AVAILABLE = "available"      # verified by a real call
    UNAVAILABLE = "unavailable"  # verified absent/failed by a real call


class FailoverNotAllowedError(RuntimeError):
    """Automatic failover to a paid fallback was attempted without approval."""


@dataclass(frozen=True)
class FailoverPolicy:
    """Failover safety policy.

    allow_automatic_paid_failover=False (default): any automatic switch to a
    fallback model that costs money raises FailoverNotAllowedError. An
    explicit user approval (approved_by_user=True, set by the UI action)
    is required per failover decision.
    """

    allow_automatic_paid_failover: bool = False

    def check(self, *, fallback_is_paid: bool, approved_by_user: bool) -> None:
        if fallback_is_paid and not self.allow_automatic_paid_failover and not approved_by_user:
            raise FailoverNotAllowedError(
                "Automatic failover to a paid fallback model is forbidden without "
                "explicit user approval (owner requirement 2026-12-23)."
            )


@dataclass
class ModelEntry:
    """One model attached to a connection."""

    connection_id: str
    model_id: str
    enabled: bool = True
    is_primary: bool = False
    is_fallback: bool = False
    roles: set[ModelRole] = field(default_factory=set)
    availability: Availability = Availability.UNKNOWN
    added_manually: bool = True
    max_cost_usd: Optional[float] = None  # per-model spend limit
    last_checked_at: Optional[str] = None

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
        }


class ModelRegistry:
    """In-memory model registry (persistence plugs in with the UI stage)."""

    def __init__(self, failover_policy: Optional[FailoverPolicy] = None):
        self._models: dict[tuple[str, str], ModelEntry] = {}
        self.failover_policy = failover_policy or FailoverPolicy()

    @staticmethod
    def _key(connection_id: str, model_id: str) -> tuple[str, str]:
        return (connection_id, model_id)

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
    ) -> ModelEntry:
        if not model_id.strip():
            raise ValueError("model_id is empty")
        key = self._key(connection_id, model_id)
        if key in self._models:
            raise ValueError(f"Model '{model_id}' already registered on connection '{connection_id}'")
        entry = ModelEntry(
            connection_id=connection_id, model_id=model_id,
            added_manually=added_manually, max_cost_usd=max_cost_usd,
        )
        self._models[key] = entry
        return entry

    def add_models_from_api(self, connection_id: str, model_ids: list[str]) -> list[ModelEntry]:
        """Register models fetched via GET /models (added_manually=False)."""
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
        """Set the primary model of a connection (clears other primaries)."""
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
        entry.last_checked_at = datetime.now(timezone.utc).isoformat()

    # ------------------------------------------------------------------
    # Fallback with safety lock
    # ------------------------------------------------------------------

    def request_failover(
        self,
        connection_id: str,
        from_model_id: str,
        *,
        fallback_is_paid: bool,
        approved_by_user: bool = False,
    ) -> ModelEntry:
        """Select a fallback model, enforcing the no-automatic-paid-failover lock.

        Returns the enabled fallback entry or raises FailoverNotAllowedError /
        RuntimeError. Never switches silently.
        """
        self.failover_policy.check(
            fallback_is_paid=fallback_is_paid, approved_by_user=approved_by_user
        )
        self.get(connection_id, from_model_id)  # validate source exists
        fallbacks = [
            e for (cid, _), e in self._models.items()
            if cid == connection_id and e.is_fallback and e.enabled
        ]
        if not fallbacks:
            raise RuntimeError(f"No enabled fallback model on connection '{connection_id}'")
        return fallbacks[0]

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
