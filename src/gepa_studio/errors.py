"""Error hierarchy for provider calls.

Maps API failures to stable, testable categories so callers can react
without parsing vendor-specific messages.
"""

from __future__ import annotations

from typing import Optional


class ProviderError(RuntimeError):
    """Base class for all provider errors."""

    def __init__(self, message: str, *, provider: str = "", model: str = "",
                 status_code: Optional[int] = None, retryable: bool = False):
        super().__init__(message)
        self.provider = provider
        self.model = model
        self.status_code = status_code
        self.retryable = retryable


class AuthenticationError(ProviderError):
    """401/403 — invalid or missing API key. Never retried."""

    def __init__(self, message: str, **kw):
        kw.setdefault("retryable", False)
        super().__init__(message, **kw)


class RateLimitError(ProviderError):
    """429 — rate limit or quota. Retried with backoff."""

    def __init__(self, message: str, **kw):
        kw.setdefault("retryable", True)
        kw.setdefault("status_code", 429)
        super().__init__(message, **kw)


class ServerError(ProviderError):
    """5xx — provider-side failure. Retried with backoff."""

    def __init__(self, message: str, **kw):
        kw.setdefault("retryable", True)
        super().__init__(message, **kw)


class TimeoutError(ProviderError):
    """Request exceeded the configured timeout. Retried."""

    def __init__(self, message: str, **kw):
        kw.setdefault("retryable", True)
        super().__init__(message, **kw)


class ModalityNotSupportedError(ProviderError):
    """Requested modality is not declared by this provider/model."""

    def __init__(self, message: str, **kw):
        kw.setdefault("retryable", False)
        super().__init__(message, **kw)


class UnknownModelError(ProviderError):
    """Model id is not known to the registry."""

    def __init__(self, message: str, **kw):
        kw.setdefault("retryable", False)
        super().__init__(message, **kw)
