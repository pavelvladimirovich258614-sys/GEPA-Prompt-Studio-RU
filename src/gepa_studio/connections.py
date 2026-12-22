"""Provider connections: independent, CRUD-able, secret-separated configs.

A Connection is a fully independent configuration object — NOT an env-var
override of a built-in provider. Unlimited connections can coexist,
including several connections of the same provider with different keys.

Owner parameter list (2026-12-23) mapped to ConnectionConfig fields:
- Название провайдера      -> name
- API Key                  -> stored via SecretStore (never in this dataclass)
- Base URL                 -> base_url
- Model ID                 -> default_model
- Тип авторизации          -> auth_type (bearer/x_api_key/custom_header/none)
- Дополнительные заголовки -> extra_headers
- Temperature              -> temperature
- Max Tokens               -> max_tokens
- Context Window           -> context_window
- Timeout                  -> timeout_seconds
- Retry Policy             -> max_retries
- Возможности модели       -> capabilities (declared Modality values)
- Лимиты расходов          -> max_cost_usd / max_calls

Storage layout (all inside <root>/.gepa_studio/, gitignored):
- connections.json  — configs WITHOUT secrets (safe to inspect)
- secrets.json      — API keys via SecretStore (never committed, never logged)
"""

from __future__ import annotations

import json
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .secrets import FileSecretStore, SecretStore
from .types import AuthType, CapabilitySet, Modality


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class ConnectionConfig:
    """A single independent provider connection (no secrets inside)."""

    id: str
    name: str
    # "custom" for user-defined OpenAI-compatible APIs, or a catalog name
    # (mistral, openai, ...) for preconfigured providers.
    provider: str = "custom"
    base_url: str = ""
    default_model: str = ""
    auth_type: AuthType = AuthType.BEARER
    auth_header_name: Optional[str] = None
    extra_headers: dict = field(default_factory=dict)
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    context_window: Optional[int] = None
    timeout_seconds: float = 60.0
    max_retries: int = 3
    capabilities: list[str] = field(default_factory=list)  # Modality values
    max_cost_usd: Optional[float] = None
    max_calls: Optional[int] = None
    # Declared prices per 1M tokens (user-provided for custom APIs;
    # prefilled from catalog for known providers). None = unknown.
    price_input_per_1m: Optional[float] = None
    price_output_per_1m: Optional[float] = None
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
        if self.temperature is not None and not (0.0 <= self.temperature <= 2.0):
            problems.append("temperature out of range [0, 2]")
        if self.max_tokens is not None and self.max_tokens <= 0:
            problems.append("max_tokens must be positive")
        if self.context_window is not None and self.context_window <= 0:
            problems.append("context_window must be positive")
        if self.timeout_seconds <= 0:
            problems.append("timeout_seconds must be positive")
        if self.max_retries < 0:
            problems.append("max_retries must be >= 0")
        for c in self.capabilities:
            try:
                Modality(c)
            except ValueError:
                problems.append(f"unknown capability '{c}'")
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
    created_at: str
    updated_at: str


class ConnectionStore:
    """CRUD for independent connections with secret separation."""

    def __init__(self, root: Path, secret_store: Optional[SecretStore] = None):
        self.dir = root / ".gepa_studio"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.dir / "connections.json"
        self.secrets: SecretStore = secret_store or FileSecretStore(self.dir / "secrets.json")

    # ------------------------------------------------------------------
    # Persistence (configs only — secrets never touch this file)
    # ------------------------------------------------------------------

    def _read_all(self) -> dict[str, dict]:
        if not self.config_path.exists():
            return {}
        try:
            return json.loads(self.config_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}

    def _write_all(self, data: dict[str, dict]) -> None:
        self.config_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def _to_dict(self, cfg: ConnectionConfig) -> dict:
        d = asdict(cfg)
        d["auth_type"] = cfg.auth_type.value
        return d

    def _from_dict(self, d: dict) -> ConnectionConfig:
        d = dict(d)
        d["auth_type"] = AuthType(d.get("auth_type", "bearer"))
        return ConnectionConfig(**d)

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------

    def create(self, cfg: ConnectionConfig, api_key: Optional[str] = None) -> ConnectionConfig:
        problems = cfg.validate()
        if problems:
            raise ValueError("Invalid connection: " + "; ".join(problems))
        if not cfg.id:
            cfg.id = uuid.uuid4().hex[:12]
        data = self._read_all()
        if cfg.id in data:
            raise ValueError(f"Connection '{cfg.id}' already exists")
        if api_key:
            self.secrets.set_secret(cfg.id, api_key)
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
                created_at=d.get("created_at", ""),
                updated_at=d.get("updated_at", ""),
            ))
        return result

    def update(self, connection_id: str, api_key: Optional[str] = None, **fields) -> ConnectionConfig:
        cfg = self.get(connection_id)
        allowed = {f for f in ConnectionConfig.__dataclass_fields__} - {"id", "created_at"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"Unknown fields: {sorted(unknown)}")
        for k, v in fields.items():
            if k == "auth_type" and isinstance(v, str):
                v = AuthType(v)
            setattr(cfg, k, v)
        problems = cfg.validate()
        if problems:
            raise ValueError("Invalid update: " + "; ".join(problems))
        if api_key is not None:
            self.secrets.set_secret(connection_id, api_key)
        cfg.updated_at = _utcnow()
        data = self._read_all()
        data[connection_id] = self._to_dict(cfg)
        self._write_all(data)
        return cfg

    def delete(self, connection_id: str) -> None:
        data = self._read_all()
        if connection_id not in data:
            raise KeyError(f"Unknown connection '{connection_id}'")
        del data[connection_id]
        self._write_all(data)
        self.secrets.delete_secret(connection_id)

    # ------------------------------------------------------------------
    # Secrets (never logged, never returned in bulk)
    # ------------------------------------------------------------------

    def get_api_key(self, connection_id: str) -> Optional[str]:
        return self.secrets.get_secret(connection_id)

    def set_api_key(self, connection_id: str, api_key: str) -> None:
        self.get(connection_id)  # validate existence
        self.secrets.set_secret(connection_id, api_key)
