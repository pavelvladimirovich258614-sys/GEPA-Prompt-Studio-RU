"""Secret storage — revision 3: DPAPI on Windows, atomic writes, no silent fallback.

Owner requirements (2026-12-23):
- Implement a protected Windows backend via DPAPI (system store, NOT
  self-developed encryption). Uses crypt32!CryptProtectData /
  CryptUnprotectData via ctypes — no new dependencies.
- NO silent fallback to plaintext JSON when the protected store fails:
  DpapiSecretStore raises SecretStoreError; callers see the failure.
- Atomic writes (tmp file + os.replace) for every store.
- A corrupted store file RAISES StoreCorruptedError; it never silently
  becomes an empty store that later overwrites data.
- No real user keys are read or migrated by this module's tests; migration
  is verified with fake data only.
- Server mode: honestly supported storage = DPAPI per-OS-user (Windows) or
  an explicitly chosen FileSecretStore ( plaintext, NOT recommended for
  servers). Multi-user/server deployments should plug in an OS keyring or
  a secrets manager via the SecretStore protocol.

Backends:
- DpapiSecretStore  — Windows DPAPI (CurrentUser scope). Default on Windows.
- FileSecretStore   — plaintext JSON. Explicit opt-in only (tests, local dev).
  Marked INSECURE in its docstring and in the file header. Never chosen
  automatically: on platforms without DPAPI, default_secret_store() RAISES
  and the caller must pick a backend explicitly (revision 4).
- FernetFileSecretStore — encrypted JSON file (cryptography.fernet). The
  explicit server backend (Linux VPS behind a reverse proxy); use
  server_secret_store(directory) to build it. The key lives in a separate
  0600 file and is never written into the store file or logged.
"""

from __future__ import annotations

import base64
import json
import os
import stat
from pathlib import Path
from typing import Mapping, Optional, Protocol


class SecretStoreError(RuntimeError):
    """Raised when the protected store fails. Never falls back silently."""


class StoreCorruptedError(SecretStoreError):
    """Raised when a store file is corrupted; never treated as empty."""


class SecretStore(Protocol):
    """Pluggable secret backend."""

    def set_secret(self, key_id: str, secret: str) -> None: ...
    def get_secret(self, key_id: str) -> Optional[str]: ...
    def delete_secret(self, key_id: str) -> None: ...


# ---------------------------------------------------------------------------
# Shared file helpers (atomic write + corruption detection)
# ---------------------------------------------------------------------------

def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass
    os.replace(tmp, path)  # atomic on Windows and POSIX


def _read_json_strict(path: Path) -> dict:
    """Read a JSON store; corruption RAISES instead of silently returning {}."""
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8")
    if not raw.strip():
        raise StoreCorruptedError(f"Store file '{path}' is empty/corrupted")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise StoreCorruptedError(
            f"Store file '{path}' is corrupted: {exc}. Refusing to treat it as "
            f"an empty store (would risk overwriting data)."
        ) from exc
    if not isinstance(data, dict):
        raise StoreCorruptedError(f"Store file '{path}' has unexpected structure")
    return data


# ---------------------------------------------------------------------------
# DPAPI backend (Windows)
# ---------------------------------------------------------------------------

_CRYPTPROTECT_UI_FORBIDDEN = 0x01


def _dpapi_available() -> bool:
    return os.name == "nt"


def _dpapi_protect(plaintext: bytes) -> bytes:
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
        ]

    buf = ctypes.create_string_buffer(plaintext)
    blob_in = DATA_BLOB(len(plaintext), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)))
    blob_out = DATA_BLOB()
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    ok = crypt32.CryptProtectData(
        ctypes.byref(blob_in), None, None, None, None,
        _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out),
    )
    if not ok:
        raise SecretStoreError(
            f"DPAPI CryptProtectData failed (GetLastError={ctypes.get_last_error()}). "
            f"No fallback to plaintext is performed."
        )
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.WinDLL("kernel32", use_last_error=True).LocalFree(blob_out.pbData)


def _dpapi_unprotect(ciphertext: bytes) -> bytes:
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
        ]

    buf = ctypes.create_string_buffer(ciphertext)
    blob_in = DATA_BLOB(len(ciphertext), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)))
    blob_out = DATA_BLOB()
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, None, None, None,
        _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out),
    )
    if not ok:
        raise SecretStoreError(
            f"DPAPI CryptUnprotectData failed (GetLastError={ctypes.get_last_error()}). "
            f"The data may belong to another Windows user or machine."
        )
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.WinDLL("kernel32", use_last_error=True).LocalFree(blob_out.pbData)


class DpapiSecretStore:
    """Windows DPAPI-backed secret store (CurrentUser scope).

    Values are encrypted with the OS user's key via CryptProtectData and
    stored base64 in the JSON file. The file alone is useless without the
    same Windows user profile. Failures RAISE SecretStoreError — there is
    no plaintext fallback.
    """

    def __init__(self, path: Path):
        if not _dpapi_available():
            raise SecretStoreError(
                "DpapiSecretStore requires Windows; use an explicit backend "
                "on other platforms. No silent fallback."
            )
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _read(self) -> dict:
        data = _read_json_strict(self.path)
        if data and data.get("backend") != "dpapi":
            raise SecretStoreError(
                f"Store file '{self.path}' was not written by DpapiSecretStore "
                f"(backend={data.get('backend')!r}). Refusing to mix backends."
            )
        return data

    def _write(self, secrets: dict[str, str]) -> None:
        _atomic_write_json(self.path, {
            "backend": "dpapi",
            "scope": "current_user",
            "secrets": secrets,
        })

    def set_secret(self, key_id: str, secret: str) -> None:
        if not secret:
            raise ValueError("Refusing to store an empty secret")
        data = self._read()
        encrypted = base64.b64encode(_dpapi_protect(secret.encode("utf-8"))).decode("ascii")
        secrets = dict(data.get("secrets", {}))
        secrets[key_id] = encrypted
        self._write(secrets)

    def get_secret(self, key_id: str) -> Optional[str]:
        data = self._read()
        encrypted = data.get("secrets", {}).get(key_id)
        if encrypted is None:
            return None
        try:
            return _dpapi_unprotect(base64.b64decode(encrypted)).decode("utf-8")
        except SecretStoreError:
            raise
        except Exception as exc:
            raise SecretStoreError(f"Failed to decode secret '{key_id}': {exc}") from exc

    def delete_secret(self, key_id: str) -> None:
        data = self._read()
        secrets = dict(data.get("secrets", {}))
        if key_id in secrets:
            del secrets[key_id]
            self._write(secrets)


# ---------------------------------------------------------------------------
# Plaintext file backend — EXPLICIT opt-in only
# ---------------------------------------------------------------------------

class FileSecretStore:
    """INSECURE plaintext JSON backend. Explicit opt-in only.

    Protection at rest = OS user account + gitignore. NOT encryption.
    Suitable for local single-user dev/tests; NOT for servers or
    multi-user deployments. Never used as a silent fallback.
    """

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _read(self) -> dict:
        data = _read_json_strict(self.path)
        if data and data.get("backend") not in (None, "plaintext"):
            raise SecretStoreError(
                f"Store file '{self.path}' uses backend={data.get('backend')!r}; "
                f"refusing to read it as plaintext."
            )
        return data

    def _write(self, secrets: dict[str, str]) -> None:
        _atomic_write_json(self.path, {
            "backend": "plaintext",
            "warning": "INSECURE: secrets are stored unencrypted. Local dev only.",
            "secrets": secrets,
        })

    def set_secret(self, key_id: str, secret: str) -> None:
        if not secret:
            raise ValueError("Refusing to store an empty secret")
        data = self._read()
        secrets = dict(data.get("secrets", {}))
        secrets[key_id] = secret
        self._write(secrets)

    def get_secret(self, key_id: str) -> Optional[str]:
        return self._read().get("secrets", {}).get(key_id)

    def delete_secret(self, key_id: str) -> None:
        data = self._read()
        secrets = dict(data.get("secrets", {}))
        if key_id in secrets:
            del secrets[key_id]
            self._write(secrets)


# ---------------------------------------------------------------------------
# Fernet encrypted file backend — explicit server backend
# ---------------------------------------------------------------------------

def _fernet_module():
    """Lazy import of cryptography.fernet (secrets.py must import without it)."""
    try:
        from cryptography.fernet import Fernet, InvalidToken
    except ImportError as exc:  # pragma: no cover - cryptography is pinned
        raise SecretStoreError(
            "FernetFileSecretStore requires the 'cryptography' package "
            "(not importable in this environment). No plaintext fallback "
            "is performed."
        ) from exc
    return Fernet, InvalidToken


def _chmod_if_posix(path: Path, mode: int) -> None:
    if os.name == "posix":
        try:
            os.chmod(path, mode)
        except OSError:
            pass


def _atomic_write_bytes(path: Path, data: bytes, mode: int) -> None:
    """Write a file atomically with the given POSIX mode (0600 for keys)."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _chmod_if_posix(tmp, mode)
    os.replace(tmp, path)
    _chmod_if_posix(path, mode)


def load_or_create_fernet_key(key_path: Path) -> bytes:
    """Load a Fernet key from ``key_path`` or create one atomically (0600).

    POSIX rules:
    - the key file must not be readable/writable by group or others
      (mode & 0o077) — a too-open key file RAISES SecretStoreError;
    - the freshly created key file is written with mode 0600 and the
      created directory (if any) with mode 0700.
    An invalid/corrupted key RAISES SecretStoreError. The key is never
    logged and never written into the store file.
    """
    Fernet, _InvalidToken = _fernet_module()
    key_path = Path(key_path)
    if key_path.exists():
        if os.name == "posix":
            try:
                mode = stat.S_IMODE(key_path.stat().st_mode)
            except OSError as exc:
                raise SecretStoreError(
                    f"Failed to stat key file '{key_path}': {exc}"
                ) from exc
            if mode & 0o077:
                raise SecretStoreError(
                    f"Key file '{key_path}' has too-open permissions "
                    f"(mode {oct(mode)}); group/others access is forbidden. "
                    f"Run: chmod 600 {key_path}"
                )
        try:
            raw = key_path.read_bytes().strip()
        except OSError as exc:
            raise SecretStoreError(
                f"Failed to read key file '{key_path}': {exc}"
            ) from exc
        if not raw:
            raise SecretStoreError(f"Key file '{key_path}' is empty")
        try:
            Fernet(raw)  # validation only; the key itself is never logged
        except Exception as exc:
            raise SecretStoreError(
                f"Key file '{key_path}' does not contain a valid Fernet key"
            ) from exc
        return raw
    # No key yet: create the directory chain (0700 on every level we create)
    # and the key file (0600).
    parent = key_path.parent
    if not parent.exists():
        missing: list[Path] = []
        cur = parent
        while not cur.exists():
            missing.append(cur)
            cur = cur.parent
        parent.mkdir(parents=True, exist_ok=True)
        # mkdir applies the process umask; chmod every created level so the
        # key's directory chain is 0700 regardless of umask.
        for directory in reversed(missing):
            _chmod_if_posix(directory, 0o700)
    key = Fernet.generate_key()
    _atomic_write_bytes(key_path, key + b"\n", 0o600)
    return key


class FernetFileSecretStore:
    """Encrypted JSON file backend (cryptography.fernet), for server mode.

    File format::

        {"backend": "fernet", "secrets": {"<key_id>": "<fernet token>"}}

    Every value is encrypted separately with the Fernet key loaded from
    ``key_path`` (or passed explicitly as ``key``). The key is NEVER stored
    in the store file and never logged. Writes are atomic; on POSIX the
    store file is written with mode 0600. A corrupted store RAISES
    StoreCorruptedError; a store written by another backend RAISES
    SecretStoreError; a failed decryption (wrong key / damaged token)
    RAISES SecretStoreError instead of silently returning None.
    """

    def __init__(
        self,
        path: Path,
        key_path: Optional[Path] = None,
        *,
        key: Optional[bytes] = None,
    ):
        if key is None and key_path is None:
            raise SecretStoreError(
                "FernetFileSecretStore requires a key file path or an "
                "explicit key"
            )
        Fernet, InvalidToken = _fernet_module()
        self._InvalidToken = InvalidToken
        if key is None:
            key = load_or_create_fernet_key(Path(key_path))
        self.path = Path(path)
        self.key_path = Path(key_path) if key_path is not None else None
        self._key = key
        try:
            self._fernet = Fernet(key)
        except Exception as exc:
            raise SecretStoreError(
                "Invalid Fernet key supplied to FernetFileSecretStore"
            ) from exc
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _read(self) -> dict:
        data = _read_json_strict(self.path)
        if data and data.get("backend") != "fernet":
            raise SecretStoreError(
                f"Store file '{self.path}' was not written by "
                f"FernetFileSecretStore (backend={data.get('backend')!r}). "
                f"Refusing to mix backends."
            )
        secrets_map = data.get("secrets", {})
        if not isinstance(secrets_map, dict):
            raise StoreCorruptedError(
                f"Store file '{self.path}' has unexpected secrets structure"
            )
        return data

    def _write(self, secrets: dict[str, str]) -> None:
        _atomic_write_json(self.path, {
            "backend": "fernet",
            "secrets": secrets,
        })
        _chmod_if_posix(self.path, 0o600)

    def set_secret(self, key_id: str, secret: str) -> None:
        if not secret:
            raise ValueError("Refusing to store an empty secret")
        data = self._read()
        token = self._fernet.encrypt(secret.encode("utf-8")).decode("ascii")
        secrets = dict(data.get("secrets", {}))
        secrets[key_id] = token
        self._write(secrets)

    def get_secret(self, key_id: str) -> Optional[str]:
        data = self._read()
        token = data.get("secrets", {}).get(key_id)
        if token is None:
            return None
        if not isinstance(token, str):
            raise StoreCorruptedError(
                f"Secret '{key_id}' in store '{self.path}' is not a string token"
            )
        try:
            return self._fernet.decrypt(token.encode("ascii")).decode("utf-8")
        except self._InvalidToken as exc:
            raise SecretStoreError(
                f"Failed to decrypt secret '{key_id}' in '{self.path}': "
                f"wrong key or corrupted token."
            ) from exc
        except SecretStoreError:
            raise
        except Exception as exc:
            raise SecretStoreError(
                f"Failed to decode secret '{key_id}' in '{self.path}': {exc}"
            ) from exc

    def delete_secret(self, key_id: str) -> None:
        data = self._read()
        secrets = dict(data.get("secrets", {}))
        if key_id in secrets:
            del secrets[key_id]
            self._write(secrets)


def server_secret_store(
    directory: Path, *, env: Optional[Mapping[str, str]] = None
) -> SecretStore:
    """Explicit SERVER backend: encrypted Fernet file store.

    Key file: ``GEPA_STUDIO_SECRET_KEY_FILE`` when set, otherwise
    ``directory / "secrets.key"``; the key is created when missing (0600).
    Returns ``FernetFileSecretStore(directory / "secrets.json", key_path)``.
    There is NO plaintext fallback under any condition.
    """
    environ = os.environ if env is None else env
    directory = Path(directory)
    raw_key_file = str(environ.get("GEPA_STUDIO_SECRET_KEY_FILE", "")).strip()
    key_path = Path(raw_key_file) if raw_key_file else directory / "secrets.key"
    key = load_or_create_fernet_key(key_path)
    return FernetFileSecretStore(directory / "secrets.json", key_path, key=key)


def default_secret_store(directory: Path) -> SecretStore:
    """Default backend: DPAPI on Windows; EXPLICIT choice elsewhere.

    On Windows the default is DpapiSecretStore (OS-encrypted, CurrentUser
    scope); a DPAPI failure RAISES — there is no silent plaintext fallback.

    On other platforms NO backend is enabled automatically (revision 4):
    silently returning FileSecretStore would enable INSECURE plaintext
    without the caller's decision. This function RAISES instead; the caller
    must choose a backend explicitly — use server_secret_store(directory)
    for the encrypted server backend (Fernet file store), FileSecretStore
    only as an explicit dev/test opt-in, or a keyring/secrets-manager
    implementation of the SecretStore protocol.
    """
    path = directory / "secrets.json"
    if _dpapi_available():
        return DpapiSecretStore(path)
    raise SecretStoreError(
        "No protected secret store is available on this platform: DPAPI "
        "requires Windows. Choose a SecretStore backend explicitly — "
        "server_secret_store(directory) provides the encrypted Fernet file "
        "backend for server deployments; FileSecretStore is INSECURE "
        "plaintext and only allowed as an explicit dev/test opt-in; a "
        "keyring/secrets-manager implementation of the SecretStore protocol "
        "is another option. No automatic plaintext fallback is performed."
    )
