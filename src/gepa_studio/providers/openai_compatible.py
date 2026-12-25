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
  header values, including exception chains. Revision 4: the mapped error is
  raised WITHOUT chaining the unsanitized original (`raise ... from None`) —
  the standard traceback and logging.exception never leak secrets through
  __cause__/__context__; the mapped message already carries the redacted
  chain summary (types, HTTP status, diagnostics).
- CONTEXT WINDOW: optional approximate check of estimated prompt+completion
  tokens against config.context_window (clearly approximate).

Revision 4 (independent review 2026-12-24):
- MODEL BINDING: the instance is bound to ONE model; chat(model=...)/
  achat(model=...) with a mismatching id are REFUSED instead of silently
  reusing the bound model's price/limit (prices, budgets and limits are
  resolved per concrete model at build time).
- PER-ATTEMPT ACCOUNTING: every sent HTTP attempt is recorded individually
  (sent attempts keep UNKNOWN billing; success of the last attempt never
  erases it). check_attempt() re-checks attempt limits AND the unknown-cost
  policy before EVERY attempt, so a retry after an unknown-billing failure
  is refused under the default 'block' policy.
- SCOPED RESERVATIONS: preflight reserves a call slot + tokens + estimated
  cost scoped to (connection_id, model_id); parallel requests observe the
  in-flight reservation (max_calls=1 lets only one request reach transport).
- CANCELLATION: async cancellation records the in-flight request as
  sent-UNKNOWN exactly once; repeated release is a no-op (unique
  reservation ids).
"""

from __future__ import annotations

import asyncio
import math
import uuid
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
from ..types import (
    AuthType,
    BudgetConfig,
    BudgetExceededError,
    CostState,
    ModelRole,
    ProviderConfig,
)
from .base import BaseProvider, ChatMessage, normalize_usage

try:
    from openai import APIError, APITimeoutError, OpenAI, AsyncOpenAI
    from openai import AuthenticationError as OpenAIAuthError
    from openai import RateLimitError as OpenAIRateLimitError
    _OPENAI_AVAILABLE = True
except ImportError:  # pragma: no cover
    _OPENAI_AVAILABLE = False

_SDK_PLACEHOLDER_KEY = "sdk-placeholder-key"

# Real response field names different providers use for the model context
# window. Only fields actually present in the /models answer are read; a
# missing field means "not reported by the provider" (None), never a guess.
_CONTEXT_WINDOW_KEYS = (
    "context_length",
    "context_window",
    "max_context_tokens",
    "max_context_length",
    "max_input_tokens",
    "context_size",
    "max_sequence_length",
    "max_model_len",
)


def _positive_int(value) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def _price_number(value, *, per_token: bool = False) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num < 0:
        return None
    if per_token:
        num *= 1_000_000
    return round(num, 6)


def _extract_context_window(raw: dict) -> tuple[Optional[int], Optional[str]]:
    """Context window from the provider answer (top level or top_provider)."""
    for key in _CONTEXT_WINDOW_KEYS:
        value = _positive_int(raw.get(key))
        if value is not None:
            return value, key
    nested = raw.get("top_provider")
    if isinstance(nested, dict):
        for key in _CONTEXT_WINDOW_KEYS:
            value = _positive_int(nested.get(key))
            if value is not None:
                return value, f"top_provider.{key}"
    return None, None


def _extract_prices(raw: dict) -> tuple[Optional[float], Optional[float], Optional[str]]:
    """Per-1M prices when the provider reports them.

    Supported real shapes:
    - price_input_per_1m / price_output_per_1m (already per 1M tokens);
    - pricing {prompt, completion} (OpenRouter: USD per token as strings);
    - input_cost_per_token / output_cost_per_token (USD per token);
    - input_price_per_million / output_price_per_million.
    Nothing is invented: missing or non-numeric fields stay None.
    """
    direct_in = raw.get("price_input_per_1m")
    direct_out = raw.get("price_output_per_1m")
    if direct_in is not None or direct_out is not None:
        return (_price_number(direct_in), _price_number(direct_out), "provider_api")
    pricing = raw.get("pricing")
    if isinstance(pricing, dict):
        prompt = pricing.get("prompt")
        completion = pricing.get("completion")
        if prompt is not None or completion is not None:
            return (
                _price_number(prompt, per_token=True),
                _price_number(completion, per_token=True),
                "provider_api",
            )
    per_token_in = raw.get("input_cost_per_token")
    per_token_out = raw.get("output_cost_per_token")
    if per_token_in is not None or per_token_out is not None:
        return (
            _price_number(per_token_in, per_token=True),
            _price_number(per_token_out, per_token=True),
            "provider_api",
        )
    million_in = raw.get("input_price_per_million")
    million_out = raw.get("output_price_per_million")
    if million_in is not None or million_out is not None:
        return (
            _price_number(million_in),
            _price_number(million_out),
            "provider_api",
        )
    return None, None, None


def _extract_capabilities(raw: dict) -> list[str]:
    """Capabilities explicitly reported by the provider answer."""
    result: list[str] = []
    caps = raw.get("capabilities")
    if isinstance(caps, dict):
        result.extend(
            str(name) for name, enabled in caps.items()
            if enabled is True and isinstance(name, str)
        )
    elif isinstance(caps, list):
        result.extend(str(item) for item in caps if isinstance(item, str))
    architecture = raw.get("architecture")
    if isinstance(architecture, dict):
        for kind in ("input_modalities", "output_modalities"):
            values = architecture.get(kind)
            if isinstance(values, list):
                result.extend(
                    f"{kind.split('_')[0]}:{item}"
                    for item in values if isinstance(item, str)
                )
    for kind in ("input_modalities", "output_modalities"):
        values = raw.get(kind)
        if isinstance(values, list):
            result.extend(
                f"{kind.split('_')[0]}:{item}"
                for item in values if isinstance(item, str)
            )
    return sorted(dict.fromkeys(result))


def _json_safe(value, *, depth: int = 0):
    """Keep real JSON-serializable provider fields; drop anything else."""
    if depth > 4:
        return None
    if isinstance(value, (str, int, float, bool)) or value is None:
        if isinstance(value, str) and len(value) > 500:
            return value[:500]
        if isinstance(value, float) and not math.isfinite(value):
            return None
        return value
    if isinstance(value, list):
        items = [_json_safe(item, depth=depth + 1) for item in value[:50]]
        return [item for item in items if item is not None]
    if isinstance(value, dict):
        result = {}
        for key, item in list(value.items())[:50]:
            if not isinstance(key, str):
                continue
            safe = _json_safe(item, depth=depth + 1)
            if safe is not None:
                result[key] = safe
        return result
    return None


def normalize_model_details(raw_models: Sequence[dict]) -> list[dict]:
    """Normalize raw GET /models entries into honest per-model metadata."""
    details: list[dict] = []
    for raw in raw_models:
        if not isinstance(raw, dict):
            continue
        model_id = raw.get("id") or raw.get("model") or raw.get("name")
        if not isinstance(model_id, str) or not model_id.strip():
            continue
        context_window, context_source = _extract_context_window(raw)
        price_in, price_out, price_source = _extract_prices(raw)
        metadata = _json_safe({k: v for k, v in raw.items() if k != "id"})
        details.append({
            "model_id": model_id.strip(),
            "context_window": context_window,
            "context_source": context_source,
            "price_input_per_1m": price_in,
            "price_output_per_1m": price_out,
            "price_source": price_source,
            "price_declared_at": None,
            "capabilities": _extract_capabilities(raw),
            "metadata": metadata if isinstance(metadata, dict) else {},
        })
    return sorted(details, key=lambda item: item["model_id"])


def _raw_models_from_response(response) -> list[dict]:
    raws: list[dict] = []
    for model in response.data:
        raw: dict = {}
        if hasattr(model, "model_dump"):
            try:
                dumped = model.model_dump()
                if isinstance(dumped, dict):
                    raw = dict(dumped)
            except Exception:
                raw = {}
        model_id = raw.get("id") or getattr(model, "id", None)
        if model_id is not None:
            raw["id"] = model_id
        raws.append(raw)
    return raws


def _extract_message_text(message) -> str:
    """Normalize assistant message.content to a plain text string.

    Some OpenAI-compatible providers (notably GLM via Mistral) return
    ``content`` as a LIST of chunks instead of a string::

        [{"type": "thinking", "thinking": [{"type": "text", "text": "..."}]},
         {"type": "text", "text": "{\"prompt_text\": ...}"}]

    Only chunks whose type is ``text`` (or a typeless chunk with a string
    ``text`` field) are concatenated. Reasoning/thinking chunks are NEVER
    included in the returned text (and therefore never logged or shown).
    String content is returned unchanged; None/unknown content -> "".
    Always returns ``str``.
    """
    content = getattr(message, "content", None)
    if isinstance(content, str):
        return content
    if content is None:
        return ""
    if not isinstance(content, (list, tuple)):
        return ""
    texts: list[str] = []
    for part in content:
        if isinstance(part, dict):
            part_type = part.get("type")
            part_text = part.get("text")
        else:
            part_type = getattr(part, "type", None)
            part_text = getattr(part, "text", None)
        if not isinstance(part_text, str):
            continue
        if part_type in ("thinking", "reasoning", "reasoning_content", "thought"):
            continue
        if part_type == "text" or part_type is None:
            texts.append(part_text)
    # Streaming/prose text chunks are continuations: join without separators
    # so JSON split across chunks stays valid.
    return "".join(texts)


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
        connection_id: Optional[str] = None,
    ):
        super().__init__(
            config,
            api_key=api_key,
            model=model,
            budget=budget,
            tracker=tracker,
            role=role,
            connection_id=connection_id,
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
                follow_redirects=False,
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
                follow_redirects=False,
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
        if status is not None and 400 <= status < 500:
            # Client error (4xx other than 401/403/429): a deterministic
            # rejection — retrying it would only spend more attempts on a
            # doomed request. Not retryable.
            return ProviderError(
                f"Request rejected by '{self.config.name}' (status={status}): {safe_message}",
                provider=self.config.name, model=model, status_code=status,
                retryable=False,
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
        """Build SDK parameters. max_tokens here is the wire value resolved
        by _resolve_request_extras (named value or connection default when
        no max_completion_tokens is present); extra_body and typed
        max_completion_tokens travel inside kwargs."""
        params = {"model": model}
        if max_tokens is not None:
            params["max_tokens"] = max_tokens
        eff_temperature = temperature if temperature is not None else self.default_temperature
        if eff_temperature is not None:
            params["temperature"] = eff_temperature
        params.update(kwargs)
        return params

    def _resolve_model(self, model: Optional[str]) -> str:
        """Resolve the model for this call (revision 4).

        The provider instance is bound to ONE model: its price, spend limit
        and status are resolved for that exact model at build time. A
        mismatching model override is REFUSED instead of silently reusing
        the bound model's tariff or bypassing the model's budget/disabled
        state. To use another model, build a separate provider instance
        (build_provider(..., model=...) / registry.create(..., model=...)).
        """
        if model is None or model == self.model:
            return self.model
        raise ProviderError(
            f"Provider instance '{self.config.name}' is bound to model "
            f"'{self.model}'; a call with model='{model}' is refused: prices, "
            f"budgets and limits are resolved per concrete model, and an "
            f"override must not inherit another model's tariff. Build a "
            f"separate provider instance for the other model.",
            provider=self.config.name, model=model,
        )

    def _resolve_request_extras(self, model: str, max_tokens: Optional[int],
                                kwargs: dict) -> tuple[str, Optional[int], Optional[int]]:
        """Resolve completion limits EXACTLY as the SDK merges the body (rev. 4.2).

        Wire semantics (verified against the openai SDK with a capturing
        transport):
        - extra_body[key], when the key is present, overrides the typed
          parameter of the same name (per key);
        - a typed parameter explicitly set to None reaches the body as null
          (None is NOT absence);
        - max_tokens and max_completion_tokens are two spellings of one
          output limit; when both remain in the body with different values,
          which one the provider applies is provider-defined.

        Rule:
        1. Wire value per key = extra_body value if the key is present
           there, else the typed value. Presence is checked by `in`, never
           by truthiness (0/None/"" must not masquerade as absence).
        2. Explicit null (extra_body null, or typed max_completion_tokens
           explicitly None) reaches the body as null — REFUSED: null is not
           absence and cannot be budget-checked.
        3. Invalid values (bool / non-int / < 1) — refused (named,
           kwargs and extra_body spellings alike).
        4. Both spellings in the body with DIFFERENT values — refused
           BEFORE sending instead of an ambiguous resolution.
        5. Budget/context checks use the limit that actually remains in the
           body (the max of the remaining, equal after rule 4). The
           connection default (default_max_tokens) is merged into the body
           only when no max_completion_tokens is present (the modern
           spelling supersedes the deprecated one) — no artificial conflict.

        Returns (model, check_limit_for_budget, max_tokens_for_params).
        Harmless extra_body keys pass through; Model ID binding and usage
        handling are unchanged (rev. 4 / 4.1).
        """
        extra_body = kwargs.get("extra_body")
        if extra_body is None:
            extra_body = {}
        elif not isinstance(extra_body, dict):
            raise ProviderError(
                f"extra_body must be a dict, got {type(extra_body).__name__}",
                provider=self.config.name, model=model,
            )
        # Model ID binding (rev. 4, unchanged).
        eb_model = extra_body.get("model")
        if eb_model is not None and eb_model != model:
            raise ProviderError(
                f"extra_body must not override the Model ID: the request would "
                f"target '{eb_model}' while this provider instance is bound to "
                f"'{model}'. Model binding, price and budget resolution happen "
                f"per concrete model — build a separate provider instance for "
                f"another model.",
                provider=self.config.name, model=eb_model,
            )

        # Per-key wire resolution (presence by `in`, never truthiness).
        mct_in_kwargs = "max_completion_tokens" in kwargs
        mct_present = ("max_completion_tokens" in extra_body) or mct_in_kwargs
        wire: dict[str, object] = {}
        if "max_tokens" in extra_body:
            wire["max_tokens"] = extra_body["max_tokens"]
        elif max_tokens is not None:
            wire["max_tokens"] = max_tokens  # explicit named argument
        elif not mct_present and self.default_max_tokens is not None:
            wire["max_tokens"] = self.default_max_tokens  # our default only without mct
        if "max_completion_tokens" in extra_body:
            wire["max_completion_tokens"] = extra_body["max_completion_tokens"]
        elif mct_in_kwargs:
            wire["max_completion_tokens"] = kwargs["max_completion_tokens"]

        # Validate every value that would reach the body.
        for key, value in wire.items():
            if value is None:
                raise ProviderError(
                    f"{key}: explicit null would reach the request body; null is "
                    f"not absence — omit the key or pass a positive integer",
                    provider=self.config.name, model=model,
                )
            self._validate_completion_limit(value, model, key)

        # Ambiguous spellings: refuse instead of guessing.
        if "max_tokens" in wire and "max_completion_tokens" in wire \
                and wire["max_tokens"] != wire["max_completion_tokens"]:
            raise ProviderError(
                f"Conflicting output limits: the request body would contain both "
                f"max_tokens={wire['max_tokens']} and max_completion_tokens="
                f"{wire['max_completion_tokens']}; which one the provider applies is "
                f"provider-defined, so the request is refused before sending. "
                f"Send one spelling (or equal values).",
                provider=self.config.name, model=model,
            )

        present = [wire[k] for k in ("max_tokens", "max_completion_tokens") if k in wire]
        check_limit = (
            max(present)
            if present
            else (self.default_max_tokens if self.default_max_tokens is not None else 256)
        )
        # What goes into params["max_tokens"]: the named value, or our
        # default when no max_completion_tokens is present. extra_body's
        # max_tokens travels inside extra_body (the SDK merge applies it).
        if max_tokens is not None:
            params_max_tokens = max_tokens
        elif self.default_max_tokens is not None and not mct_present:
            params_max_tokens = self.default_max_tokens
        else:
            params_max_tokens = None
        return model, check_limit, params_max_tokens

    def _validate_completion_limit(self, value, model: str, name: str) -> None:
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ProviderError(
                f"{name} must be a positive integer, got {value!r}",
                provider=self.config.name, model=model,
            )

    def _preflight(self, messages: Sequence[ChatMessage], max_tokens: Optional[int],
                   *, model: Optional[str] = None):
        """Estimate cost/context and reserve budget BEFORE sending.

        The reservation covers a call slot, token headroom and the estimated
        cost (when the price of THIS model is known), scoped to this
        connection and model — parallel calls observe it while in flight.
        """
        from ..pricing import estimate_tokens
        model = model or self.model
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
                    provider=self.config.name, model=model,
                )
        return self.tracker.preflight(
            prompt_est, completion_est,
            self.config.price_input_per_1m, self.config.price_output_per_1m,
            connection_id=self.connection_id, model_id=model,
        )

    # ------------------------------------------------------------------
    # Shared call executor (sync/async share semantics)
    # ------------------------------------------------------------------

    def _record_success(self, response, *, model: str, start: float,
                        reservation, logical_call_id: str) -> str:
        """Record a successful call. Revision 4.1:

        - Content is extracted FIRST: any failure while reading the response
          (missing/empty choices, ...) leaves a sent AUDIT record with
          UNKNOWN cost, finalizes the reservation exactly once and raises a
          sanitized ProviderError — the executed request is never lost and
          never double-recorded (the success record is written only after
          content extraction succeeded).
        - Usage is normalized (normalize_usage): partial/missing/invalid
          counters are UNCONFIRMED -> UNKNOWN cost, never None in numeric
          aggregates, never a confirmed zero; explicit 0/0 stays CONFIRMED.
        """
        try:
            content = _extract_message_text(response.choices[0].message)
        except Exception as exc:
            self._record_usage(
                model=model, prompt_tokens=0, completion_tokens=0,
                latency=self._now() - start, success=False,
                error_kind=type(exc).__name__, attempts=1,
                reservation=reservation, sent=True, usage_confirmed=False,
                logical_call_id=logical_call_id,
            )
            raise ProviderError(
                f"Malformed response from '{self.config.name}': "
                f"{sanitize_exception(exc, self._secrets())}",
                provider=self.config.name, model=model,
            ) from None
        prompt_tokens, completion_tokens, usage_confirmed = normalize_usage(
            getattr(response, "usage", None))
        self._record_usage(
            model=model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            latency=self._now() - start,
            success=True,
            attempts=1,  # one record per HTTP attempt (revision 4)
            reservation=reservation,
            usage_confirmed=usage_confirmed,  # partial/missing usage -> UNKNOWN, not $0
            logical_call_id=logical_call_id,
        )
        return content

    def _record_failure(self, exc: Exception, *, model: str, start: float,
                        reservation, sent: bool,
                        logical_call_id: Optional[str] = None) -> None:
        """Record a failed call; sent requests get UNKNOWN cost (not free)."""
        if sent:
            self._record_usage(
                model=model, prompt_tokens=0, completion_tokens=0,
                latency=self._now() - start, success=False,
                error_kind=type(exc).__name__, attempts=1,
                reservation=reservation, sent=True, usage_confirmed=False,
                logical_call_id=logical_call_id,
            )
        else:
            self._record_not_sent(
                model=model, latency=self._now() - start,
                error_kind=type(exc).__name__, reservation=reservation,
                logical_call_id=logical_call_id,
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

        model = self._resolve_model(model)  # refuse foreign model ids (rev. 4)
        # Resolve what the request will ACTUALLY carry (extra_body merge,
        # limit conflicts, nulls) BEFORE any checks — identically for
        # sync and async (rev. 4.2).
        model, max_tokens, params_max_tokens = self._resolve_request_extras(model, max_tokens, kwargs)
        self.require_configured()  # fail fast on config errors, before any reservation
        reservation = self._preflight(messages, max_tokens, model=model)  # call slot reserved
        start = self._now()
        call_id = uuid.uuid4().hex  # groups this logical call's HTTP attempts
        recorded = False  # a per-attempt record exists for this logical call
        try:
            client = self._get_sync_client()
            params = self._build_kwargs(model, params_max_tokens, temperature, kwargs)

            @retry(
                retry=retry_if_exception(lambda e: isinstance(e, ProviderError) and e.retryable),
                wait=wait_exponential(multiplier=1, min=1, max=30),
                stop=stop_after_attempt(self.budget.max_retries + 1),
                reraise=True,
            )
            def _call():
                nonlocal recorded
                # Per-attempt control BEFORE every attempt (incl. the first):
                # attempt limits AND the unknown-cost policy (a sent-failed
                # previous attempt stops the call under the default policy).
                self.tracker.check_attempt(
                    connection_id=self.connection_id, model_id=model,
                )
                try:
                    return client.chat.completions.create(
                        messages=list(messages), **params
                    )
                except Exception as exc:
                    mapped = self._map_error(exc, model)
                    recorded = True
                    # Record THIS sent attempt individually (revision 4):
                    # its billing stays UNKNOWN — success of a later attempt
                    # never erases it. `from None` keeps the unsanitized
                    # original out of the visible traceback; the mapped
                    # message already carries the redacted chain summary.
                    self._record_usage(
                        model=model, prompt_tokens=0, completion_tokens=0,
                        latency=self._now() - start, success=False,
                        error_kind=type(mapped).__name__, attempts=1,
                        reservation=reservation, sent=True,
                        usage_confirmed=False, logical_call_id=call_id,
                    )
                    raise mapped from None

            response = _call()
        except Exception as exc:
            if not recorded:
                # Nothing was sent for this logical call (client creation,
                # parameter preparation or first-attempt budget refusal):
                # not-sent audit entry; the reservation is finalized by it.
                self._record_failure(exc, model=model, start=start,
                                     reservation=reservation, sent=False,
                                     logical_call_id=call_id)
            raise
        return self._record_success(response, model=model, start=start,
                                    reservation=reservation, logical_call_id=call_id)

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

        model = self._resolve_model(model)  # refuse foreign model ids (rev. 4)
        # Resolve what the request will ACTUALLY carry (extra_body merge,
        # limit conflicts, nulls) BEFORE any checks — identically for
        # sync and async (rev. 4.2).
        model, max_tokens, params_max_tokens = self._resolve_request_extras(model, max_tokens, kwargs)
        self.require_configured()
        reservation = self._preflight(messages, max_tokens, model=model)
        start = self._now()
        call_id = uuid.uuid4().hex
        recorded = False  # a per-attempt record exists for this logical call
        sent = False  # an HTTP request may be in flight (cancellation window)
        try:
            client = self._get_async_client()
            params = self._build_kwargs(model, params_max_tokens, temperature, kwargs)

            @retry(
                retry=retry_if_exception(lambda e: isinstance(e, ProviderError) and e.retryable),
                wait=wait_exponential(multiplier=1, min=1, max=30),
                stop=stop_after_attempt(self.budget.max_retries + 1),
                reraise=True,
            )
            async def _call():
                nonlocal recorded, sent
                self.tracker.check_attempt(
                    connection_id=self.connection_id, model_id=model,
                )
                sent = True
                try:
                    return await client.chat.completions.create(
                        messages=list(messages), **params
                    )
                except Exception as exc:
                    mapped = self._map_error(exc, model)
                    recorded = True
                    # Per-attempt record; unknown billing is never erased by
                    # a later attempt (revision 4).
                    self._record_usage(
                        model=model, prompt_tokens=0, completion_tokens=0,
                        latency=self._now() - start, success=False,
                        error_kind=type(mapped).__name__, attempts=1,
                        reservation=reservation, sent=True,
                        usage_confirmed=False, logical_call_id=call_id,
                    )
                    raise mapped from None

            response = await _call()
        except asyncio.CancelledError:
            # Cancellation: if a request was in flight, its outcome (and
            # billing) is unknown — recorded as UNKNOWN, never free. If
            # nothing was sent, a not-sent audit entry. Either way the
            # reservation is finalized exactly once; no double record when a
            # previous attempt already recorded itself.
            if not recorded:
                self._record_failure(
                    ProviderError("cancelled", provider=self.config.name, model=model),
                    model=model, start=start,
                    reservation=reservation, sent=sent,
                    logical_call_id=call_id,
                )
            raise
        except Exception as exc:
            if not recorded:
                self._record_failure(exc, model=model, start=start,
                                     reservation=reservation, sent=False,
                                     logical_call_id=call_id)
            raise
        return self._record_success(response, model=model, start=start,
                                    reservation=reservation, logical_call_id=call_id)

    # ------------------------------------------------------------------
    # Model listing — same unified pre-send control as generation
    # ------------------------------------------------------------------

    def _fetch_models_raw_sync(self) -> list[dict]:
        """GET /models through the unified pre-send budget control.

        max_calls=0 (or an exhausted budget) blocks this auxiliary request
        too. Cost is unknown for auxiliary calls unless prices exist, so the
        unknown-cost policy applies here as well. Exactly one GET /models is
        sent: no URL from the response is ever followed, and the API key is
        only ever attached to this provider's own base URL by the transport.
        """
        self.require_configured()
        reservation = self.tracker.preflight(
            0, 0,
            self.config.price_input_per_1m, self.config.price_output_per_1m,
            connection_id=self.connection_id, model_id=self.model,
        )
        start = self._now()
        call_id = uuid.uuid4().hex
        sent = False
        try:
            client = self._get_sync_client()
            self.tracker.check_attempt(
                connection_id=self.connection_id, model_id=self.model,
            )
            sent = True
            response = client.models.list()
        except Exception as exc:
            if isinstance(exc, BudgetExceededError):
                mapped = exc  # budget/policy errors keep their type
            else:
                mapped = self._map_error(exc, self.model)
            if sent:
                self._record_usage(
                    model=self.model, prompt_tokens=0, completion_tokens=0,
                    latency=self._now() - start, success=False,
                    error_kind=type(mapped).__name__, attempts=1,
                    reservation=reservation, sent=True, usage_confirmed=False,
                    logical_call_id=call_id,
                )
            else:
                self._record_not_sent(
                    model=self.model, latency=self._now() - start,
                    error_kind=type(mapped).__name__,
                    reservation=reservation, logical_call_id=call_id,
                )
            raise mapped from None  # no unsanitized chain in the traceback
        raws = _raw_models_from_response(response)
        self._record_usage(
            model=self.model, prompt_tokens=0, completion_tokens=0,
            latency=self._now() - start, success=True, attempts=1,
            reservation=reservation, usage_confirmed=False,
            billable=False,  # declared non-billable metadata call (not verified)
            logical_call_id=call_id,
        )
        return raws

    async def _fetch_models_raw_async(self) -> list[dict]:
        self.require_configured()
        reservation = self.tracker.preflight(
            0, 0,
            self.config.price_input_per_1m, self.config.price_output_per_1m,
            connection_id=self.connection_id, model_id=self.model,
        )
        start = self._now()
        call_id = uuid.uuid4().hex
        sent = False
        try:
            client = self._get_async_client()
            self.tracker.check_attempt(
                connection_id=self.connection_id, model_id=self.model,
            )
            sent = True
            response = await client.models.list()
        except asyncio.CancelledError:
            self._record_failure(
                ProviderError("cancelled", provider=self.config.name, model=self.model),
                model=self.model, start=start,
                reservation=reservation, sent=sent, logical_call_id=call_id,
            )
            raise
        except Exception as exc:
            if isinstance(exc, BudgetExceededError):
                mapped = exc  # budget/policy errors keep their type
            else:
                mapped = self._map_error(exc, self.model)
            if sent:
                self._record_usage(
                    model=self.model, prompt_tokens=0, completion_tokens=0,
                    latency=self._now() - start, success=False,
                    error_kind=type(mapped).__name__, attempts=1,
                    reservation=reservation, sent=True, usage_confirmed=False,
                    logical_call_id=call_id,
                )
            else:
                self._record_not_sent(
                    model=self.model, latency=self._now() - start,
                    error_kind=type(mapped).__name__,
                    reservation=reservation, logical_call_id=call_id,
                )
            raise mapped from None  # no unsanitized chain in the traceback
        raws = _raw_models_from_response(response)
        self._record_usage(
            model=self.model, prompt_tokens=0, completion_tokens=0,
            latency=self._now() - start, success=True, attempts=1,
            reservation=reservation, usage_confirmed=False,
            billable=False,  # declared non-billable metadata call (not verified)
            logical_call_id=call_id,
        )
        return raws

    def list_models(self) -> list[str]:
        """GET /models: sorted model ids (compatibility method)."""
        raws = self._fetch_models_raw_sync()
        return sorted(str(raw["id"]) for raw in raws if raw.get("id") is not None)

    def list_model_details(self) -> list[dict]:
        """GET /models with real per-model metadata (context, prices, caps)."""
        return normalize_model_details(self._fetch_models_raw_sync())

    async def alist_models(self) -> list[str]:
        raws = await self._fetch_models_raw_async()
        return sorted(str(raw["id"]) for raw in raws if raw.get("id") is not None)

    async def alist_model_details(self) -> list[dict]:
        return normalize_model_details(await self._fetch_models_raw_async())
