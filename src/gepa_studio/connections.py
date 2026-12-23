"""Provider connections — revision 3: secret headers, atomic stores, corruption safety.

Revision 3 fixes (owner requirements 2026-12-23):
- SECRET HEADERS: header values that are secrets (Authorization, x-api-key,
  tokens, or ANY header not explicitly marked safe) are stored via the
  SecretStore; the config keeps only references (header name -> reference).
  `extra_headers` may contain only headers explicitly listed in
  `safe_header_names`; anything else is rejected at validation. Unknown
  header names are never assumed safe.
- ATOMIC WRITES: connections.json is written via tmp + os.replace.
- CORRUPTION: a corrupted connections.json RAISES StoreCorruptedError;
  it never silently becomes an empty store that later overwrites data.
- PRICE PROVENANCE: price_source / price_declared_at are stored per
  connection (declared, not verified billing).

Storage layout (default: all inside <root>/.gepa_studio/, gitignored):
- connections.json  — configs WITHOUT secret values (references only)
- secrets.json      — API keys and secret header values via SecretStore

`directory` (additive, 2026-12-24): an explicit storage dir for callers
whose data dir is NOT <root>/.gepa_studio — the app passes its data_dir so
that two apps with sibling data dirs (ROOT/a, ROOT/b) never share one
connections store. None keeps the legacy layout.
"""

from __future__ import annotations

import json
import math
import os
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .secrets import (
    FileSecretStore,
    SecretStore,
    StoreCorruptedError,
    _atomic_write_json,
    _read_json_strict,
    default_secret_store,
)
from .types import AuthType, CapabilitySet, Modality

# Header names that are ALWAYS treated as secret (case-insensitive).
SECRET_HEADER_NAMES = frozenset({
    "authorization", "proxy-authorization", "x-api-key", "api-key",
    "x-auth-token", "x-access-token", "token", "secret", "x-secret",
    "cookie", "set-cookie", "x-amz-security-token",
})


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _header_secret_ref(connection_id: str, header_name: str) -> str:
    return f"{connection_id}:header:{header_name.lower()}"


@dataclass
class ConnectionConfig:
    """A single independent provider connection (NO secret values inside)."""

    id: str
    name: str
    # "custom" for user-defined OpenAI-compatible APIs, or a catalog name
    provider: str = "custom"
    base_url: str = ""
    default_model: str = ""
    auth_type: AuthType = AuthType.BEARER
    auth_header_name: Optional[str] = None
    # NON-secret headers only; every name must be listed in safe_header_names.
    extra_headers: dict = field(default_factory=dict)
    # Headers explicitly marked safe to store in plaintext config.
    safe_header_names: list[str] = field(default_factory=list)
    # Secret headers: name -> reference id (values live in the SecretStore).
    secret_headers: dict[str, str] = field(default_factory=dict)
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    context_window: Optional[int] = None
    timeout_seconds: float = 60.0
    max_retries: int = 3
    capabilities: list[str] = field(default_factory=list)
    max_cost_usd: Optional[float] = None
    max_calls: Optional[int] = None
    # Declared prices per 1M tokens with provenance (NOT verified billing).
    price_input_per_1m: Optional[float] = None
    price_output_per_1m: Optional[float] = None
    price_source: Optional[str] = None
    price_declared_at: Optional[str] = None
    enabled: bool = True
    created_at: str = field(default_factory=_utcnow)
    updated_at: str = field(default_factory=_utcnow)

    def capability_set(self) -> CapabilitySet:
        return CapabilitySet(
            declared=frozenset(Modality(c) for c in self.capabilities)
        )

    def validate(self) -> list[str]:
        problems: list[str] = []
        if not self.name.strip():
            problems.append("name is empty")
        if not self.base_url.strip():
            problems.append("base_url is empty")
        if self.auth_type is AuthType.CUSTOM_HEADER and not self.auth_header_name:
            problems.append("auth_header_name required for custom_header auth")
        if self.temperature is not None:
            if isinstance(self.temperature, bool) or not isinstance(self.temperature, (int, float)) \
                    or math.isnan(self.temperature) or math.isinf(self.temperature) \
                    or not (0.0 <= self.temperature <= 2.0):
                problems.append("temperature out of range [0, 2]")
        if self.max_tokens is not None and self.max_tokens <= 0:
            problems.append("max_tokens must be positive")
        if self.context_window is not None and self.context_window <= 0:
            problems.append("context_window must be positive")
        if isinstance(self.timeout_seconds, bool) or not isinstance(self.timeout_seconds, (int, float)) \
                or math.isnan(self.timeout_seconds) or math.isinf(self.timeout_seconds) \
                or self.timeout_seconds <= 0:
            problems.append("timeout_seconds must be positive")
        # None is an accepted "cleared" value here (the API lets users clear
        # optional fields with null); only a real negative number is invalid.
        if self.max_retries is not None and self.max_retries < 0:
            problems.append("max_retries must be >= 0")
        for c in self.capabilities:
            try:
                Modality(c)
            except ValueError:
                problems.append(f"unknown capability '{c}'")
        # Header safety: unknown names are never assumed safe.
        safe_lower = {n.lower() for n in self.safe_header_names}
        for name in self.extra_headers:
            lower = name.lower()
            if lower in SECRET_HEADER_NAMES:
                problems.append(
                    f"header '{name}' is secret by name; store it via "
                    f"secret_header_values, not extra_headers"
                )
            elif lower not in safe_lower:
                problems.append(
                    f"header '{name}' is not explicitly marked safe; add it to "
                    f"safe_header_names or move it to secret headers"
                )
        for name in self.secret_headers:
            if name.lower() in {n.lower() for n in self.extra_headers}:
                problems.append(f"header '{name}' appears in both extra and secret headers")
        for price, pname in ((self.price_input_per_1m, "price_input_per_1m"),
                             (self.price_output_per_1m, "price_output_per_1m")):
            if price is not None:
                if isinstance(price, bool) or not isinstance(price, (int, float)) \
                        or math.isnan(price) or math.isinf(price) or price < 0:
                    problems.append(f"{pname} must be a finite number >= 0")
        # NaN/Infinity must be rejected (review F1, 2026-12-24): they would
        # otherwise be STORED (NaN < 0 is False) and every later response
        # would fail on strict JSON serialization. A negative limit keeps
        # its own (older) message.
        if self.max_cost_usd is not None:
            if isinstance(self.max_cost_usd, bool) or not isinstance(self.max_cost_usd, (int, float)) \
                    or math.isnan(self.max_cost_usd) or math.isinf(self.max_cost_usd):
                problems.append("max_cost_usd must be a finite number >= 0")
            elif self.max_cost_usd < 0:
                problems.append("max_cost_usd must be >= 0")
        return problems


@dataclass
class ConnectionInfo:
    """Public view of a connection — guaranteed to contain no secrets."""

    id: str
    name: str
    provider: str
    base_url: str
    default_model: str
    enabled: bool
    has_api_key: bool
    secret_header_names: list[str]
    created_at: str
    updated_at: str


class ConnectionStore:
    """CRUD for independent connections with secret separation."""

    def __init__(
        self,
        root: Path,
        secret_store: Optional[SecretStore] = None,
        directory: Optional[Path] = None,
    ):
        # `directory` (additive, 2026-12-24): explicit storage dir. None
        # keeps the legacy layout <root>/.gepa_studio (compatibility with
        # existing callers); the app passes its data_dir explicitly so the
        # connections store stays inside that app's own data dir.
        self.dir = Path(directory) if directory is not None else root / ".gepa_studio"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.dir / "connections.json"
        self.secrets: SecretStore = secret_store or default_secret_store(self.dir)

    # ------------------------------------------------------------------
    # Persistence (atomic; corruption raises)
    # ------------------------------------------------------------------

    def _read_all(self) -> dict[str, dict]:
        """Read ALL records with STRICT structural validation (revision 4).

        Every entry must be a complete, valid connection record: a record
        that is not an object, has an id mismatch, unknown fields, wrong
        types or fails ConnectionConfig.validate() is CORRUPTION — it raises
        StoreCorruptedError. Records are never silently dropped by a filter
        (a dropped record would let the next write overwrite it: data loss).
        """
        data = _read_json_strict(self.config_path)
        if not isinstance(data, dict):
            raise StoreCorruptedError(
                f"Store file '{self.config_path}' has unexpected structure"
            )
        for cid, d in data.items():
            self._validate_stored_record(cid, d)
        return data

    def _validate_stored_record(self, cid: str, d) -> None:
        if not isinstance(d, dict):
            raise StoreCorruptedError(
                f"Connection record '{cid}' is not an object; the store is "
                f"structurally corrupted. Refusing to drop it (a later write "
                f"would silently overwrite the data)."
            )
        known = set(ConnectionConfig.__dataclass_fields__)
        unknown = set(d) - known
        if unknown:
            raise StoreCorruptedError(
                f"Connection record '{cid}' has unknown fields {sorted(unknown)}; "
                f"the store is structurally corrupted or was written by an "
                f"incompatible version."
            )
        if d.get("id") != cid:
            raise StoreCorruptedError(
                f"Connection record key '{cid}' does not match its id "
                f"{d.get('id')!r}"
            )
        if not isinstance(d.get("name"), str) or not d["name"].strip():
            raise StoreCorruptedError(
                f"Connection record '{cid}' has an empty or non-string name"
            )
        if not isinstance(d.get("base_url"), str):
            raise StoreCorruptedError(
                f"Connection record '{cid}' has a non-string base_url"
            )
        try:
            cfg = self._from_dict(d)
            problems = cfg.validate()
        except (TypeError, ValueError, KeyError) as exc:
            raise StoreCorruptedError(
                f"Connection record '{cid}' is invalid: {exc}"
            ) from exc
        if problems:
            raise StoreCorruptedError(
                f"Connection record '{cid}' is invalid: {'; '.join(problems)}"
            )

    def _write_all(self, data: dict[str, dict]) -> None:
        _atomic_write_json(self.config_path, data)

    def _to_dict(self, cfg: ConnectionConfig) -> dict:
        d = asdict(cfg)
        d["auth_type"] = cfg.auth_type.value
        return d

    def _from_dict(self, d: dict) -> ConnectionConfig:
        d = dict(d)
        d["auth_type"] = AuthType(d.get("auth_type", "bearer"))
        known = {f for f in ConnectionConfig.__dataclass_fields__}
        return ConnectionConfig(**{k: v for k, v in d.items() if k in known})

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------

    def create(
        self,
        cfg: ConnectionConfig,
        api_key: Optional[str] = None,
        secret_header_values: Optional[dict[str, str]] = None,
    ) -> ConnectionConfig:
        if not cfg.id:
            cfg.id = uuid.uuid4().hex[:12]
        # Attach secret header references before validation.
        for name in (secret_header_values or {}):
            cfg.secret_headers[name] = _header_secret_ref(cfg.id, name)
        problems = cfg.validate()
        if problems:
            raise ValueError("Invalid connection: " + "; ".join(problems))
        data = self._read_all()
        if cfg.id in data:
            raise ValueError(f"Connection '{cfg.id}' already exists")
        if api_key:
            self.secrets.set_secret(cfg.id, api_key)
        for name, value in (secret_header_values or {}).items():
            self.secrets.set_secret(_header_secret_ref(cfg.id, name), value)
        cfg.created_at = cfg.updated_at = _utcnow()
        data[cfg.id] = self._to_dict(cfg)
        self._write_all(data)
        return cfg

    def get(self, connection_id: str) -> ConnectionConfig:
        data = self._read_all()
        if connection_id not in data:
            raise KeyError(f"Unknown connection '{connection_id}'")
        return self._from_dict(data[connection_id])

    def list(self) -> list[ConnectionInfo]:
        result = []
        for cid, d in self._read_all().items():
            result.append(ConnectionInfo(
                id=cid,
                name=d.get("name", ""),
                provider=d.get("provider", "custom"),
                base_url=d.get("base_url", ""),
                default_model=d.get("default_model", ""),
                enabled=bool(d.get("enabled", True)),
                has_api_key=self.secrets.get_secret(cid) is not None,
                secret_header_names=sorted((d.get("secret_headers") or {}).keys()),
                created_at=d.get("created_at", ""),
                updated_at=d.get("updated_at", ""),
            ))
        return result

    def update(
        self,
        connection_id: str,
        api_key: Optional[str] = None,
        secret_header_values: Optional[dict[str, str]] = None,
        **fields,
    ) -> ConnectionConfig:
        cfg = self.get(connection_id)
        allowed = {f for f in ConnectionConfig.__dataclass_fields__} - {"id", "created_at"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"Unknown fields: {sorted(unknown)}")
        previous_auth_header_name = cfg.auth_header_name
        for k, v in fields.items():
            if k == "auth_type" and isinstance(v, str):
                v = AuthType(v)
            setattr(cfg, k, v)
        # Rename of the custom auth header: re-key its secret (review F4,
        # 2026-12-24) BEFORE applying new explicit secret values, so an
        # explicitly provided value keeps priority on a name conflict.
        self._migrate_auth_header_secret(connection_id, cfg, previous_auth_header_name)
        for name in (secret_header_values or {}):
            cfg.secret_headers[name] = _header_secret_ref(connection_id, name)
        problems = cfg.validate()
        if problems:
            raise ValueError("Invalid update: " + "; ".join(problems))
        if api_key is not None:
            self.secrets.set_secret(connection_id, api_key)
        for name, value in (secret_header_values or {}).items():
            self.secrets.set_secret(_header_secret_ref(connection_id, name), value)
        cfg.updated_at = _utcnow()
        data = self._read_all()
        data[connection_id] = self._to_dict(cfg)
        self._write_all(data)
        return cfg

    def _migrate_auth_header_secret(
        self,
        connection_id: str,
        cfg: ConnectionConfig,
        previous_name: Optional[str],
    ) -> None:
        """Re-key the custom auth header's secret after a rename (review F4).

        The secret VALUE of a custom auth header can live in the SecretStore
        under a ref derived from the header NAME (secret_headers maps the
        name to that ref); when the header name changes, the entry must move
        with it, otherwise the config and the stored secret drift apart.
        No-op when the name did not change or no entry exists under the old
        name. Never logs or returns the secret value.
        """
        new_name = cfg.auth_header_name
        if (not previous_name or not new_name
                or previous_name.lower() == new_name.lower()):
            return
        old_key = next(
            (k for k in cfg.secret_headers if k.lower() == previous_name.lower()),
            None,
        )
        if old_key is None:
            return
        old_ref = _header_secret_ref(connection_id, old_key)
        value = self.secrets.get_secret(old_ref)
        del cfg.secret_headers[old_key]
        self.secrets.delete_secret(old_ref)
        # Keep an explicit value for the NEW name if one was stored earlier;
        # otherwise move the old value under the new ref.
        if value is not None and new_name.lower() not in {
            k.lower() for k in cfg.secret_headers
        }:
            cfg.secret_headers[new_name] = _header_secret_ref(connection_id, new_name)
            self.secrets.set_secret(_header_secret_ref(connection_id, new_name), value)

    def delete(self, connection_id: str) -> None:
        cfg = self.get(connection_id)  # raises KeyError if unknown
        data = self._read_all()
        del data[connection_id]
        self._write_all(data)
        self.secrets.delete_secret(connection_id)
        for name in cfg.secret_headers:
            self.secrets.delete_secret(_header_secret_ref(connection_id, name))

    # ------------------------------------------------------------------
    # Secrets (never logged, never returned in bulk)
    # ------------------------------------------------------------------

    def get_api_key(self, connection_id: str) -> Optional[str]:
        return self.secrets.get_secret(connection_id)

    def set_api_key(self, connection_id: str, api_key: str) -> None:
        self.get(connection_id)
        self.secrets.set_secret(connection_id, api_key)

    def get_secret_headers(self, connection_id: str) -> dict[str, str]:
        """Resolve secret header values from the SecretStore (memory only)."""
        cfg = self.get(connection_id)
        result: dict[str, str] = {}
        for name, ref in cfg.secret_headers.items():
            value = self.secrets.get_secret(ref)
            if value is not None:
                result[name] = value
        return result

    def secrets_digest(self, connection_id: str) -> list[str]:
        """All secret values of a connection (for error redaction only)."""
        values = []
        key = self.get_api_key(connection_id)
        if key:
            values.append(key)
        values.extend(self.get_secret_headers(connection_id).values())
        return values
