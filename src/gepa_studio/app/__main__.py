"""CLI launcher: ``python -m gepa_studio.app [--port 8765] [--demo]``.

Binds uvicorn to 127.0.0.1 ONLY (never 0.0.0.0). The port is pre-checked
before the server starts: a busy port produces a clear Russian message and
exit code 1 instead of a raw traceback.
"""

from __future__ import annotations

import argparse
import socket
import sys

DEFAULT_PORT = 8765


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
            "Локальное приложение GEPA-Prompt-Studio-RU (только 127.0.0.1)."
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
    return parser


def _port_is_free(port: int) -> bool:
    """Best-effort pre-check so a busy port yields a Russian message."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not _port_is_free(args.port):
        print(
            f"Ошибка: порт {args.port} уже занят другим процессом. "
            f"Освободите порт или запустите приложение с другим портом, "
            f"например: python -m gepa_studio.app --port {args.port + 1}",
            file=sys.stderr,
        )
        return 1

    # Imports stay inside main() so --help and the port check stay cheap.
    from .main import create_app

    app = create_app(
        demo_mode=args.demo,
        port=args.port,
        allow_live=bool(getattr(args, "enable_live", False)),
    )
    print(f"Локальное приложение: http://127.0.0.1:{args.port} (остановка — Ctrl+C)")
    if args.demo:
        print(
            "ДЕМОНСТРАЦИОННЫЙ РЕЖИМ: модели подменены, вызовы бесплатны "
            "и не выходят в сеть."
        )

    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    sys.exit(main())
