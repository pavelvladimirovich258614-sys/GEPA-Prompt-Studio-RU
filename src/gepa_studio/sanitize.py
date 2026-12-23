"""Secret redaction for error messages and diagnostics.

Revision 3 (owner requirement): keys and secret header values must be
removed from error messages and diagnostic views, including exception
chains (__cause__ / __context__). Redaction replaces known secret values
with a mask; it does not try to guess secrets by pattern alone (callers
pass the actual secret values they hold).
"""

from __future__ import annotations

from typing import Iterable, Optional

MASK = "***REDACTED***"


def redact_text(text: str, secrets: Iterable[str]) -> str:
    """Replace every occurrence of any non-empty secret with the mask."""
    if not text:
        return text
    result = text
    for secret in secrets:
        if secret and len(secret) >= 3:  # avoid masking trivial strings
            result = result.replace(secret, MASK)
    return result


def sanitize_exception(exc: BaseException, secrets: Iterable[str]) -> str:
    """Build a safe diagnostic string for an exception and its chain.

    Walks __cause__ and __context__ so secrets leaked by wrapped exceptions
    are redacted too. Returns "Type: message" lines, newest first.
    """
    secret_list = [s for s in secrets if s]
    lines: list[str] = []
    seen: set[int] = set()
    current: Optional[BaseException] = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        message = redact_text(str(current), secret_list)
        lines.append(f"{type(current).__name__}: {message}")
        current = current.__cause__ or current.__context__
    return " | ".join(lines)


def collect_exception_chain(exc: BaseException) -> list[BaseException]:
    """Return [exc, cause/context, ...] without duplicates."""
    chain: list[BaseException] = []
    seen: set[int] = set()
    current: Optional[BaseException] = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        current = current.__cause__ or current.__context__
    return chain
