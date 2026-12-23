"""CLI launcher: ``python -m gepa_studio.app [--port 8765] [--demo]``.

Binds uvicorn to 127.0.0.1 ONLY (never 0.0.0.0). The port is pre-checked
before the server starts: a busy port produces a clear Russian message and
exit code 1 instead of a raw traceback.

Server mode (closed instance behind a reverse proxy with HTTPS):
``--public-url https://<domain>`` adds the domain to allowed hosts and its
origin to allowed public origins, and enables proxy headers. In that mode
authentication is MANDATORY (fail-closed): missing or broken auth settings
abort the launch with a Russian message and exit code 1. Secrets are never
printed.
"""

from __future__ import annotations

import argparse
import os
import socket
import sys
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

DEFAULT_PORT = 8765
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

SECRET_STORE_CHOICES = ("auto", "fernet", "file")


def _port_number(value: str) -> int:
    try:
        port = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"Порт должен быть целым числом, получено: {value!r}"
        )
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError(
            f"Порт должен быть в диапазоне 1–65535, получен: {port}"
        )
    return port


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m gepa_studio.app",
        description=(
            "GEPA-Prompt-Studio-RU: локальный запуск (127.0.0.1) или "
            "закрытый серверный режим за reverse proxy."
        ),
    )
    parser.add_argument(
        "--port",
        type=_port_number,
        default=DEFAULT_PORT,
        help=f"порт локального сервера (по умолчанию {DEFAULT_PORT})",
    )
    parser.add_argument(
        "--enable-live",
        action="store_true",
        help=(
            "Разрешить живые вызовы облачных моделей (ТОЛЬКО по явному "
            "решению владельца; по умолчанию запрещены). Добавление ключа "
            "само по себе расходы не разрешает."
        ),
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="демонстрационный режим: подменённые модели без сети и ключей",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help=(
            "каталог данных приложения (по умолчанию — .gepa_studio "
            "в корне проекта)"
        ),
    )
    parser.add_argument(
        "--public-url",
        default=None,
        help=(
            "публичный адрес за reverse proxy, обязательно https:// "
            "(http:// допустим только для localhost). Включает proxy "
            "headers и требует настроенной авторизации."
        ),
    )
    parser.add_argument(
        "--allowed-hosts",
        default=None,
        help=(
            "дополнительные разрешённые имена Host через запятую "
            "(например: gepa-studio.cc.cd)"
        ),
    )
    parser.add_argument(
        "--secret-store",
        choices=SECRET_STORE_CHOICES,
        default="auto",
        help=(
            "хранилище секретов: auto — DPAPI на Windows, шифрованный "
            "Fernet-файл на Linux; fernet — шифрованный файл; file — "
            "НЕшифрованный JSON (только явный opt-in, не для сервера)"
        ),
    )
    parser.add_argument(
        "--hash-password",
        action="store_true",
        help=(
            "служебный режим: прочитать пароль без эха и напечатать его хеш "
            "для GEPA_STUDIO_AUTH_PASSWORD_HASH, затем выйти"
        ),
    )
    return parser


def _port_is_free(port: int) -> bool:
    """Best-effort pre-check so a busy port yields a Russian message.

    On POSIX SO_REUSEADDR is set before the probe bind: right after a
    restart there are TIME_WAIT sockets on this port (recent browser
    connections), and binding without SO_REUSEADDR would falsely report
    the port as busy while uvicorn itself (which sets it) would bind fine.
    A genuinely LISTENING socket on the port still fails the bind → False.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        if os.name != "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _parse_public_url(value: str) -> tuple[str, str]:
    """Validate --public-url; returns (hostname, origin) or raises ValueError.

    https is mandatory for any non-loopback host; plain http is accepted
    ONLY for loopback addresses (local checks / tunnel without TLS).
    """
    text = str(value or "").strip()
    if not text:
        raise ValueError("Публичный адрес не может быть пустым.")
    try:
        parts = urlsplit(text)
    except ValueError as exc:
        raise ValueError(f"Некорректный публичный адрес: {exc}")
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError(
            "Публичный адрес должен начинаться с https:// "
            "(http:// допустим только для localhost)."
        )
    if not host:
        raise ValueError("В публичном адресе не указан домен.")
    if scheme == "http" and host not in LOOPBACK_HOSTS:
        raise ValueError(
            "Для внешнего домена публичный адрес обязан быть https:// — "
            "незакрытый http наружу запрещён."
        )
    try:
        parts.port  # a malformed port must not slip through
    except ValueError:
        raise ValueError("В публичном адресе некорректный порт.")
    origin = f"{scheme}://{parts.netloc}".lower()
    return host, origin


def _parse_allowed_hosts(value: Optional[str]) -> set[str]:
    hosts: set[str] = set()
    if not value:
        return hosts
    for chunk in str(value).split(","):
        name = chunk.strip().lower()
        if name:
            hosts.add(name)
    return hosts


def _build_secret_store(kind: str, data_dir: Path):
    """Resolve the secret store backend; never falls back to plaintext."""
    from gepa_studio.secrets import (
        FileSecretStore,
        default_secret_store,
        server_secret_store,
    )

    if kind == "file":
        print(
            "ВНИМАНИЕ: выбран --secret-store file — секреты хранятся в "
            "открытом виде (JSON). Это НЕ шифрование и не подходит для "
            "сервера.",
            file=sys.stderr,
        )
        return FileSecretStore(data_dir / "secrets.json")
    if kind == "fernet":
        return server_secret_store(data_dir)
    # auto
    if os.name == "nt":
        return default_secret_store(data_dir)
    return server_secret_store(data_dir)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    # Import lazily so --help stays cheap and the local port check works
    # even before the app modules are loaded.
    from .auth import AuthConfigError, hash_password, load_auth_config

    if args.hash_password:
        import getpass

        password = getpass.getpass("Пароль: ")
        if not password:
            print("Ошибка: пароль не может быть пустым.", file=sys.stderr)
            return 1
        print(hash_password(password))
        return 0

    from .main import create_app, default_data_dir
    from gepa_studio.secrets import SecretStoreError

    data_dir = Path(args.data_dir) if args.data_dir else default_data_dir()

    # create_app() REPLACES the allowed host set when one is passed, so the
    # loopback names are always included explicitly here (the server is
    # still bound to 127.0.0.1 and local checks keep working).
    allowed_hosts: set[str] = {"127.0.0.1", "localhost"}
    public_origins: set[str] = set()
    public_display: Optional[str] = None
    if args.public_url:
        try:
            public_host, public_origin = _parse_public_url(args.public_url)
        except ValueError as exc:
            print(f"Ошибка: {exc}", file=sys.stderr)
            return 1
        allowed_hosts.add(public_host)
        public_origins.add(public_origin)
        public_display = public_origin
    allowed_hosts |= _parse_allowed_hosts(args.allowed_hosts)

    try:
        auth = load_auth_config()
    except AuthConfigError as exc:
        print(f"Ошибка настройки входа: {exc}", file=sys.stderr)
        return 1
    if args.public_url and auth is None:
        print(
            "Ошибка: публичный адрес задан, но вход не настроен. Для "
            "закрытого экземпляра задайте GEPA_STUDIO_AUTH_USER, "
            "GEPA_STUDIO_AUTH_PASSWORD_HASH и GEPA_STUDIO_SESSION_SECRET "
            "(хеш пароля: python -m gepa_studio.app --hash-password).",
            file=sys.stderr,
        )
        return 1

    try:
        store = _build_secret_store(args.secret_store, data_dir)
    except SecretStoreError as exc:
        print(f"Ошибка хранилища секретов: {exc}", file=sys.stderr)
        return 1

    if not _port_is_free(args.port):
        print(
            f"Ошибка: порт {args.port} уже занят другим процессом. "
            f"Освободите порт или запустите приложение с другим портом, "
            f"например: python -m gepa_studio.app --port {args.port + 1}",
            file=sys.stderr,
        )
        return 1

    app = create_app(
        data_dir=data_dir,
        demo_mode=args.demo,
        port=args.port,
        allow_live=bool(getattr(args, "enable_live", False)),
        secret_store=store,
        auth_config=auth,
        allowed_hosts=allowed_hosts or None,
        public_origins=public_origins or None,
    )

    if args.public_url:
        print(
            f"Закрытый экземпляр: {public_display} (внутри — "
            f"127.0.0.1:{args.port}; остановка — Ctrl+C)"
        )
    else:
        print(
            f"Локальное приложение: http://127.0.0.1:{args.port} "
            f"(остановка — Ctrl+C)"
        )
    if args.demo:
        print(
            "ДЕМОНСТРАЦИОННЫЙ РЕЖИМ: модели подменены, вызовы бесплатны "
            "и не выходят в сеть."
        )
    print(
        "Живые вызовы моделей: "
        + ("включены" if bool(getattr(args, "enable_live", False)) else "выключены")
    )
    print("Авторизация: " + ("включена" if auth is not None else "выключена"))

    import uvicorn

    run_kwargs: dict = {
        "host": "127.0.0.1",
        "port": args.port,
        "log_level": "info",
    }
    if args.public_url:
        run_kwargs["proxy_headers"] = True
        run_kwargs["forwarded_allow_ips"] = "127.0.0.1"
    uvicorn.run(app, **run_kwargs)
    return 0


if __name__ == "__main__":
    sys.exit(main())
