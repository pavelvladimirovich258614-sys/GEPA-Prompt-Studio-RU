"""Universal OpenAI-compatible provider adapter.

Works with any provider exposing the OpenAI chat-completions API shape:
OpenAI, DeepSeek, Mistral, Qwen (DashScope compatible mode), GLM, Kimi
(Moonshot), MiniMax, OpenRouter, and any custom OpenAI-compatible gateway
via `base_url`.

Russian providers with a proprietary protocol (GigaChat, YandexGPT) need
their own adapters — see registry.py notes; they are NOT implemented here.

Retries: tenacity, exponential backoff, only on retryable errors
(rate limit 429, 5xx, timeouts). Auth errors (401/403) are never retried.
"""

from __future__ import annotations

from typing import Optional, Sequence

from ..errors import (
    AuthenticationError,
    ProviderError,
    RateLimitError,
    ServerError,
    TimeoutError as ProviderTimeoutError,
)
from ..types import BudgetConfig, ModelRole, ProviderConfig
from .base import BaseProvider, ChatMessage

try:
    from openai import APIError, APITimeoutError, OpenAI, AsyncOpenAI
    from openai import AuthenticationError as OpenAIAuthError
    from openai import RateLimitError as OpenAIRateLimitError
    _OPENAI_AVAILABLE = True
except ImportError:  # pragma: no cover
    _OPENAI_AVAILABLE = False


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
        default_temperature: Optional[float] = None,
        default_max_tokens: Optional[int] = None,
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
        self._extra_headers = dict(extra_headers or {})
        self.default_temperature = default_temperature
        self.default_max_tokens = default_max_tokens
        self._sync_client: Optional[OpenAI] = None
        self._async_client: Optional[AsyncOpenAI] = None

    # ------------------------------------------------------------------
    # Auth header construction (bearer / x_api_key / custom_header / none)
    # ------------------------------------------------------------------

    def _build_headers(self) -> tuple[str, dict]:
        """Return (sdk_api_key_placeholder, default_headers) for the client."""
        headers = dict(self.config.default_headers)
        headers.update(self._extra_headers)
        style = self.config.auth_style
        if style == "bearer":
            # OpenAI SDK sends Authorization: Bearer <api_key> itself
            return self.api_key or "not-needed", headers
        if style == "x_api_key":
            headers["x-api-key"] = self.api_key or ""
            return "not-needed", headers
        if style == "custom_header":
            name = self.config.auth_header_name or "x-api-key"
            headers[name] = self.api_key or ""
            return "not-needed", headers
        if style == "none":
            return "not-needed", headers
        raise ProviderError(f"Unknown auth_style '{style}'", provider=self.config.name)

    # ------------------------------------------------------------------
    # Clients (lazy — created only when a key exists)
    # ------------------------------------------------------------------

    def _get_sync_client(self) -> OpenAI:
        self.require_configured()
        if self._sync_client is None:
            sdk_key, headers = self._build_headers()
            self._sync_client = OpenAI(
                api_key=sdk_key,
                base_url=self._base_url,
                timeout=self.budget.timeout_seconds,
                max_retries=0,  # retries handled by tenacity below
                default_headers=headers,
            )
        return self._sync_client

    def _get_async_client(self) -> AsyncOpenAI:
        self.require_configured()
        if self._async_client is None:
            sdk_key, headers = self._build_headers()
            self._async_client = AsyncOpenAI(
                api_key=sdk_key,
                base_url=self._base_url,
                timeout=self.budget.timeout_seconds,
                max_retries=0,
                default_headers=headers,
            )
        return self._async_client

    # ------------------------------------------------------------------
    # Error mapping
    # ------------------------------------------------------------------

    def _map_error(self, exc: Exception, model: str) -> ProviderError:
        status = getattr(exc, "status_code", None)
        if isinstance(exc, OpenAIAuthError) or status in (401, 403):
            return AuthenticationError(
                f"Authentication failed for '{self.config.name}': {exc}",
                provider=self.config.name, model=model, status_code=status,
            )
        if isinstance(exc, OpenAIRateLimitError) or status == 429:
            return RateLimitError(
                f"Rate limit on '{self.config.name}': {exc}",
                provider=self.config.name, model=model,
            )
        if isinstance(exc, APITimeoutError):
            return ProviderTimeoutError(
                f"Timeout calling '{self.config.name}': {exc}",
                provider=self.config.name, model=model,
            )
        if isinstance(exc, APIError) or (status is not None and status >= 500):
            return ServerError(
                f"Server error on '{self.config.name}' (status={status}): {exc}",
                provider=self.config.name, model=model, status_code=status,
            )
        return ProviderError(
            f"Unexpected error on '{self.config.name}': {exc}",
            provider=self.config.name, model=model, status_code=status,
        )

    # ------------------------------------------------------------------
    # Model listing (OpenAI-compatible GET /models)
    # ------------------------------------------------------------------

    def list_models(self) -> list[str]:
        """Return model ids available to this API key (GET /models).

        Works for Mistral and other OpenAI-compatible providers.
        Read-only call; standard metering does not apply (no tokens),
        but the call is recorded with zero tokens for auditability.
        """
        client = self._get_sync_client()
        start = self._now()
        try:
            response = client.models.list()
        except Exception as exc:
            mapped = self._map_error(exc, self.model)
            self._record_usage(
                model=self.model, prompt_tokens=0, completion_tokens=0,
                latency=self._now() - start, success=False,
                error_kind=type(mapped).__name__,
            )
            raise mapped from exc
        ids = sorted(m.id for m in response.data)
        self._record_usage(
            model=self.model, prompt_tokens=0, completion_tokens=0,
            latency=self._now() - start, success=True,
        )
        return ids

    async def alist_models(self) -> list[str]:
        """Async variant of list_models."""
        client = self._get_async_client()
        start = self._now()
        try:
            response = await client.models.list()
        except Exception as exc:
            mapped = self._map_error(exc, self.model)
            self._record_usage(
                model=self.model, prompt_tokens=0, completion_tokens=0,
                latency=self._now() - start, success=False,
                error_kind=type(mapped).__name__,
            )
            raise mapped from exc
        ids = sorted(m.id for m in response.data)
        self._record_usage(
            model=self.model, prompt_tokens=0, completion_tokens=0,
            latency=self._now() - start, success=True,
        )
        return ids

    # ------------------------------------------------------------------
    # Completion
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
        """Estimate cost and reserve budget BEFORE sending (owner requirement)."""
        from ..pricing import estimate_tokens
        prompt_est, completion_est = estimate_tokens(
            messages,
            completion_estimate=max_tokens or self.default_max_tokens or 256,
        )
        return self.tracker.preflight(
            prompt_est, completion_est,
            self.config.price_input_per_1m, self.config.price_output_per_1m,
        )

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
        reservation = self._preflight(messages, max_tokens)
        client = self._get_async_client()
        params = self._build_kwargs(model, max_tokens, temperature, kwargs)
        start = self._now()
        attempts = 0

        @retry(
            retry=retry_if_exception(lambda e: isinstance(e, ProviderError) and e.retryable),
            wait=wait_exponential(multiplier=1, min=1, max=30),
            stop=stop_after_attempt(self.budget.max_retries + 1),
            reraise=True,
        )
        async def _call():
            nonlocal attempts
            attempts += 1
            try:
                response = await client.chat.completions.create(
                    messages=list(messages), **params
                )
            except Exception as exc:
                raise self._map_error(exc, model) from exc
            return response

        try:
            response = await _call()
        except ProviderError as pe:
            self._record_usage(
                model=model, prompt_tokens=0, completion_tokens=0,
                latency=self._now() - start, success=False,
                error_kind=type(pe).__name__, attempts=attempts,
                reservation=reservation,
            )
            raise
        except Exception:
            self.tracker.release_reservation(reservation)
            raise

        usage = getattr(response, "usage", None)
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
        )
        return response.choices[0].message.content or ""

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
        reservation = self._preflight(messages, max_tokens)
        client = self._get_sync_client()
        params = self._build_kwargs(model, max_tokens, temperature, kwargs)
        start = self._now()
        attempts = 0

        @retry(
            retry=retry_if_exception(lambda e: isinstance(e, ProviderError) and e.retryable),
            wait=wait_exponential(multiplier=1, min=1, max=30),
            stop=stop_after_attempt(self.budget.max_retries + 1),
            reraise=True,
        )
        def _call():
            nonlocal attempts
            attempts += 1
            try:
                response = client.chat.completions.create(
                    messages=list(messages), **params
                )
            except Exception as exc:
                raise self._map_error(exc, model) from exc
            return response

        try:
            response = _call()
        except ProviderError as pe:
            self._record_usage(
                model=model, prompt_tokens=0, completion_tokens=0,
                latency=self._now() - start, success=False,
                error_kind=type(pe).__name__, attempts=attempts,
                reservation=reservation,
            )
            raise
        except Exception:
            self.tracker.release_reservation(reservation)
            raise

        usage = getattr(response, "usage", None)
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
        )
        return response.choices[0].message.content or ""
