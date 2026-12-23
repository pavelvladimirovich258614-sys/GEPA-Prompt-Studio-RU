"""Authentication for the closed (server) instance of the studio.

The local build has no login: it is bound to 127.0.0.1 only. A closed
instance published behind a reverse proxy (HTTPS) must not be readable by
anyone who knows the domain, so the server launcher enables a session
cookie login (``load_auth_config()`` reads the credentials from env).

The middleware in ``main.py`` already calls, for every request when
``ctx.auth_config is not None``::

    if _auth.auth_required_for_path(request.url.path):
        blocked = _auth.auth_guard_response(ctx.auth_config, request)
        if blocked is not None:
            return blocked

so this module MUST export exactly these names:

- ``AuthConfigError``, ``AuthConfig``, ``load_auth_config``
- ``hash_password``, ``verify_password``
- ``make_session_token``, ``verify_session_token``
- ``AUTH_PUBLIC_PATHS``, ``auth_required_for_path``, ``auth_guard_response``
- ``register_auth_routes`` (mounts /login and /api/auth/*)

Design:
- passwords are stored ONLY as PBKDF2-HMAC-SHA256 hashes
  (``pbkdf2_sha256$<iterations>$<salt_b64>$<hash_b64>``, stdlib hashlib);
- the session cookie carries a stateless HMAC-SHA256 token
  ``v1.<expires_unix>.<sig>`` (no server-side session storage);
- password and signature comparison use ``hmac.compare_digest``;
- no secret, password hash or token is ever returned in responses or logged;
- the login page is self-contained (inline CSS/JS, no CDN, no localStorage).
"""

import base64
import hashlib
import hmac
import os
import secrets
import time
from dataclasses import dataclass
from typing import Mapping, Optional

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, ConfigDict

__all__ = [
    "AuthConfig",
    "AuthConfigError",
    "AUTH_PUBLIC_PATHS",
    "auth_guard_response",
    "auth_required_for_path",
    "hash_password",
    "load_auth_config",
    "make_session_token",
    "register_auth_routes",
    "verify_password",
    "verify_session_token",
]

ENV_AUTH_USER = "GEPA_STUDIO_AUTH_USER"
ENV_AUTH_PASSWORD_HASH = "GEPA_STUDIO_AUTH_PASSWORD_HASH"
ENV_SESSION_SECRET = "GEPA_STUDIO_SESSION_SECRET"
ENV_COOKIE_TTL = "GEPA_STUDIO_AUTH_COOKIE_TTL_SECONDS"
ENV_COOKIE_NAME = "GEPA_STUDIO_AUTH_COOKIE_NAME"
ENV_COOKIE_SECURE = "GEPA_STUDIO_COOKIE_SECURE"

DEFAULT_COOKIE_NAME = "gepa_session"
DEFAULT_SESSION_TTL_SECONDS = 43_200  # 12 hours
MIN_SESSION_SECRET_LENGTH = 32
_DEFAULT_ITERATIONS = 260_000
_MAX_ITERATIONS = 5_000_000  # reject absurd values from a damaged hash

_PBKDF2_PREFIX = "pbkdf2_sha256"
_TOKEN_VERSION = "v1"

#: Paths reachable WITHOUT a valid session cookie (exact match only).
AUTH_PUBLIC_PATHS = frozenset({
    "/login",
    "/api/auth/login",
    "/api/auth/status",
    "/api/auth/logout",
    # Icons are PUBLIC so browser tabs/login page can load them without a
    # session; everything else stays behind authentication.
    "/favicon.ico",
    "/favicon.svg",
    "/apple-touch-icon.png",
})


class AuthConfigError(ValueError):
    """Authentication configuration error (Russian message for the operator)."""


@dataclass
class AuthConfig:
    """Runtime authentication settings (built by ``load_auth_config``)."""

    username: str
    password_hash: str
    session_secret: bytes
    cookie_name: str = DEFAULT_COOKIE_NAME
    session_ttl_seconds: int = DEFAULT_SESSION_TTL_SECONDS


# ---------------------------------------------------------------------------
# Configuration from environment
# ---------------------------------------------------------------------------

def load_auth_config(env: Optional[Mapping[str, str]] = None) -> Optional[AuthConfig]:
    """Build AuthConfig from environment; ``None`` when nothing is set.

    Every core variable must be present together:
    ``GEPA_STUDIO_AUTH_USER``, ``GEPA_STUDIO_AUTH_PASSWORD_HASH``,
    ``GEPA_STUDIO_SESSION_SECRET``. Optional:
    ``GEPA_STUDIO_AUTH_COOKIE_TTL_SECONDS`` (int > 0) and
    ``GEPA_STUDIO_AUTH_COOKIE_NAME``. A partial configuration is an error
    (fail-closed): the operator must not think the login is on when it is
    silently half-configured.
    """
    environ = os.environ if env is None else env
    raw_user = str(environ.get(ENV_AUTH_USER, "") or "").strip()
    raw_hash = str(environ.get(ENV_AUTH_PASSWORD_HASH, "") or "").strip()
    raw_secret = str(environ.get(ENV_SESSION_SECRET, "") or "").strip()

    missing = [
        name for name, value in (
            (ENV_AUTH_USER, raw_user),
            (ENV_AUTH_PASSWORD_HASH, raw_hash),
            (ENV_SESSION_SECRET, raw_secret),
        )
        if not value
    ]
    if len(missing) == 3:
        return None
    if missing:
        raise AuthConfigError(
            "Неполная настройка входа: не заданы переменные "
            + ", ".join(missing)
            + ". Задайте все три переменные ("
            + f"{ENV_AUTH_USER}, {ENV_AUTH_PASSWORD_HASH}, {ENV_SESSION_SECRET}"
            + ") или не задавайте ни одной."
        )

    session_secret = raw_secret.encode("utf-8")
    if len(raw_secret) < MIN_SESSION_SECRET_LENGTH:
        raise AuthConfigError(
            f"Слишком короткий секрет сессии: {ENV_SESSION_SECRET} должен "
            f"содержать не менее {MIN_SESSION_SECRET_LENGTH} символов."
        )

    raw_ttl = str(environ.get(ENV_COOKIE_TTL, "") or "").strip()
    if raw_ttl:
        try:
            ttl = int(raw_ttl)
        except ValueError:
            raise AuthConfigError(
                f"Некорректное значение {ENV_COOKIE_TTL}: ожидается целое "
                f"положительное число секунд."
            )
        if ttl <= 0:
            raise AuthConfigError(
                f"Некорректное значение {ENV_COOKIE_TTL}: срок жизни сессии "
                f"должен быть положительным числом секунд."
            )
    else:
        ttl = DEFAULT_SESSION_TTL_SECONDS

    cookie_name = str(environ.get(ENV_COOKIE_NAME, "") or "").strip()
    if not cookie_name:
        cookie_name = DEFAULT_COOKIE_NAME

    return AuthConfig(
        username=raw_user,
        password_hash=raw_hash,
        session_secret=session_secret,
        cookie_name=cookie_name,
        session_ttl_seconds=ttl,
    )


# ---------------------------------------------------------------------------
# Password hashing (PBKDF2-HMAC-SHA256, stdlib hashlib)
# ---------------------------------------------------------------------------

def hash_password(password: str, *, iterations: int = _DEFAULT_ITERATIONS) -> str:
    """Hash a password: ``pbkdf2_sha256$<iterations>$<salt_b64>$<hash_b64>``."""
    if not isinstance(password, str) or not password:
        raise ValueError("Пароль не может быть пустым.")
    if isinstance(iterations, bool) or not isinstance(iterations, int):
        raise ValueError("Число итераций должно быть целым.")
    if not 1 <= iterations <= _MAX_ITERATIONS:
        raise ValueError("Число итераций вне допустимого диапазона.")
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, iterations
    )
    salt_b64 = base64.b64encode(salt).decode("ascii")
    hash_b64 = base64.b64encode(digest).decode("ascii")
    return f"{_PBKDF2_PREFIX}${iterations}${salt_b64}${hash_b64}"


def verify_password(password: str, password_hash: str) -> bool:
    """Constant-time password check; any malformed hash yields False."""
    try:
        if not isinstance(password, str) or not isinstance(password_hash, str):
            return False
        parts = password_hash.split("$")
        if len(parts) != 4:
            return False
        prefix, iterations_text, salt_b64, hash_b64 = parts
        if prefix != _PBKDF2_PREFIX:
            return False
        iterations = int(iterations_text)
        if not 1 <= iterations <= _MAX_ITERATIONS:
            return False
        salt = base64.b64decode(salt_b64, validate=True)
        expected = base64.b64decode(hash_b64, validate=True)
        if not salt or not expected:
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), salt, iterations
        )
        return hmac.compare_digest(digest, expected)
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Stateless session tokens: v1.<expires_unix>.<sig>
# ---------------------------------------------------------------------------

def _b64url_nopad(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _session_signature(auth: AuthConfig, expires: int) -> str:
    message = f"{auth.username}:{expires}".encode("utf-8")
    digest = hmac.new(auth.session_secret, message, hashlib.sha256).digest()
    return _b64url_nopad(digest)


def _now_unix(now: Optional[int]) -> int:
    return int(now) if now is not None else int(time.time())


def make_session_token(auth: AuthConfig, *, now: Optional[int] = None) -> str:
    """Build a signed session token valid for ``auth.session_ttl_seconds``."""
    current = _now_unix(now)
    expires = current + int(auth.session_ttl_seconds)
    return f"{_TOKEN_VERSION}.{expires}.{_session_signature(auth, expires)}"


def verify_session_token(
    auth: AuthConfig, token: str, *, now: Optional[int] = None
) -> bool:
    """True only for a well-formed, correctly signed, unexpired token."""
    try:
        if not isinstance(token, str):
            return False
        parts = token.split(".")
        if len(parts) != 3:
            return False
        version, expires_text, signature = parts
        if version != _TOKEN_VERSION:
            return False
        if not expires_text.isdigit() or not signature:
            return False
        expires = int(expires_text)
        expected = _session_signature(auth, expires)
        if not hmac.compare_digest(signature, expected):
            return False
        return expires > _now_unix(now)
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Request guard (called from the main.py middleware)
# ---------------------------------------------------------------------------

def _normalize_path(path: str) -> str:
    text = path or "/"
    # Normalize a trailing slash (but keep the root path as "/").
    stripped = text.rstrip("/")
    return stripped or "/"


def auth_required_for_path(path: str) -> bool:
    """False only for the exact public paths; True for everything else."""
    return _normalize_path(path) not in AUTH_PUBLIC_PATHS


def auth_guard_response(auth: AuthConfig, request) -> Optional[Response]:
    """None when the session cookie is valid; else 401 (API) / 302 (pages)."""
    token = request.cookies.get(auth.cookie_name)
    if token and verify_session_token(auth, token):
        return None
    path = getattr(request.url, "path", "/") or "/"
    if path.startswith("/api/"):
        return JSONResponse(
            status_code=401,
            content={"detail": "Требуется вход: авторизуйтесь на странице входа."},
            headers={"Cache-Control": "no-store"},
        )
    return RedirectResponse(
        "/login",
        status_code=302,
        headers={"Cache-Control": "no-store"},
    )


# ---------------------------------------------------------------------------
# Routes: GET /login, POST /api/auth/login, POST /api/auth/logout,
#         GET /api/auth/status
# ---------------------------------------------------------------------------

class LoginBody(BaseModel):
    username: str
    password: str

    model_config = ConfigDict(extra="forbid")


def _context(request: Request):
    return getattr(request.app.state, "context", None)


def _auth_config(request: Request):
    ctx = _context(request)
    return getattr(ctx, "auth_config", None) if ctx is not None else None


def _cookie_secure(request: Request) -> bool:
    """Secure cookie for HTTPS (or an explicit env override)."""
    if str(os.environ.get(ENV_COOKIE_SECURE, "")).strip() == "1":
        return True
    try:
        return request.url.scheme == "https"
    except Exception:
        return False


def _cookie_kwargs(auth: Optional[AuthConfig], request: Request) -> dict:
    return {
        "key": auth.cookie_name if auth is not None else DEFAULT_COOKIE_NAME,
        "path": "/",
        "httponly": True,
        "samesite": "strict",
        "secure": _cookie_secure(request),
    }


_LOGIN_HTML = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#7c3aed">
<title>Вход — GEPA-Prompt-Studio-RU</title>
<link rel="icon" href="/favicon.ico" sizes="16x16 32x32 48x48">
<link rel="icon" href="/favicon.svg" type="image/svg+xml">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<link rel="shortcut icon" href="/favicon.ico">
<style>
  * { box-sizing: border-box; }
  body {
    margin: 0; min-height: 100vh; display: flex; align-items: center;
    justify-content: center; background: #10151c; color: #e6edf3;
    font-family: -apple-system, "Segoe UI", Roboto, Arial, sans-serif;
  }
  .card {
    width: 100%; max-width: 380px; margin: 16px; padding: 28px 24px;
    background: #18202b; border: 1px solid #2b3644; border-radius: 12px;
  }
  h1 { margin: 0 0 4px; font-size: 20px; }
  p.hint { margin: 0 0 20px; font-size: 13px; color: #93a1b1; }
  label { display: block; margin: 14px 0 6px; font-size: 13px; color: #b6c2cf; }
  input {
    width: 100%; padding: 10px 12px; font-size: 15px; color: #e6edf3;
    background: #0f151d; border: 1px solid #34414f; border-radius: 8px;
    outline: none;
  }
  input:focus { border-color: #4c8dff; }
  button {
    width: 100%; margin-top: 20px; padding: 11px 12px; font-size: 15px;
    font-weight: 600; color: #ffffff; background: #2f6feb; border: none;
    border-radius: 8px; cursor: pointer;
  }
  button:disabled { opacity: 0.6; cursor: default; }
  #error {
    display: none; margin-top: 14px; padding: 10px 12px; font-size: 13px;
    color: #ffb4b4; background: #3a1d22; border: 1px solid #6b2a33;
    border-radius: 8px;
  }
</style>
</head>
<body>
<div class="card">
  <h1>GEPA-Prompt-Studio-RU</h1>
  <p class="hint">Закрытый экземпляр: войдите, чтобы продолжить работу.</p>
  <form id="login-form" autocomplete="off">
    <label for="username">Логин</label>
    <input id="username" name="username" type="text" autocomplete="username" required>
    <label for="password">Пароль</label>
    <input id="password" name="password" type="password" autocomplete="current-password" required>
    <button id="submit" type="submit">Войти</button>
    <div id="error" role="alert"></div>
  </form>
</div>
<script>
(function () {
  var form = document.getElementById("login-form");
  var button = document.getElementById("submit");
  var errorBox = document.getElementById("error");
  function showError(text) {
    errorBox.textContent = text;
    errorBox.style.display = "block";
  }
  form.addEventListener("submit", function (event) {
    event.preventDefault();
    errorBox.style.display = "none";
    button.disabled = true;
    var payload = {
      username: document.getElementById("username").value,
      password: document.getElementById("password").value
    };
    fetch("/api/auth/login", {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "Content-Type": "application/json",
        "X-Studio-Request": "1"
      },
      body: JSON.stringify(payload)
    }).then(function (response) {
      return response.json().catch(function () { return {}; }).then(function (data) {
        if (response.ok) {
          window.location.replace("/");
          return;
        }
        showError(data.detail || "Не удалось войти: проверьте логин и пароль.");
        button.disabled = false;
      });
    }).catch(function () {
      showError("Сервер недоступен: повторите попытку позже.");
      button.disabled = false;
    });
  });
})();
</script>
</body>
</html>
"""


def register_auth_routes(app) -> None:
    """Mount the login page and the /api/auth/* endpoints on ``app``."""
    router = APIRouter(tags=["auth"])

    @router.get("/login", include_in_schema=False)
    def login_page(request: Request):
        auth = _auth_config(request)
        if auth is not None:
            token = request.cookies.get(auth.cookie_name)
            if token and verify_session_token(auth, token):
                return RedirectResponse(
                    "/", status_code=302, headers={"Cache-Control": "no-store"}
                )
        return HTMLResponse(
            _LOGIN_HTML,
            status_code=200,
            headers={"Cache-Control": "no-store"},
        )

    @router.post("/api/auth/login")
    def api_login(body: LoginBody, request: Request):
        auth = _auth_config(request)
        if auth is None:
            return JSONResponse(
                status_code=400,
                content={"detail": (
                    "Вход не настроен: сервер работает без авторизации."
                )},
            )
        # Evaluate both checks unconditionally (no early exit) and compare
        # in constant time; the response never reveals which one failed.
        user_ok = hmac.compare_digest(
            body.username.encode("utf-8"), auth.username.encode("utf-8")
        )
        password_ok = verify_password(body.password, auth.password_hash)
        if not (user_ok and password_ok):
            return JSONResponse(
                status_code=401,
                content={"detail": "Неверный логин или пароль."},
            )
        token = make_session_token(auth)
        response = JSONResponse(status_code=200, content={"ok": True})
        response.set_cookie(
            value=token,
            max_age=int(auth.session_ttl_seconds),
            **_cookie_kwargs(auth, request),
        )
        return response

    @router.post("/api/auth/logout")
    def api_logout(request: Request):
        auth = _auth_config(request)
        response = JSONResponse(status_code=200, content={"ok": True})
        response.delete_cookie(**_cookie_kwargs(auth, request))
        return response

    @router.get("/api/auth/status")
    def api_auth_status(request: Request):
        auth = _auth_config(request)
        if auth is None:
            return {"auth_required": False, "authenticated": True}
        token = request.cookies.get(auth.cookie_name)
        authenticated = bool(token and verify_session_token(auth, token))
        return {"auth_required": True, "authenticated": authenticated}

    # GET /login must win over the flat static catch-all GET /{filename}
    # that main.py registers inside create_app(); register_auth_routes() may
    # be called AFTER create_app() returns, so the auth routes are prepended
    # to the route table instead of appended.
    existing_ids = {id(route) for route in app.router.routes}
    app.include_router(router)
    auth_routes = [
        route for route in app.router.routes if id(route) not in existing_ids
    ]
    if auth_routes:
        other_routes = [
            route for route in app.router.routes if id(route) in existing_ids
        ]
        app.router.routes = auth_routes + other_routes
