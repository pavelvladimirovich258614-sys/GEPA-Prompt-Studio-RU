"""Universal OpenAI-compatible provider adapter — revision 3.

Works with any provider exposing the OpenAI chat-completions API shape.
Russian providers with a proprietary protocol (GigaChat, YandexGPT) need
their own adapters — see registry.py; they are NOT implemented here.

Revision 3 fixes (independent review 2026-12-23):
- AUTH AT HTTP LEVEL: an auth-rewriting httpx transport enforces the exact
  headers on the wire (verified with a substituted MockTransport in tests):
  * bearer       -> Authorization: Bearer <key> only
  * x_api_key    -> x-api-key: <key>, NO Authorization header
  * custom_header-> <name>: <key>, NO Authorization header
  * none         -> no auth headers at all; works without any API key
  The SDK only ever receives a placeholder key, so it cannot leak a
  "Bearer not-needed" style header.
- RESERVATION LIFECYCLE: every exit path after a successful preflight
  either records (which releases the reservation exactly once) or releases
  it explicitly exactly once. Pre-send failures (config, client creation,
  parameter preparation, attempt-limit) are recorded as sent=False audit
  entries; requests that were sent but failed/ cancelled are recorded with
  cost_state=UNKNOWN — never as free.
- RETRIES: every HTTP attempt (including the first) passes
  tracker.check_attempt(); max_attempts is enforced per attempt. Attempts
  are counted separately from logical calls.
- UNIFIED PRE-SEND CONTROL: list_models/alist_models go through the same
  tracker.preflight as generation calls (max_calls=0 blocks them too).
- MISSING USAGE: a success without provider usage is recorded with
  usage_confirmed=False → cost_state=UNKNOWN, cost_usd=None (not $0).
- ERROR SANITIZATION: mapped errors are redacted of the API key and secret
  header values, including exception chains.
- CONTEXT WINDOW: optional approximate check of estimated prompt+completion
  tokens against config.context_window (clearly approximate).
"""

from __future__ import annotations

import asyncio
from typing import Optional, Sequence

import httpx

from ..errors import (
    AuthenticationError,
    ProviderError,
    RateLimitError,
    ServerError,
    TimeoutError as ProviderTimeoutError,
)
from ..sanitize import sanitize_exception
from ..types import AuthType, BudgetConfig, CostState, ModelRole, ProviderConfig
from .base import BaseProvider, ChatMessage

try:
    from openai import APIError, APITimeoutError, OpenAI, AsyncOpenAI
    from openai import AuthenticationError as OpenAIAuthError
    from openai import RateLimitError as OpenAIRateLimitError
    _OPENAI_AVAILABLE = True
except ImportError:  # pragma: no cover
    _OPENAI_AVAILABLE = False

_SDK_PLACEHOLDER_KEY = "sdk-placeholder-key"


# ---------------------------------------------------------------------------
# Auth-rewriting transports (sync + async)
# ---------------------------------------------------------------------------

def _apply_auth_headers(
    request: httpx.Request,
    *,
    auth_style: str,
    api_key: Optional[str],
    auth_header_name: Optional[str],
    default_headers: dict,
    extra_headers: dict,
) -> None:
    """Rewrite request headers in place according to the auth style.

    The Authorization header added by the SDK (from the placeholder key) is
    ALWAYS removed first; the correct scheme is then applied explicitly.
    """
    if "authorization" in request.headers:
        del request.headers["authorization"]
    for name, value in default_headers.items():
        request.headers[name] = value
    for name, value in extra_headers.items():
        request.headers[name] = value
    if auth_style == AuthType.BEARER.value:
        if api_key:
            request.headers["Authorization"] = f"Bearer {api_key}"
    elif auth_style == AuthType.X_API_KEY.value:
        if api_key:
            request.headers["x-api-key"] = api_key
    elif auth_style == AuthType.CUSTOM_HEADER.value:
        name = auth_header_name or "x-api-key"
        if api_key:
            request.headers[name] = api_key
    elif auth_style == AuthType.NONE.value:
        pass  # no auth headers at all
    else:
        raise ProviderError(f"Unknown auth_style '{auth_style}'")


class _AuthRewriteTransport(httpx.BaseTransport):
    """Sync transport wrapper enforcing auth headers on the wire."""

    def __init__(self, inner: httpx.BaseTransport, provider: "OpenAICompatibleProvider"):
        self._inner = inner
        self._provider = provider

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        p = self._provider
        _apply_auth_headers(
            request,
            auth_style=p.config.auth_style,
            api_key=p.api_key,
            auth_header_name=p.config.auth_header_name,
            default_headers=p.config.default_headers,
            extra_headers=p.resolved_extra_headers,
        )
        return self._inner.handle_request(request)

    def close(self) -> None:
        self._inner.close()


class _AsyncAuthRewriteTransport(httpx.AsyncBaseTransport):
    """Async transport wrapper enforcing auth headers on the wire."""

    def __init__(self, inner: httpx.AsyncBaseTransport, provider: "OpenAICompatibleProvider"):
        self._inner = inner
        self._provider = provider

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        p = self._provider
        _apply_auth_headers(
            request,
            auth_style=p.config.auth_style,
            api_key=p.api_key,
            auth_header_name=p.config.auth_header_name,
            default_headers=p.config.default_headers,
            extra_headers=p.resolved_extra_headers,
        )
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


# ---------------------------------------------------------------------------
# Provider
# ---------------------------------------------------------------------------

class OpenAICompatibleProvider(BaseProvider):
    """Provider speaking the OpenAI chat-completions protocol."""

    def __init__(
        self,
        config: ProviderConfig,
        *,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        base_url: Optional[str] = None,
        budget: Optional[BudgetConfig] = None,
        role: Optional[ModelRole] = None,
        tracker=None,
        extra_headers: Optional[dict] = None,
        secret_header_values: Optional[dict] = None,
        default_temperature: Optional[float] = None,
        default_max_tokens: Optional[int] = None,
        context_window: Optional[int] = None,
        transport: Optional[httpx.BaseTransport] = None,
        async_transport: Optional[httpx.AsyncBaseTransport] = None,
    ):
        super().__init__(
            config,
            api_key=api_key,
            model=model,
            budget=budget,
            tracker=tracker,
            role=role,
        )
        if not _OPENAI_AVAILABLE:
            raise ProviderError(
                "openai SDK is not installed. Install with: "
                "uv pip install --python .venv/scripts/python.exe openai==2.54.0",
                provider=config.name,
            )
        self._base_url = base_url or config.base_url
        # Non-secret extra headers (safe to keep in configs).
        self._extra_headers = dict(extra_headers or {})
        # Secret header values, resolved at call time from the SecretStore by
        # the factory; kept in memory only, never serialized by this class.
        self._secret_header_values = dict(secret_header_values or {})
        self.default_temperature = default_temperature
        self.default_max_tokens = default_max_tokens
        self.context_window = context_window or getattr(config, "context_window", None)
        self._inner_transport = transport
        self._inner_async_transport = async_transport
        self._sync_client: Optional[OpenAI] = None
        self._async_client: Optional[AsyncOpenAI] = None
        self._sync_http: Optional[httpx.Client] = None
        self._async_http: Optional[httpx.AsyncClient] = None

    # ------------------------------------------------------------------
    # Secrets held by this provider (for error redaction)
    # ------------------------------------------------------------------

    @property
    def resolved_extra_headers(self) -> dict:
        """Non-secret + secret header values merged (memory only)."""
        merged = dict(self._extra_headers)
        merged.update(self._secret_header_values)
        return merged

    def _secrets(self) -> list[str]:
        values = []
        if self.api_key:
            values.append(self.api_key)
        values.extend(v for v in self._secret_header_values.values() if v)
        return values

    # ------------------------------------------------------------------
    # Clients (lazy). The SDK gets a placeholder key; real auth headers are
    # applied by the rewriting transport on the wire.
    # ------------------------------------------------------------------

    def _get_sync_client(self) -> OpenAI:
        self.require_configured()
        if self._sync_client is None:
            inner = self._inner_transport or httpx.HTTPTransport()
            self._sync_http = httpx.Client(
                transport=_AuthRewriteTransport(inner, self),
                timeout=self.budget.timeout_seconds,
            )
            self._sync_client = OpenAI(
                api_key=_SDK_PLACEHOLDER_KEY,
                base_url=self._base_url,
                timeout=self.budget.timeout_seconds,
                max_retries=0,  # retries handled by tenacity below
                http_client=self._sync_http,
            )
        return self._sync_client

    def _get_async_client(self) -> AsyncOpenAI:
        self.require_configured()
        if self._async_client is None:
            inner = self._inner_async_transport or httpx.AsyncHTTPTransport()
            self._async_http = httpx.AsyncClient(
                transport=_AsyncAuthRewriteTransport(inner, self),
                timeout=self.budget.timeout_seconds,
            )
            self._async_client = AsyncOpenAI(
                api_key=_SDK_PLACEHOLDER_KEY,
                base_url=self._base_url,
                timeout=self.budget.timeout_seconds,
                max_retries=0,
                http_client=self._async_http,
            )
        return self._async_client

    # ------------------------------------------------------------------
    # Error mapping with secret redaction (incl. exception chains)
    # ------------------------------------------------------------------

    def _map_error(self, exc: Exception, model: str) -> ProviderError:
        status = getattr(exc, "status_code", None)
        safe_message = sanitize_exception(exc, self._secrets())
        if isinstance(exc, OpenAIAuthError) or status in (401, 403):
            return AuthenticationError(
                f"Authentication failed for '{self.config.name}': {safe_message}",
                provider=self.config.name, model=model, status_code=status,
            )
        if isinstance(exc, OpenAIRateLimitError) or status == 429:
            return RateLimitError(
                f"Rate limit on '{self.config.name}': {safe_message}",
                provider=self.config.name, model=model,
            )
        if isinstance(exc, APITimeoutError):
            return ProviderTimeoutError(
                f"Timeout calling '{self.config.name}': {safe_message}",
                provider=self.config.name, model=model,
            )
        if isinstance(exc, APIError) or (status is not None and status >= 500):
            return ServerError(
                f"Server error on '{self.config.name}' (status={status}): {safe_message}",
                provider=self.config.name, model=model, status_code=status,
            )
        return ProviderError(
            f"Unexpected error on '{self.config.name}': {safe_message}",
            provider=self.config.name, model=model, status_code=status,
        )

    # ------------------------------------------------------------------
    # Pre-send helpers
    # ------------------------------------------------------------------

    def _build_kwargs(self, model: str, max_tokens, temperature, kwargs) -> dict:
        params = {"model": model}
        eff_max_tokens = max_tokens if max_tokens is not None else self.default_max_tokens
        eff_temperature = temperature if temperature is not None else self.default_temperature
        if eff_max_tokens is not None:
            params["max_tokens"] = eff_max_tokens
        if eff_temperature is not None:
            params["temperature"] = eff_temperature
        params.update(kwargs)
        return params

    def _preflight(self, messages: Sequence[ChatMessage], max_tokens: Optional[int]):
        """Estimate cost/context and reserve budget BEFORE sending."""
        from ..pricing import estimate_tokens
        completion_est = max_tokens or self.default_max_tokens or 256
        prompt_est, completion_est = estimate_tokens(messages, completion_est)
        if self.context_window is not None:
            # APPROXIMATE check (~4 chars/token); real tokenization is
            # provider-side. Flagged as estimate, not a guarantee.
            if prompt_est + completion_est > self.context_window:
                from ..errors import ProviderError as _PE
                raise _PE(
                    f"Approximate context check failed: estimated "
                    f"{prompt_est + completion_est} tokens > context_window "
                    f"{self.context_window} (estimate ~4 chars/token, approximate)",
                    provider=self.config.name, model=self.model,
                )
        return self.tracker.preflight(
            prompt_est, completion_est,
            self.config.price_input_per_1m, self.config.price_output_per_1m,
        )

    # ------------------------------------------------------------------
    # Shared call executor (sync/async share semantics)
    # ------------------------------------------------------------------

    def _record_success(self, response, *, model: str, start: float,
                        attempts: int, reservation) -> str:
        usage = getattr(response, "usage", None)
        usage_confirmed = usage is not None and (
            getattr(usage, "prompt_tokens", None) is not None
            or getattr(usage, "completion_tokens", None) is not None
        )
        prompt_tokens = getattr(usage, "prompt_tokens", 0) if usage else 0
        completion_tokens = getattr(usage, "completion_tokens", 0) if usage else 0
        self._record_usage(
            model=model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            latency=self._now() - start,
            success=True,
            attempts=attempts,
            reservation=reservation,
            usage_confirmed=usage_confirmed,  # missing usage -> UNKNOWN, not $0
        )
        return response.choices[0].message.content or ""

    def _record_failure(self, exc: Exception, *, model: str, start: float,
                        attempts: int, reservation, sent: bool) -> None:
        """Record a failed call; sent requests get UNKNOWN cost (not free)."""
        if sent:
            self._record_usage(
                model=model, prompt_tokens=0, completion_tokens=0,
                latency=self._now() - start, success=False,
                error_kind=type(exc).__name__, attempts=attempts,
                reservation=reservation, sent=True, usage_confirmed=False,
            )
        else:
            self._record_not_sent(
                model=model, latency=self._now() - start,
                error_kind=type(exc).__name__, reservation=reservation,
            )

    # ------------------------------------------------------------------
    # Sync completion
    # ------------------------------------------------------------------

    def chat(
        self,
        messages: Sequence[ChatMessage],
        *,
        model: Optional[str] = None,
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        **kwargs,
    ) -> str:
        from tenacity import (
            retry,
            retry_if_exception,
            stop_after_attempt,
            wait_exponential,
        )

        model = model or self.model
        self.require_configured()  # fail fast on config errors, before any reservation
        reservation = self._preflight(messages, max_tokens)  # raises before reserving
        start = self._now()
        attempts = 0
        sent = False
        try:
            client = self._get_sync_client()
            params = self._build_kwargs(model, max_tokens, temperature, kwargs)

            @retry(
                retry=retry_if_exception(lambda e: isinstance(e, ProviderError) and e.retryable),
                wait=wait_exponential(multiplier=1, min=1, max=30),
                stop=stop_after_attempt(self.budget.max_retries + 1),
                reraise=True,
            )
            def _call():
                nonlocal attempts, sent
                self.tracker.check_attempt()  # per-attempt limits, incl. first
                attempts += 1
                sent = True
                try:
                    return client.chat.completions.create(
                        messages=list(messages), **params
                    )
                except Exception as exc:
                    raise self._map_error(exc, model) from exc

            response = _call()
        except Exception as exc:
            self._record_failure(exc, model=model, start=start,
                                 attempts=attempts, reservation=reservation, sent=sent)
            raise
        return self._record_success(response, model=model, start=start,
                                    attempts=attempts, reservation=reservation)

    # ------------------------------------------------------------------
    # Async completion
    # ------------------------------------------------------------------

    async def achat(
        self,
        messages: Sequence[ChatMessage],
        *,
        model: Optional[str] = None,
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        **kwargs,
    ) -> str:
        from tenacity import (
            retry,
            retry_if_exception,
            stop_after_attempt,
            wait_exponential,
        )

        model = model or self.model
        self.require_configured()
        reservation = self._preflight(messages, max_tokens)
        start = self._now()
        attempts = 0
        sent = False
        try:
            client = self._get_async_client()
            params = self._build_kwargs(model, max_tokens, temperature, kwargs)

            @retry(
                retry=retry_if_exception(lambda e: isinstance(e, ProviderError) and e.retryable),
                wait=wait_exponential(multiplier=1, min=1, max=30),
                stop=stop_after_attempt(self.budget.max_retries + 1),
                reraise=True,
            )
            async def _call():
                nonlocal attempts, sent
                self.tracker.check_attempt()
                attempts += 1
                sent = True
                try:
                    return await client.chat.completions.create(
                        messages=list(messages), **params
                    )
                except Exception as exc:
                    raise self._map_error(exc, model) from exc

            response = await _call()
        except asyncio.CancelledError:
            # Cancellation: release/record exactly once, then propagate.
            self._record_failure(
                ProviderError("cancelled", provider=self.config.name, model=model),
                model=model, start=start, attempts=attempts,
                reservation=reservation, sent=sent,
            )
            raise
        except Exception as exc:
            self._record_failure(exc, model=model, start=start,
                                 attempts=attempts, reservation=reservation, sent=sent)
            raise
        return self._record_success(response, model=model, start=start,
                                    attempts=attempts, reservation=reservation)

    # ------------------------------------------------------------------
    # Model listing — same unified pre-send control as generation
    # ------------------------------------------------------------------

    def list_models(self) -> list[str]:
        """GET /models through the unified pre-send budget control.

        max_calls=0 (or an exhausted budget) blocks this auxiliary request
        too. Cost is unknown for auxiliary calls unless prices exist, so the
        unknown-cost policy applies here as well.
        """
        self.require_configured()
        reservation = self.tracker.preflight(
            0, 0,
            self.config.price_input_per_1m, self.config.price_output_per_1m,
        )
        start = self._now()
        sent = False
        try:
            client = self._get_sync_client()
            self.tracker.check_attempt()
            sent = True
            response = client.models.list()
        except Exception as exc:
            mapped = exc if isinstance(exc, ProviderError) else self._map_error(exc, self.model)
            self._record_failure(mapped, model=self.model, start=start,
                                 attempts=1 if sent else 0,
                                 reservation=reservation, sent=sent)
            raise mapped from exc
        ids = sorted(m.id for m in response.data)
        self._record_usage(
            model=self.model, prompt_tokens=0, completion_tokens=0,
            latency=self._now() - start, success=True, attempts=1,
            reservation=reservation, usage_confirmed=False,
            billable=False,  # declared non-billable metadata call (not verified)
        )
        return ids

    async def alist_models(self) -> list[str]:
        self.require_configured()
        reservation = self.tracker.preflight(
            0, 0,
            self.config.price_input_per_1m, self.config.price_output_per_1m,
        )
        start = self._now()
        sent = False
        try:
            client = self._get_async_client()
            self.tracker.check_attempt()
            sent = True
            response = await client.models.list()
        except asyncio.CancelledError:
            self._record_failure(
                ProviderError("cancelled", provider=self.config.name, model=self.model),
                model=self.model, start=start, attempts=1 if sent else 0,
                reservation=reservation, sent=sent,
            )
            raise
        except Exception as exc:
            mapped = exc if isinstance(exc, ProviderError) else self._map_error(exc, self.model)
            self._record_failure(mapped, model=self.model, start=start,
                                 attempts=1 if sent else 0,
                                 reservation=reservation, sent=sent)
            raise mapped from exc
        ids = sorted(m.id for m in response.data)
        self._record_usage(
            model=self.model, prompt_tokens=0, completion_tokens=0,
            latency=self._now() - start, success=True, attempts=1,
            reservation=reservation, usage_confirmed=False,
            billable=False,  # declared non-billable metadata call (not verified)
        )
        return ids
