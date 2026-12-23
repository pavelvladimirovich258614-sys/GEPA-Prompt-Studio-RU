"""Server security: encrypted SecretStore, login auth, server CLI launcher.

Closed instance on a Linux VPS behind a reverse proxy (HTTPS):
- FernetFileSecretStore / server_secret_store — encrypted secret storage,
  explicit server backend, no plaintext fallback;
- app/auth.py — password hashes, signed session cookie, guard and routes;
- app/__main__.py — --public-url / --secret-store / --hash-password,
  fail-closed when the public URL is set without configured auth.

All secrets in these tests are fake. No network access (conftest blocks it).
"""

import base64
import os
import stat
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from gepa_studio import secrets as secrets_mod
from gepa_studio.app import create_app
from gepa_studio.app import auth as auth_mod
from gepa_studio.app import __main__ as cli_mod
from gepa_studio.secrets import (
    FernetFileSecretStore,
    FileSecretStore,
    SecretStoreError,
    StoreCorruptedError,
    load_or_create_fernet_key,
    server_secret_store,
)

PORT = 8765

FAKE_SECRET = "sk-fake-server-secret-0123456789"
FAKE_PASSWORD = "test-password-123"
FAKE_USER = "owner"
FAKE_SESSION_SECRET = "s" * 48


def _fernet_store(tmp_path: Path, name: str = "data") -> FernetFileSecretStore:
    base = tmp_path / name
    base.mkdir(parents=True, exist_ok=True)
    return FernetFileSecretStore(base / "secrets.json", base / "secrets.key")


# ===========================================================================
# 1. FernetFileSecretStore / server_secret_store
# ===========================================================================

class TestFernetFileSecretStore:
    def test_set_get_delete_roundtrip(self, tmp_path):
        store = _fernet_store(tmp_path)
        assert store.get_secret("provider_openai") is None
        store.set_secret("provider_openai", FAKE_SECRET)
        assert store.get_secret("provider_openai") == FAKE_SECRET
        store.set_secret("provider_openai", "second-fake-value")
        assert store.get_secret("provider_openai") == "second-fake-value"
        store.delete_secret("provider_openai")
        assert store.get_secret("provider_openai") is None
        # Deleting a missing key is a no-op.
        store.delete_secret("missing")

    def test_plaintext_secret_is_not_in_store_file(self, tmp_path):
        store = _fernet_store(tmp_path)
        store.set_secret("provider_openai", FAKE_SECRET)
        raw = store.path.read_text(encoding="utf-8")
        assert FAKE_SECRET not in raw
        assert "provider_openai" in raw  # key ids stay readable, values do not

    def test_store_file_header_is_fernet(self, tmp_path):
        store = _fernet_store(tmp_path)
        store.set_secret("k", FAKE_SECRET)
        import json

        data = json.loads(store.path.read_text(encoding="utf-8"))
        assert data["backend"] == "fernet"
        assert set(data["secrets"]) == {"k"}

    def test_key_is_separate_from_store_file(self, tmp_path):
        store = _fernet_store(tmp_path)
        store.set_secret("k", FAKE_SECRET)
        key_text = (tmp_path / "data" / "secrets.key").read_text(encoding="utf-8").strip()
        store_text = store.path.read_text(encoding="utf-8")
        assert key_text
        assert key_text not in store_text

    @pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
    def test_key_and_store_have_0600_permissions(self, tmp_path):
        store = _fernet_store(tmp_path)
        store.set_secret("k", FAKE_SECRET)
        key_mode = stat.S_IMODE((tmp_path / "data" / "secrets.key").stat().st_mode)
        store_mode = stat.S_IMODE(store.path.stat().st_mode)
        assert key_mode == 0o600
        assert store_mode == 0o600

    @pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
    def test_created_key_directory_has_0700(self, tmp_path):
        key_file = tmp_path / "fresh_dir" / "nested" / "secrets.key"
        load_or_create_fernet_key(key_file)
        mode = stat.S_IMODE(key_file.parent.parent.stat().st_mode)
        assert mode == 0o700

    def test_wrong_key_raises_decrypt_error(self, tmp_path):
        base = tmp_path / "data"
        base.mkdir()
        store = FernetFileSecretStore(base / "secrets.json", base / "key_one")
        store.set_secret("k", FAKE_SECRET)
        other = FernetFileSecretStore(base / "secrets.json", base / "key_two")
        with pytest.raises(SecretStoreError):
            other.get_secret("k")

    def test_corrupted_token_raises_decrypt_error(self, tmp_path):
        store = _fernet_store(tmp_path)
        store.set_secret("k", FAKE_SECRET)
        import json

        data = json.loads(store.path.read_text(encoding="utf-8"))
        data["secrets"]["k"] = "not-a-valid-fernet-token"
        store.path.write_text(json.dumps(data), encoding="utf-8")
        with pytest.raises(SecretStoreError):
            store.get_secret("k")

    def test_corrupted_json_raises_store_corrupted(self, tmp_path):
        store = _fernet_store(tmp_path)
        store.path.write_text("{not json", encoding="utf-8")
        with pytest.raises(StoreCorruptedError):
            store.get_secret("k")
        with pytest.raises(StoreCorruptedError):
            store.set_secret("k", FAKE_SECRET)

    def test_foreign_backend_raises(self, tmp_path):
        store = _fernet_store(tmp_path)
        store.path.write_text(
            '{"backend": "plaintext", "secrets": {}}', encoding="utf-8"
        )
        with pytest.raises(SecretStoreError):
            store.get_secret("k")
        with pytest.raises(SecretStoreError):
            store.set_secret("k", FAKE_SECRET)

    def test_empty_secret_raises_value_error(self, tmp_path):
        store = _fernet_store(tmp_path)
        with pytest.raises(ValueError):
            store.set_secret("k", "")

    def test_constructor_requires_key_source(self, tmp_path):
        with pytest.raises(SecretStoreError):
            FernetFileSecretStore(tmp_path / "secrets.json")

    def test_explicit_key_is_accepted(self, tmp_path):
        base = tmp_path / "data"
        base.mkdir()
        key = load_or_create_fernet_key(base / "secrets.key")
        store = FernetFileSecretStore(base / "secrets.json", key=key)
        store.set_secret("k", FAKE_SECRET)
        assert store.get_secret("k") == FAKE_SECRET


class TestLoadOrCreateFernetKey:
    def test_creates_valid_key_and_does_not_overwrite(self, tmp_path):
        key_path = tmp_path / "secrets.key"
        first = load_or_create_fernet_key(key_path)
        assert key_path.exists()
        content = key_path.read_bytes()
        second = load_or_create_fernet_key(key_path)
        assert first == second
        assert key_path.read_bytes() == content  # existing key untouched

    def test_valid_existing_key_is_read(self, tmp_path):
        from cryptography.fernet import Fernet

        key_path = tmp_path / "manual.key"
        key = Fernet.generate_key()
        key_path.write_bytes(key + b"\n")
        if os.name == "posix":
            os.chmod(key_path, 0o600)
        assert load_or_create_fernet_key(key_path) == key

    def test_invalid_key_file_raises(self, tmp_path):
        key_path = tmp_path / "bad.key"
        key_path.write_text("this-is-not-a-fernet-key", encoding="utf-8")
        if os.name == "posix":
            os.chmod(key_path, 0o600)
        with pytest.raises(SecretStoreError):
            load_or_create_fernet_key(key_path)

    def test_empty_key_file_raises(self, tmp_path):
        key_path = tmp_path / "empty.key"
        key_path.write_text("", encoding="utf-8")
        if os.name == "posix":
            os.chmod(key_path, 0o600)
        with pytest.raises(SecretStoreError):
            load_or_create_fernet_key(key_path)

    @pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
    def test_too_open_key_permissions_raise(self, tmp_path):
        key_path = tmp_path / "loose.key"
        load_or_create_fernet_key(key_path)
        os.chmod(key_path, 0o644)
        with pytest.raises(SecretStoreError):
            load_or_create_fernet_key(key_path)


class TestServerSecretStore:
    def test_creates_key_and_returns_fernet_store(self, tmp_path):
        store = server_secret_store(tmp_path, env={})
        assert isinstance(store, FernetFileSecretStore)
        assert not isinstance(store, FileSecretStore)
        assert (tmp_path / "secrets.key").exists()
        store.set_secret("k", FAKE_SECRET)
        assert store.get_secret("k") == FAKE_SECRET
        # Roundtrip through a second instance (same default key file).
        again = server_secret_store(tmp_path, env={})
        assert again.get_secret("k") == FAKE_SECRET

    def test_respects_secret_key_file_env(self, tmp_path):
        key_file = tmp_path / "elsewhere" / "custom.key"
        store = server_secret_store(
            tmp_path / "data", env={"GEPA_STUDIO_SECRET_KEY_FILE": str(key_file)}
        )
        assert key_file.exists()
        assert not (tmp_path / "data" / "secrets.key").exists()
        store.set_secret("k", FAKE_SECRET)
        assert store.get_secret("k") == FAKE_SECRET

    def test_store_file_does_not_contain_plaintext(self, tmp_path):
        store = server_secret_store(tmp_path, env={})
        store.set_secret("k", FAKE_SECRET)
        raw = (tmp_path / "secrets.json").read_text(encoding="utf-8")
        assert FAKE_SECRET not in raw
        assert '"backend": "fernet"' in raw

    def test_default_secret_store_still_raises_on_linux(self, tmp_path, monkeypatch):
        monkeypatch.setattr(secrets_mod, "_dpapi_available", lambda: False)
        with pytest.raises(SecretStoreError) as excinfo:
            secrets_mod.default_secret_store(tmp_path)
        assert "server_secret_store" in str(excinfo.value)


# ===========================================================================
# 2. Passwords and session tokens
# ===========================================================================

class TestPasswordHashing:
    def test_hash_and_verify(self):
        password_hash = auth_mod.hash_password(FAKE_PASSWORD, iterations=1000)
        assert password_hash.startswith("pbkdf2_sha256$1000$")
        assert FAKE_PASSWORD not in password_hash
        assert auth_mod.verify_password(FAKE_PASSWORD, password_hash) is True
        assert auth_mod.verify_password("wrong-password", password_hash) is False

    def test_hash_format_has_four_parts_with_salt_and_digest(self):
        password_hash = auth_mod.hash_password(FAKE_PASSWORD, iterations=1000)
        prefix, iterations, salt_b64, digest_b64 = password_hash.split("$")
        assert prefix == "pbkdf2_sha256"
        assert iterations == "1000"
        assert len(base64.b64decode(salt_b64)) == 16
        assert len(base64.b64decode(digest_b64)) == 32

    def test_same_password_produces_different_hashes(self):
        h1 = auth_mod.hash_password(FAKE_PASSWORD, iterations=1000)
        h2 = auth_mod.hash_password(FAKE_PASSWORD, iterations=1000)
        assert h1 != h2

    def test_empty_password_raises(self):
        with pytest.raises(ValueError):
            auth_mod.hash_password("")

    @pytest.mark.parametrize("garbage", [
        "",
        "not-a-hash",
        "pbkdf2_sha256$abc$xx$yy",
        "pbkdf2_sha256$1000$!!!$???",
        "pbkdf2_sha256$0$c2FsdA==$aGFzaA==",
        "md5$1000$c2FsdA==$aGFzaA==",
        "plain-password",
    ])
    def test_garbage_hash_returns_false(self, garbage):
        assert auth_mod.verify_password(FAKE_PASSWORD, garbage) is False


class TestSessionTokens:
    def _config(self, ttl: int = 3600) -> auth_mod.AuthConfig:
        return auth_mod.AuthConfig(
            username=FAKE_USER,
            password_hash="pbkdf2_sha256$1000$c2FsdA==$aGFzaA==",
            session_secret=FAKE_SESSION_SECRET.encode("utf-8"),
            cookie_name="gepa_session",
            session_ttl_seconds=ttl,
        )

    def test_token_format_and_validity(self):
        cfg = self._config()
        token = auth_mod.make_session_token(cfg, now=1_000)
        parts = token.split(".")
        assert len(parts) == 3
        assert parts[0] == "v1"
        assert parts[1] == "4600"
        assert auth_mod.verify_session_token(cfg, token, now=1_000) is True
        assert auth_mod.verify_session_token(cfg, token, now=4_599) is True
        assert auth_mod.verify_session_token(cfg, token, now=4_600) is False
        assert auth_mod.verify_session_token(cfg, token, now=9_000) is False

    def test_expired_token_is_rejected(self):
        cfg = self._config(ttl=10)
        token = auth_mod.make_session_token(cfg, now=100)
        assert auth_mod.verify_session_token(cfg, token, now=111) is False

    def test_tampered_token_is_rejected(self):
        cfg = self._config()
        token = auth_mod.make_session_token(cfg, now=1_000)
        version, expires, signature = token.split(".")
        # Changed expiry with the original signature.
        tampered = f"{version}.{int(expires) + 1}.{signature}"
        assert auth_mod.verify_session_token(cfg, tampered, now=1_000) is False
        # Changed signature.
        bad_sig = ("A" if signature[0] != "A" else "B") + signature[1:]
        assert auth_mod.verify_session_token(
            cfg, f"{version}.{expires}.{bad_sig}", now=1_000
        ) is False

    def test_token_from_another_secret_or_user_is_rejected(self):
        cfg = self._config()
        token = auth_mod.make_session_token(cfg, now=1_000)
        other_secret = auth_mod.AuthConfig(
            username=FAKE_USER,
            password_hash=cfg.password_hash,
            session_secret=("x" * 48).encode("utf-8"),
            session_ttl_seconds=3600,
        )
        assert auth_mod.verify_session_token(other_secret, token, now=1_000) is False
        other_user = auth_mod.AuthConfig(
            username="someone-else",
            password_hash=cfg.password_hash,
            session_secret=cfg.session_secret,
            session_ttl_seconds=3600,
        )
        assert auth_mod.verify_session_token(other_user, token, now=1_000) is False

    @pytest.mark.parametrize("garbage", [
        "", "v1", "v1.abc.sig", "v2.4600.sig", "v1.4600", "v1..sig",
        "v1.-5.sig", "garbage-token", "v1.4600.",
    ])
    def test_garbage_token_returns_false(self, garbage):
        cfg = self._config()
        assert auth_mod.verify_session_token(cfg, garbage, now=1_000) is False


class TestLoadAuthConfig:
    def _full_env(self) -> dict:
        return {
            "GEPA_STUDIO_AUTH_USER": FAKE_USER,
            "GEPA_STUDIO_AUTH_PASSWORD_HASH": auth_mod.hash_password(
                FAKE_PASSWORD, iterations=1000
            ),
            "GEPA_STUDIO_SESSION_SECRET": FAKE_SESSION_SECRET,
        }

    def test_none_when_nothing_is_set(self):
        assert auth_mod.load_auth_config(env={}) is None

    def test_full_config_is_loaded(self):
        env = self._full_env()
        env["GEPA_STUDIO_AUTH_COOKIE_TTL_SECONDS"] = "600"
        env["GEPA_STUDIO_AUTH_COOKIE_NAME"] = "custom_session"
        cfg = auth_mod.load_auth_config(env=env)
        assert cfg is not None
        assert cfg.username == FAKE_USER
        assert cfg.password_hash == env["GEPA_STUDIO_AUTH_PASSWORD_HASH"]
        assert cfg.session_secret == FAKE_SESSION_SECRET.encode("utf-8")
        assert cfg.session_ttl_seconds == 600
        assert cfg.cookie_name == "custom_session"

    def test_defaults_for_cookie_name_and_ttl(self):
        cfg = auth_mod.load_auth_config(env=self._full_env())
        assert cfg.cookie_name == "gepa_session"
        assert cfg.session_ttl_seconds == 43_200

    @pytest.mark.parametrize("env,missing_var", [
        (
            {"GEPA_STUDIO_AUTH_USER": FAKE_USER},
            "GEPA_STUDIO_AUTH_PASSWORD_HASH",
        ),
        (
            {
                "GEPA_STUDIO_AUTH_USER": FAKE_USER,
                "GEPA_STUDIO_SESSION_SECRET": FAKE_SESSION_SECRET,
            },
            "GEPA_STUDIO_AUTH_PASSWORD_HASH",
        ),
        (
            {
                "GEPA_STUDIO_AUTH_PASSWORD_HASH": "pbkdf2_sha256$1$x$y",
                "GEPA_STUDIO_SESSION_SECRET": FAKE_SESSION_SECRET,
            },
            "GEPA_STUDIO_AUTH_USER",
        ),
        (
            {
                "GEPA_STUDIO_AUTH_USER": FAKE_USER,
                "GEPA_STUDIO_AUTH_PASSWORD_HASH": "pbkdf2_sha256$1$x$y",
            },
            "GEPA_STUDIO_SESSION_SECRET",
        ),
    ])
    def test_partial_config_raises_with_missing_name(self, env, missing_var):
        with pytest.raises(auth_mod.AuthConfigError) as excinfo:
            auth_mod.load_auth_config(env=env)
        assert missing_var in str(excinfo.value)
        # Russian message.
        assert any("А" <= ch <= "я" for ch in str(excinfo.value))

    def test_short_session_secret_raises(self):
        env = self._full_env()
        env["GEPA_STUDIO_SESSION_SECRET"] = "too-short"
        with pytest.raises(auth_mod.AuthConfigError):
            auth_mod.load_auth_config(env=env)

    @pytest.mark.parametrize("bad_ttl", ["abc", "0", "-10", "1.5"])
    def test_bad_cookie_ttl_raises(self, bad_ttl):
        env = self._full_env()
        env["GEPA_STUDIO_AUTH_COOKIE_TTL_SECONDS"] = bad_ttl
        with pytest.raises(auth_mod.AuthConfigError):
            auth_mod.load_auth_config(env=env)


# ===========================================================================
# 3. Path guard helpers
# ===========================================================================

class TestAuthPathHelpers:
    def test_public_paths(self):
        for path in auth_mod.AUTH_PUBLIC_PATHS:
            assert auth_mod.auth_required_for_path(path) is False

    def test_trailing_slash_is_normalized(self):
        assert auth_mod.auth_required_for_path("/login/") is False
        assert auth_mod.auth_required_for_path("/api/auth/status/") is False

    def test_everything_else_requires_auth(self):
        for path in ["/", "/static/app.js", "/api/state", "/api/tasks",
                     "/api/auth/login/extra", "/admin", "/index.html"]:
            assert auth_mod.auth_required_for_path(path) is True

    def test_public_paths_constant(self):
        assert auth_mod.AUTH_PUBLIC_PATHS == frozenset({
            "/login", "/api/auth/login", "/api/auth/status", "/api/auth/logout",
            # Favicon assets are public so tabs/login load them without a session.
            "/favicon.ico", "/favicon.svg", "/apple-touch-icon.png",
        })

    def test_only_exact_icon_paths_are_public(self):
        # Anything else stays closed — including other static paths.
        for public in ("/favicon.ico", "/favicon.svg", "/apple-touch-icon.png"):
            assert auth_mod.auth_required_for_path(public) is False
        for closed in ("/", "/app.js", "/static/favicon.svg", "/favicons/x.ico",
                       "/api/state", "/login/extra"):
            assert auth_mod.auth_required_for_path(closed) is True


# ===========================================================================
# 4. Integration through the real app (middleware + routes)
# ===========================================================================

def _auth_config() -> auth_mod.AuthConfig:
    return auth_mod.AuthConfig(
        username=FAKE_USER,
        password_hash=auth_mod.hash_password(FAKE_PASSWORD, iterations=1000),
        session_secret=FAKE_SESSION_SECRET.encode("utf-8"),
        cookie_name="gepa_session",
        session_ttl_seconds=3600,
    )


def make_auth_client(tmp_path, *, with_auth: bool = True):
    data_dir = tmp_path / ".gepa_studio"
    cfg = _auth_config() if with_auth else None
    app = create_app(
        data_dir=data_dir,
        demo_mode=True,
        port=PORT,
        secret_store=FileSecretStore(data_dir / "secrets.json"),
        auth_config=cfg,
    )
    auth_mod.register_auth_routes(app)
    client = TestClient(app, base_url=f"http://127.0.0.1:{PORT}")
    return client, app, cfg


def _login(client: TestClient, username: str = FAKE_USER,
           password: str = FAKE_PASSWORD):
    return client.post(
        "/api/auth/login",
        json={"username": username, "password": password},
        headers={"X-Studio-Request": "1"},
    )


class TestAuthIntegration:
    def test_page_redirects_to_login_without_cookie(self, tmp_path):
        client, _, _ = make_auth_client(tmp_path)
        response = client.get("/", follow_redirects=False)
        assert response.status_code == 302
        assert response.headers["location"] == "/login"
        assert "no-store" in response.headers.get("cache-control", "")

    def test_api_returns_401_json_without_cookie(self, tmp_path):
        client, _, _ = make_auth_client(tmp_path)
        response = client.get("/api/state")
        assert response.status_code == 401
        assert response.json() == {
            "detail": "Требуется вход: авторизуйтесь на странице входа."
        }
        assert "GEPA-Prompt-Studio-RU" not in response.text

    def test_static_requires_auth(self, tmp_path):
        client, _, _ = make_auth_client(tmp_path)
        response = client.get("/static/app.js", follow_redirects=False)
        assert response.status_code == 302

    def test_login_page_available_without_cookie(self, tmp_path):
        client, _, _ = make_auth_client(tmp_path)
        response = client.get("/login", follow_redirects=False)
        assert response.status_code == 200
        text = response.text
        assert "text/html" in response.headers["content-type"]
        # Self-contained Russian page: no CDN, no localStorage.
        assert "localStorage" not in text
        assert "http://" not in text.replace("http://www.w3.org", "")
        assert "https://" not in text
        assert "/api/auth/login" in text
        assert "X-Studio-Request" in text
        assert "Вход" in text

    def test_status_available_without_cookie(self, tmp_path):
        client, _, _ = make_auth_client(tmp_path)
        response = client.get("/api/auth/status")
        assert response.status_code == 200
        assert response.json() == {"auth_required": True, "authenticated": False}

    def test_wrong_password_401_without_cookie(self, tmp_path):
        client, _, _ = make_auth_client(tmp_path)
        response = _login(client, password="wrong-password")
        assert response.status_code == 401
        assert response.json() == {"detail": "Неверный логин или пароль."}
        assert "set-cookie" not in response.headers

    def test_wrong_username_401(self, tmp_path):
        client, _, _ = make_auth_client(tmp_path)
        response = _login(client, username="nobody")
        assert response.status_code == 401
        assert "set-cookie" not in response.headers

    def test_correct_login_sets_cookie_and_grants_access(self, tmp_path):
        client, _, cfg = make_auth_client(tmp_path)
        response = _login(client)
        assert response.status_code == 200
        assert response.json() == {"ok": True}
        set_cookie = response.headers["set-cookie"]
        assert cfg.cookie_name in set_cookie
        assert "HttpOnly" in set_cookie
        assert "SameSite=strict" in set_cookie.replace("samesite", "SameSite")
        assert f"Max-Age={cfg.session_ttl_seconds}" in set_cookie
        assert "Path=/" in set_cookie
        # No token/hash leaked into the JSON body.
        assert cfg.password_hash not in response.text

        state = client.get("/api/state")
        assert state.status_code == 200
        assert state.json()["auth_required"] is True

        page = client.get("/", follow_redirects=False)
        assert page.status_code == 200

        status = client.get("/api/auth/status")
        assert status.json() == {"auth_required": True, "authenticated": True}

        login_page = client.get("/login", follow_redirects=False)
        assert login_page.status_code == 302
        assert login_page.headers["location"] == "/"

    def test_login_requires_csrf_header(self, tmp_path):
        client, _, _ = make_auth_client(tmp_path)
        response = client.post(
            "/api/auth/login",
            json={"username": FAKE_USER, "password": FAKE_PASSWORD},
        )
        assert response.status_code == 403

    def test_login_rejects_extra_fields(self, tmp_path):
        client, _, _ = make_auth_client(tmp_path)
        response = client.post(
            "/api/auth/login",
            json={
                "username": FAKE_USER,
                "password": FAKE_PASSWORD,
                "is_admin": True,
            },
            headers={"X-Studio-Request": "1"},
        )
        assert response.status_code == 400

    def test_logout_clears_cookie_and_revokes_access(self, tmp_path):
        client, _, _ = make_auth_client(tmp_path)
        assert _login(client).status_code == 200
        assert client.get("/api/state").status_code == 200

        response = client.post(
            "/api/auth/logout", headers={"X-Studio-Request": "1"}
        )
        assert response.status_code == 200
        assert response.json() == {"ok": True}
        set_cookie = response.headers.get("set-cookie", "")
        assert "Max-Age=0" in set_cookie or "max-age=0" in set_cookie.lower()

        assert client.get("/api/state").status_code == 401
        assert client.get("/", follow_redirects=False).status_code == 302

    def test_valid_cookie_does_not_bypass_host_guard(self, tmp_path):
        client, _, _ = make_auth_client(tmp_path)
        assert _login(client).status_code == 200
        response = client.get("/api/state", headers={"Host": "evil.example"})
        assert response.status_code == 403
        assert "GEPA-Prompt-Studio-RU" not in response.text

    def test_invalid_cookie_value_is_not_authenticated(self, tmp_path):
        client, _, _ = make_auth_client(tmp_path)
        client.cookies.set("gepa_session", "v1.9999999999.forged")
        assert client.get("/api/state").status_code == 401

    def test_secure_cookie_when_https(self, tmp_path):
        data_dir = tmp_path / ".gepa_studio"
        cfg = _auth_config()
        app = create_app(
            data_dir=data_dir,
            demo_mode=True,
            port=PORT,
            secret_store=FileSecretStore(data_dir / "secrets.json"),
            auth_config=cfg,
        )
        auth_mod.register_auth_routes(app)
        client = TestClient(app, base_url=f"https://127.0.0.1:{PORT}")
        response = _login(client)
        assert response.status_code == 200
        assert "Secure" in response.headers["set-cookie"]

    def test_secure_cookie_env_override(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GEPA_STUDIO_COOKIE_SECURE", "1")
        client, _, _ = make_auth_client(tmp_path)
        response = _login(client)
        assert response.status_code == 200
        assert "Secure" in response.headers["set-cookie"]

    def test_login_when_auth_not_configured_returns_400(self, tmp_path):
        client, _, _ = make_auth_client(tmp_path, with_auth=False)
        response = client.post(
            "/api/auth/login",
            json={"username": FAKE_USER, "password": FAKE_PASSWORD},
            headers={"X-Studio-Request": "1"},
        )
        assert response.status_code == 400
        assert response.json() == {
            "detail": "Вход не настроен: сервер работает без авторизации."
        }

    def test_regression_without_auth_config(self, tmp_path):
        client, _, _ = make_auth_client(tmp_path, with_auth=False)
        assert client.get("/api/state").status_code == 200
        assert client.get("/", follow_redirects=False).status_code == 200
        assert client.get("/api/auth/status").json() == {
            "auth_required": False,
            "authenticated": True,
        }
        assert client.get("/login", follow_redirects=False).status_code == 200


# ===========================================================================
# 5. CLI launcher (app/__main__.py)
# ===========================================================================

class TestCliParser:
    def test_defaults(self):
        args = cli_mod.build_parser().parse_args([])
        assert args.port == 8765
        assert args.demo is False
        assert args.enable_live is False
        assert args.secret_store == "auto"
        assert args.data_dir is None
        assert args.public_url is None
        assert args.allowed_hosts is None
        assert args.hash_password is False

    def test_parses_server_options(self):
        args = cli_mod.build_parser().parse_args([
            "--port", "9000",
            "--public-url", "https://gepa-studio.cc.cd",
            "--allowed-hosts", "a.example,b.example",
            "--secret-store", "fernet",
            "--data-dir", "/var/lib/gepa",
            "--demo",
            "--enable-live",
        ])
        assert args.port == 9000
        assert args.public_url == "https://gepa-studio.cc.cd"
        assert args.allowed_hosts == "a.example,b.example"
        assert args.secret_store == "fernet"
        assert args.data_dir == "/var/lib/gepa"
        assert args.demo is True
        assert args.enable_live is True

    def test_invalid_secret_store_choice_rejected(self):
        with pytest.raises(SystemExit):
            cli_mod.build_parser().parse_args(["--secret-store", "dpapi"])


class TestCliPublicUrl:
    def test_https_domain_is_accepted(self):
        host, origin = cli_mod._parse_public_url("https://gepa-studio.cc.cd/")
        assert host == "gepa-studio.cc.cd"
        assert origin == "https://gepa-studio.cc.cd"

    def test_http_loopback_is_accepted(self):
        host, origin = cli_mod._parse_public_url("http://127.0.0.1:8765")
        assert host == "127.0.0.1"
        assert origin == "http://127.0.0.1:8765"

    @pytest.mark.parametrize("url", [
        "http://gepa-studio.cc.cd",
        "ftp://gepa-studio.cc.cd",
        "gepa-studio.cc.cd",
        "https://",
        "",
    ])
    def test_bad_public_url_rejected(self, url):
        with pytest.raises(ValueError):
            cli_mod._parse_public_url(url)


def _auth_env(monkeypatch):
    monkeypatch.setenv("GEPA_STUDIO_AUTH_USER", FAKE_USER)
    monkeypatch.setenv(
        "GEPA_STUDIO_AUTH_PASSWORD_HASH",
        auth_mod.hash_password(FAKE_PASSWORD, iterations=1000),
    )
    monkeypatch.setenv("GEPA_STUDIO_SESSION_SECRET", FAKE_SESSION_SECRET)


def _clear_auth_env(monkeypatch):
    for name in (
        "GEPA_STUDIO_AUTH_USER",
        "GEPA_STUDIO_AUTH_PASSWORD_HASH",
        "GEPA_STUDIO_SESSION_SECRET",
    ):
        monkeypatch.delenv(name, raising=False)


class TestCliMain:
    @pytest.fixture(autouse=True)
    def _fast_port_check(self, monkeypatch):
        monkeypatch.setattr(cli_mod, "_port_is_free", lambda port: True)

    def _install_uvicorn_spy(self, monkeypatch):
        calls = []

        def fake_run(app, **kwargs):
            calls.append((app, kwargs))

        import uvicorn

        monkeypatch.setattr(uvicorn, "run", fake_run)
        return calls

    def test_hash_password_mode(self, tmp_path, monkeypatch, capsys):
        _clear_auth_env(monkeypatch)
        import getpass

        monkeypatch.setattr(getpass, "getpass", lambda prompt="": "my-secret-pw")
        import uvicorn

        def _must_not_start(app, **kwargs):  # pragma: no cover - guard
            raise AssertionError("uvicorn.run must not be called")

        monkeypatch.setattr(uvicorn, "run", _must_not_start)

        code = cli_mod.main(["--hash-password"])
        assert code == 0
        printed = capsys.readouterr().out.strip().splitlines()[-1]
        assert printed.startswith("pbkdf2_sha256$")
        assert "my-secret-pw" not in printed
        assert auth_mod.verify_password("my-secret-pw", printed) is True

    def test_public_url_without_auth_fails_closed(self, tmp_path, monkeypatch, capsys):
        _clear_auth_env(monkeypatch)
        calls = self._install_uvicorn_spy(monkeypatch)
        code = cli_mod.main([
            "--public-url", "https://gepa-studio.cc.cd",
            "--data-dir", str(tmp_path / "data"),
            "--secret-store", "fernet",
            "--demo",
        ])
        assert code == 1
        assert calls == []
        err = capsys.readouterr().err
        assert "Ошибка" in err
        assert "GEPA_STUDIO_AUTH_USER" in err

    def test_bad_auth_config_returns_1(self, tmp_path, monkeypatch, capsys):
        _clear_auth_env(monkeypatch)
        monkeypatch.setenv("GEPA_STUDIO_AUTH_USER", FAKE_USER)
        monkeypatch.setenv("GEPA_STUDIO_SESSION_SECRET", FAKE_SESSION_SECRET)
        calls = self._install_uvicorn_spy(monkeypatch)
        code = cli_mod.main([
            "--public-url", "https://gepa-studio.cc.cd",
            "--data-dir", str(tmp_path / "data"),
            "--secret-store", "fernet",
            "--demo",
        ])
        assert code == 1
        assert calls == []
        err = capsys.readouterr().err
        assert "Ошибка" in err
        assert "GEPA_STUDIO_AUTH_PASSWORD_HASH" in err

    def test_http_public_url_for_external_domain_rejected(
        self, tmp_path, monkeypatch, capsys
    ):
        _auth_env(monkeypatch)
        calls = self._install_uvicorn_spy(monkeypatch)
        code = cli_mod.main([
            "--public-url", "http://gepa-studio.cc.cd",
            "--data-dir", str(tmp_path / "data"),
            "--secret-store", "fernet",
            "--demo",
        ])
        assert code == 1
        assert calls == []
        err = capsys.readouterr().err
        assert "https" in err.lower()
        assert "Ошибка" in err

    def test_public_url_start_wires_hosts_origins_proxy_and_auth(
        self, tmp_path, monkeypatch, capsys
    ):
        _auth_env(monkeypatch)
        monkeypatch.delenv("GEPA_STUDIO_COOKIE_SECURE", raising=False)
        calls = self._install_uvicorn_spy(monkeypatch)
        data_dir = tmp_path / "data"
        code = cli_mod.main([
            "--port", "9101",
            "--public-url", "https://gepa-studio.cc.cd",
            "--allowed-hosts", "Extra.Example, other.example",
            "--secret-store", "fernet",
            "--data-dir", str(data_dir),
            "--demo",
        ])
        assert code == 0
        assert len(calls) == 1
        app, kwargs = calls[0]
        assert kwargs["host"] == "127.0.0.1"
        assert kwargs["port"] == 9101
        assert kwargs.get("proxy_headers") is True
        assert kwargs.get("forwarded_allow_ips") == "127.0.0.1"

        ctx = app.state.context
        assert "gepa-studio.cc.cd" in ctx.allowed_hosts
        assert "extra.example" in ctx.allowed_hosts
        assert "other.example" in ctx.allowed_hosts
        assert "127.0.0.1" in ctx.allowed_hosts  # loopback stays allowed
        assert ctx.public_origins == frozenset({"https://gepa-studio.cc.cd"})
        assert ctx.auth_config is not None
        assert ctx.demo_mode is True
        assert ctx.allow_live is False

        out = capsys.readouterr().out
        assert "https://gepa-studio.cc.cd" in out
        assert "Авторизация: включена" in out
        assert FAKE_SESSION_SECRET not in out
        assert ctx.auth_config.password_hash not in out

    def test_fernet_store_used_and_key_created(self, tmp_path, monkeypatch):
        _auth_env(monkeypatch)
        self._install_uvicorn_spy(monkeypatch)
        data_dir = tmp_path / "data"
        code = cli_mod.main([
            "--secret-store", "fernet",
            "--data-dir", str(data_dir),
            "--demo",
        ])
        assert code == 0
        assert (data_dir / "secrets.key").exists()

    def test_file_store_prints_insecure_warning(self, tmp_path, monkeypatch, capsys):
        _auth_env(monkeypatch)
        calls = self._install_uvicorn_spy(monkeypatch)
        data_dir = tmp_path / "data"
        code = cli_mod.main([
            "--secret-store", "file",
            "--data-dir", str(data_dir),
            "--demo",
        ])
        assert code == 0
        assert len(calls) == 1
        err = capsys.readouterr().err
        assert "ВНИМАНИЕ" in err
        assert "НЕ шифрование" in err

    def test_local_default_without_public_url(self, tmp_path, monkeypatch, capsys):
        _clear_auth_env(monkeypatch)
        calls = self._install_uvicorn_spy(monkeypatch)
        data_dir = tmp_path / "data"
        code = cli_mod.main([
            "--port", "9202",
            "--data-dir", str(data_dir),
            "--secret-store", "fernet",
            "--demo",
        ])
        assert code == 0
        assert len(calls) == 1
        _, kwargs = calls[0]
        assert kwargs["host"] == "127.0.0.1"
        assert kwargs["port"] == 9202
        assert "proxy_headers" not in kwargs
        assert "forwarded_allow_ips" not in kwargs
        out = capsys.readouterr().out
        assert "http://127.0.0.1:9202" in out
        assert "Авторизация: выключена" in out
        assert "ДЕМОНСТРАЦИОННЫЙ РЕЖИМ" in out

    def test_busy_port_returns_russian_error(self, tmp_path, monkeypatch, capsys):
        _clear_auth_env(monkeypatch)
        monkeypatch.setattr(cli_mod, "_port_is_free", lambda port: False)
        calls = self._install_uvicorn_spy(monkeypatch)
        code = cli_mod.main([
            "--data-dir", str(tmp_path / "data"),
            "--secret-store", "fernet",
            "--demo",
        ])
        assert code == 1
        assert calls == []
        err = capsys.readouterr().err
        assert "уже занят" in err

    def test_auto_secret_store_selects_protected_backend(
        self, tmp_path, monkeypatch, capsys
    ):
        _clear_auth_env(monkeypatch)
        self._install_uvicorn_spy(monkeypatch)
        data_dir = tmp_path / "data"
        code = cli_mod.main([
            "--data-dir", str(data_dir),
            "--secret-store", "auto",
            "--demo",
        ])
        assert code == 0
        store = cli_mod._build_secret_store("auto", data_dir)
        if os.name == "nt":
            from gepa_studio.secrets import DpapiSecretStore

            assert isinstance(store, DpapiSecretStore)
        else:
            assert isinstance(store, FernetFileSecretStore)
