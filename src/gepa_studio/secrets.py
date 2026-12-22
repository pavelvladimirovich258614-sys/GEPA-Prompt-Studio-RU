"""Secret storage for API keys.

Owner requirements (2026-12-23):
- Keys must NEVER go to browser localStorage, logs, Git or reports.
- Keys are stored server-side (this process's host), never in the UI.

Honest security model of FileSecretStore (current backend):
- Secrets live in a dedicated file inside `.gepa_studio/` which is
  gitignored; the config file (connections.json) contains NO secrets.
- Protection at rest = OS user account permissions + gitignore.
  This is NOT encryption. A DPAPI (Windows) / keyring backend can be
  plugged in later via the SecretStore protocol without changing callers.
- Status: PARTIAL — suitable for local single-user desktop stage;
  not yet certified for multi-user/server deployment.

The store API never returns secrets in bulk and never logs them.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Optional, Protocol


class SecretStore(Protocol):
    """Pluggable secret backend (file now; DPAPI/keyring later)."""

    def set_secret(self, key_id: str, secret: str) -> None: ...
    def get_secret(self, key_id: str) -> Optional[str]: ...
    def delete_secret(self, key_id: str) -> None: ...


class FileSecretStore:
    """JSON file backend. See module docstring for the honest threat model."""

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _read(self) -> dict[str, str]:
        if not self.path.exists():
            return {}
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}

    def _write(self, data: dict[str, str]) -> None:
        self.path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            # Best-effort owner-only permissions (meaningful on POSIX;
            # on Windows the OS user profile already isolates the file).
            os.chmod(self.path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass

    def set_secret(self, key_id: str, secret: str) -> None:
        if not secret:
            raise ValueError("Refusing to store an empty secret")
        data = self._read()
        data[key_id] = secret
        self._write(data)

    def get_secret(self, key_id: str) -> Optional[str]:
        return self._read().get(key_id)

    def delete_secret(self, key_id: str) -> None:
        data = self._read()
        if key_id in data:
            del data[key_id]
            self._write(data)
