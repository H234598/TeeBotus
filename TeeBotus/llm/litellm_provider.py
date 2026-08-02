from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from TeeBotus.instructions import BotInstructions
from TeeBotus.llm.base import LLMAPIError, LLMCitation, LLMResponse
from TeeBotus.llm.capabilities import LITELLM_TEXT_CAPABILITIES
from TeeBotus.llm.free_tier import (
    GeminiBudgetReservation,
    GeminiFreeTierGuard,
    GeminiFreeTierLimits,
    estimate_litellm_input_tokens,
    provider_is_paid_google_gemini,
    quota_owner_id,
    resolve_gemini_free_tier_limits,
    route_uses_gemini_api,
    route_uses_google_gemini,
)
from TeeBotus.llm.keyring import RotatingAPIKeyRing
from TeeBotus.runtime.log_context import logging_context, next_llm_call_id

LOGGER = logging.getLogger("TeeBotus.llm.litellm_provider")
LOCAL_OLLAMA_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

LITELLM_PROVIDER_ALIASES = {
    "litellm",
    "litellm_gemini_stateless",
    "litellm_gemini_paid_stateless",
    "ollama",
    "huggingface",
    "hf",
    "groq",
    "gemini",
    "vertex_ai",
}
KNOWN_LITELLM_MODEL_PREFIXES = (
    "openai/",
    "ollama/",
    "ollama_chat/",
    "huggingface/",
    "groq/",
    "gemini/",
    "anthropic/",
    "azure/",
    "bedrock/",
    "vertex_ai/",
    "together_ai/",
    "openrouter/",
)
URL_CREDENTIAL_RE = re.compile(r"(?:[a-z][a-z0-9+.-]*://|(?:target|base_url|api_base|url)=)[^\s/@:=]+:[^\s/@]+@", re.IGNORECASE)
SECRET_ASSIGNMENT_RE = re.compile(
    r"\b([A-Za-z0-9_ -]*(?:api[_ -]?key|access[_ -]?token|auth[_ -]?token|bearer[_ -]?token|token|secret|password)[A-Za-z0-9_ -]*)\s*[:=]\s*([^,\s)]+)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class LiteLLMSettings:
    model: str
    provider: str = "litellm"
    fallback_models: tuple[str, ...] = ()
    fallback_api_keys: Mapping[str, str] | None = None
    fallback_api_bases: Mapping[str, str] | None = None
    use_instruction_fallback_models: bool = True
    api_key: str = ""
    api_key_ring: tuple[str, ...] = ()
    api_base: str = ""
    timeout: int = 90
    temperature: float | None = None
    max_tokens: int | None = None
    service_tier: str = ""
    timeout_override: bool = False
    temperature_override: bool = False
    max_tokens_override: bool = False
    gemini_free_tier_limits: GeminiFreeTierLimits | None = None


class LiteLLMTextClient:
    """Text-only LiteLLM adapter.

    OpenAI-specific capabilities such as images, TTS, transcription, and
    previous_response_id remain owned by OpenAIClient until equivalent
    capability flags exist for other providers.
    """

    provider_name = "litellm"
    capabilities = LITELLM_TEXT_CAPABILITIES

    def __init__(
        self,
        settings: LiteLLMSettings | None = None,
        *,
        provider: str = "litellm",
        model: str = "",
        fallback_models: tuple[str, ...] = (),
        api_key: str = "",
        api_base: str = "",
        timeout: int = 90,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> None:
        resolved = settings or LiteLLMSettings(
            provider=provider,
            model=model,
            fallback_models=fallback_models,
            fallback_api_keys=None,
            fallback_api_bases=None,
            api_key=api_key,
            api_key_ring=(),
            api_base=api_base,
            timeout=timeout,
            temperature=temperature,
            max_tokens=max_tokens,
            service_tier="",
        )
        self.settings = resolved
        self.provider = normalize_llm_provider(resolved.provider)
        self.provider_name = self.provider if self.provider in {"litellm_gemini_stateless", "litellm_gemini_paid_stateless"} else "litellm"
        self.model = resolved.model.strip()
        self.normalized_model = _litellm_model_name(self.provider, self.model)
        self.fallback_models = tuple(item.strip() for item in resolved.fallback_models if item.strip())
        self.fallback_api_keys = {
            _litellm_model_name(self.provider, str(model or "").strip()): str(api_key or "").strip()
            for model, api_key in dict(resolved.fallback_api_keys or {}).items()
            if _litellm_model_name(self.provider, str(model or "").strip()) and str(api_key or "").strip()
        }
        self.fallback_api_bases = {
            _litellm_model_name(self.provider, str(model or "").strip()): str(api_base or "").strip()
            for model, api_base in dict(resolved.fallback_api_bases or {}).items()
            if _litellm_model_name(self.provider, str(model or "").strip()) and str(api_base or "").strip()
        }
        self.use_instruction_fallback_models = bool(resolved.use_instruction_fallback_models)
        self.api_key = resolved.api_key.strip()
        self.api_key_ring = RotatingAPIKeyRing(resolved.api_key_ring, name=f"{self.provider}:{self.model}") if resolved.api_key_ring else None
        self.api_base = resolved.api_base.strip()
        self.timeout = resolved.timeout
        self.temperature = resolved.temperature
        self.max_tokens = resolved.max_tokens
        self.service_tier = _normalize_litellm_service_tier(resolved.service_tier)
        self.gemini_free_tier_limits = _resolve_litellm_gemini_free_tier_limits(
            provider=self.provider,
            model=self.model,
            fallback_models=self.fallback_models,
            explicit_limits=resolved.gemini_free_tier_limits,
        )
        self.gemini_free_tier_guard = GeminiFreeTierGuard(self.gemini_free_tier_limits)

    def create_reply(
        self,
        user_text: str,
        instructions: BotInstructions,
        previous_response_id: str | None = None,
        *,
        _tools: tuple[Mapping[str, object], ...] = (),
    ) -> LLMResponse:
        try:
            completion = _import_litellm_completion()
        except ImportError as exc:
            raise LLMAPIError("LiteLLM is not installed") from exc

        models = _resolve_litellm_models(
            self.provider,
            instructions,
            self.model,
            self.fallback_models,
            use_instruction_fallback_models=self.use_instruction_fallback_models,
        )
        if _tools:
            models = tuple(
                model
                for model in models
                if _model_uses_google_gemini(provider=self.provider, model=model)
            )
        if not models:
            raise LLMAPIError("LiteLLM model must not be empty")

        if previous_response_id:
            LOGGER.debug("Ignoring previous_response_id for LiteLLM text provider; provider has no Responses state capability.")

        errors: list[str] = []
        base_kwargs = self._completion_kwargs(user_text, instructions)
        if _tools:
            base_kwargs["tools"] = [dict(tool) for tool in _tools]
        primary_model = models[0]
        for model in models:
            _validate_litellm_local_service_targets(
                (model,),
                self._completion_kwargs_for_model(base_kwargs, model, primary_model=primary_model),
            )
        for model in models:
            for ring_key in self._api_key_attempts_for_model(model):
                kwargs = self._completion_kwargs_for_model(
                    base_kwargs,
                    model,
                    api_key_override=ring_key,
                    primary_model=primary_model,
                )
                quota_owner = quota_owner_id(
                    api_key=str(kwargs.get("api_key") or ""),
                    provider=_quota_owner_provider(provider=self.provider, model=model),
                    model=model,
                    api_base=str(kwargs.get("api_base") or ""),
                )
                reservation = self._reserve_google_free_tier_budget(
                    quota_owner=quota_owner,
                    model=model,
                    kwargs=kwargs,
                    ring_key=ring_key,
                )
                if reservation is not None and not reservation.allowed:
                    errors.append(f"provider={self.provider} model={model}: {reservation.reason}")
                    LOGGER.warning(
                        "LiteLLM Gemini/Vertex free-tier guard skipped provider call for provider=%s model=%s: %s",
                        self.provider,
                        model,
                        reservation.reason,
                    )
                    if ring_key:
                        self.api_key_ring.mark_limited(ring_key)  # type: ignore[union-attr]
                        continue
                    continue
                call_id = next_llm_call_id("litellm")
                started_at = time.perf_counter()
                api_base_log = _safe_litellm_api_base(kwargs.get("api_base"))
                try:
                    with logging_context(
                        component="litellm",
                        operation="completion",
                        purpose=self.provider_name,
                        llm_call_id=call_id,
                        provider=self.provider,
                        model=model,
                        api_base=api_base_log,
                    ):
                        LOGGER.info(
                            "LiteLLM completion started call_id=%s provider=%s model=%s api_base=%s timeout=%s fallback_count=%s",
                            call_id,
                            self.provider,
                            model,
                            api_base_log,
                            kwargs.get("timeout"),
                            len(models) - 1,
                        )
                        response = completion(model=model, **kwargs)
                except Exception as exc:  # LiteLLM normalizes provider exceptions, but versions differ.
                    detail = _redact_litellm_error(exc, kwargs)
                    errors.append(f"provider={self.provider} model={model}: {type(exc).__name__}: {detail}")
                    LOGGER.warning("LiteLLM completion failed call_id=%s provider=%s model=%s: %s", call_id, self.provider, model, detail)
                    if ring_key and _is_usage_limit_error(exc, detail):
                        self.api_key_ring.mark_limited(ring_key)  # type: ignore[union-attr]
                        LOGGER.warning("Gemini/LiteLLM API key hit a usage limit; trying next configured key.")
                        continue
                    break
                text = _extract_litellm_text(response)
                if not text:
                    errors.append(f"provider={self.provider} model={model}: empty text")
                    LOGGER.warning("LiteLLM completion returned empty text for provider=%s model=%s.", self.provider, model)
                    break
                usage = _extract_usage(response)
                _add_litellm_response_cost(usage, response)
                LOGGER.info(
                    "LiteLLM completion finished call_id=%s provider=%s model=%s elapsed_ms=%s response_chars=%s usage=%s",
                    call_id,
                    self.provider,
                    model,
                    int((time.perf_counter() - started_at) * 1000),
                    len(text),
                    _compact_usage_for_log(usage),
                )
                if reservation is not None:
                    actual_input_tokens = _extract_input_tokens(usage)
                    if actual_input_tokens is not None:
                        self.gemini_free_tier_guard.adjust_reserved_tokens(
                            quota_owner=quota_owner,
                            model=model,
                            reserved_input_tokens=reservation.input_tokens,
                            actual_input_tokens=actual_input_tokens,
                        )
                if ring_key:
                    self.api_key_ring.mark_success(ring_key)  # type: ignore[union-attr]
                return LLMResponse(
                    text=text,
                    response_id=None,
                    provider=self.provider_name,
                    model=model,
                    usage=usage,
                    citations=_extract_litellm_citations(response),
                )
        detail = "; ".join(errors) if errors else "no models attempted"
        raise LLMAPIError(f"LiteLLM completion failed for all configured models: {detail}")

    def create_grounded_reply(self, user_text: str, instructions: BotInstructions) -> LLMResponse:
        if self.provider not in {
            "litellm_gemini_stateless",
            "litellm_gemini_paid_stateless",
        }:
            raise LLMAPIError("Grounded web search requires a LiteLLM Gemini stateless provider")
        return self.create_reply(
            user_text,
            instructions,
            previous_response_id=None,
            _tools=({"type": "web_search"},),
        )

    def _completion_kwargs(self, user_text: str, instructions: BotInstructions, *, api_key_override: str | None = None) -> dict[str, object]:
        kwargs: dict[str, object] = {
            "messages": [
                {"role": "system", "content": instructions.openai_instructions_text()},
                {"role": "user", "content": user_text},
            ],
            "timeout": self.timeout
            if self.settings.timeout_override
            else (instructions.llm_timeout_seconds or instructions.openai_timeout_seconds or self.timeout),
        }
        max_tokens = self.max_tokens if self.settings.max_tokens_override else instructions.llm_max_output_tokens
        if max_tokens is None:
            max_tokens = self.max_tokens
        if max_tokens is None:
            max_tokens = instructions.openai_max_output_tokens
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        temperature = self.temperature if self.settings.temperature_override else instructions.llm_temperature
        if temperature is None:
            temperature = self.temperature
        if temperature is not None:
            kwargs["temperature"] = temperature
        api_base = (self.api_base or instructions.llm_base_url).strip()
        if api_base:
            kwargs["api_base"] = api_base
        api_key = str(api_key_override or "").strip() or _resolve_litellm_api_key(instructions, self.api_key)
        if api_key:
            kwargs["api_key"] = api_key
        return kwargs

    def _completion_kwargs_for_model(
        self,
        base_kwargs: dict[str, object],
        model: str,
        *,
        api_key_override: str | None = None,
        primary_model: str = "",
    ) -> dict[str, object]:
        kwargs = dict(base_kwargs)
        if self._uses_distinct_provider_scope(model, primary_model=primary_model):
            kwargs.pop("api_base", None)
            kwargs.pop("api_key", None)
        api_base = self.fallback_api_bases.get(model)
        if api_base:
            kwargs["api_base"] = api_base
        api_key = self.fallback_api_keys.get(model)
        if api_key:
            kwargs["api_key"] = api_key
        ring_key = str(api_key_override or "").strip()
        if ring_key:
            kwargs["api_key"] = ring_key
        if self.service_tier and _model_uses_google_gemini(provider=self.provider, model=model):
            kwargs["service_tier"] = self.service_tier
        return kwargs

    def _uses_distinct_provider_scope(self, model: str, *, primary_model: str = "") -> bool:
        primary = primary_model or self.normalized_model
        if not model or not primary or model == primary:
            return False
        primary_scope = _litellm_provider_scope(self.provider, primary)
        target_scope = _litellm_provider_scope(self.provider, model)
        return bool(primary_scope and target_scope and primary_scope != target_scope)

    def _api_key_attempts_for_model(self, model: str) -> tuple[str | None, ...]:
        if self.api_key_ring is None:
            return (None,)
        if not _model_uses_gemini_api(provider=self.provider, model=model):
            return (None,)
        return tuple(self.api_key_ring.ordered_keys())

    def _reserve_google_free_tier_budget(
        self,
        *,
        quota_owner: str,
        model: str,
        kwargs: Mapping[str, object],
        ring_key: str | None,
    ) -> GeminiBudgetReservation | None:
        if not _model_uses_google_gemini(provider=self.provider, model=model):
            return None
        messages = kwargs.get("messages")
        if not isinstance(messages, Sequence):
            return None
        estimated_input_tokens = estimate_litellm_input_tokens(
            tuple(message for message in messages if isinstance(message, Mapping))
        )
        reservation = self.gemini_free_tier_guard.reserve(
            quota_owner=quota_owner,
            model=model,
            estimated_input_tokens=estimated_input_tokens,
        )
        if not reservation.allowed and ring_key:
            reservation = GeminiBudgetReservation(
                allowed=False,
                input_tokens=reservation.input_tokens,
                reason=f"{reservation.reason}; trying next configured project key",
            )
        return reservation


def _import_litellm_completion() -> Any:
    """Import LiteLLM without allowing its optional dotenv loader to mutate us.

    LiteLLM may load a repository ``.env`` as an import side effect. TeeBotus
    owns its process environment and loads configuration explicitly at the
    runtime boundary, so a library import must not silently add or replace
    environment variables for later operations.
    """

    before = dict(os.environ)
    try:
        from litellm import completion
    finally:
        added = set(os.environ).difference(before)
        for key in added:
            os.environ.pop(key, None)
        for key, value in before.items():
            if os.environ.get(key) != value:
                os.environ[key] = value
    return completion


def normalize_llm_provider(value: str) -> str:
    normalized = str(value or "").strip().casefold().replace("-", "_")
    if normalized in {"", "openai", "responses", "openai_responses"}:
        return "openai"
    if normalized in {"litellm", "lite_llm", "llm"}:
        return "litellm"
    if normalized in {"litellm_gemini_stateless", "litellm_gemini_text", "gemini_stateless_litellm"}:
        return "litellm_gemini_stateless"
    if normalized in {
        "litellm_gemini_paid_stateless",
        "litellm_gemini_paid_state_less",
        "litellm_gemini_paid_text",
        "gemini_paid_stateless_litellm",
    }:
        return "litellm_gemini_paid_stateless"
    if normalized in {
        "litellm_gemini_stateful",
        "litellm_gemini_statefull",
        "litellm_gemini_interactions",
        "gemini_interactions",
        "google_interactions",
        "interactions",
        "gemini_stateful",
        "gemini_statefull",
    }:
        return "litellm_gemini_stateful"
    if normalized in {
        "litellm_gemini_paid_stateful",
        "litellm_gemini_paid_statefull",
        "litellm_gemini_paid_interactions",
        "gemini_paid_stateful",
        "gemini_paid_statefull",
        "gemini_paid_interactions",
    }:
        return "litellm_gemini_paid_stateful"
    if normalized in {"ollama", "local_ollama"}:
        return "ollama"
    if normalized in {"huggingface", "hugging_face", "hf"}:
        return "huggingface"
    if normalized in {"hf_pool", "hfpool", "huggingface_pool", "hugging_face_pool"}:
        return "hf_pool"
    if normalized in {"groq"}:
        return "groq"
    if normalized in {"gemini", "google", "google_ai"}:
        return "gemini"
    if normalized in {"vertex", "vertex_ai", "google_vertex", "google_vertex_ai"}:
        return "vertex_ai"
    return normalized


def parse_fallback_models(value: object) -> tuple[str, ...]:
    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        return tuple(str(item or "").strip() for item in value if str(item or "").strip())
    return tuple(part.strip() for part in str(value or "").split(",") if part.strip())


def _resolve_litellm_models(
    provider: str,
    instructions: BotInstructions,
    default_model: str,
    default_fallback_models: tuple[str, ...],
    *,
    use_instruction_fallback_models: bool = True,
) -> tuple[str, ...]:
    configured_model = (default_model or instructions.llm_model).strip()
    if not configured_model:
        raise LLMAPIError(f"LLM provider {provider} requires llm_model or TEEBOTUS_LLM_MODEL")
    fallback_models = default_fallback_models
    if not fallback_models and use_instruction_fallback_models:
        fallback_models = tuple(instructions.llm_fallback_models)
    ordered = [configured_model, *fallback_models]
    result: list[str] = []
    for model in ordered:
        normalized = _litellm_model_name(provider, model)
        if normalized and normalized not in result:
            result.append(normalized)
    return tuple(result)


def _litellm_model_name(provider: str, model: str) -> str:
    value = model.strip()
    if not value:
        return value
    explicit = _canonical_litellm_model_prefix(value)
    if explicit:
        return explicit
    if provider == "litellm":
        return value
    prefixes = {
        "ollama": "ollama/",
        "huggingface": "huggingface/",
        "groq": "groq/",
        "gemini": "gemini/",
        "litellm_gemini_stateless": "gemini/",
        "litellm_gemini_paid_stateless": "gemini/",
        "vertex_ai": "vertex_ai/",
    }
    prefix = prefixes.get(provider, "")
    if prefix and not value.startswith(prefix):
        return f"{prefix}{value}"
    return value


def _canonical_litellm_model_prefix(model: str) -> str:
    value = str(model or "").strip()
    lowered = value.casefold()
    for prefix in KNOWN_LITELLM_MODEL_PREFIXES:
        if lowered.startswith(prefix):
            return f"{prefix}{value[len(prefix):]}"
    return ""


def _litellm_provider_scope(provider: str, model: str) -> str:
    value = str(model or "").strip().casefold()
    if value.startswith(("ollama/", "ollama_chat/")):
        return "ollama"
    for prefix in KNOWN_LITELLM_MODEL_PREFIXES:
        if value.startswith(prefix):
            return _litellm_prefix_scope(prefix[:-1])
    return _litellm_provider_alias_scope(provider)


def _litellm_prefix_scope(prefix: str) -> str:
    normalized = str(prefix or "").strip().casefold()
    if normalized == "ollama_chat":
        return "ollama"
    return normalized


def _litellm_provider_alias_scope(provider: str) -> str:
    normalized = normalize_llm_provider(provider)
    if normalized in {
        "gemini",
        "litellm_gemini_stateless",
        "litellm_gemini_stateful",
        "litellm_gemini_paid_stateless",
        "litellm_gemini_paid_stateful",
    }:
        return "gemini"
    if normalized in {"litellm", "openai"}:
        return "openai"
    if normalized == "ollama":
        return "ollama"
    if normalized == "huggingface":
        return "huggingface"
    if normalized in {"groq", "vertex_ai"}:
        return normalized
    return normalized


def _resolve_litellm_api_key(instructions: BotInstructions, default_api_key: str) -> str:
    env_name = str(instructions.llm_api_key_env or "").strip()
    if env_name:
        return os.environ.get(env_name, "").strip() or default_api_key.strip()
    return default_api_key.strip()


def _normalize_litellm_service_tier(value: object) -> str:
    text = str(value or "").strip()
    normalized = text.casefold()
    if normalized in {"", "none", "null", "0", "false", "off", "disabled", "aus", "nein", "no"}:
        return ""
    if normalized == "flex":
        return "flex"
    return text


def _is_usage_limit_error(exc: Exception, redacted_detail: str) -> bool:
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if str(status or "").strip() == "429":
        return True
    text = f"{type(exc).__name__} {redacted_detail} {exc}".casefold()
    return any(
        marker in text
        for marker in (
            "429",
            "too many requests",
            "rate limit",
            "ratelimit",
            "resource_exhausted",
            "insufficient_quota",
            "quota exceeded",
            "quota_exceeded",
            "usage limit",
        )
    )


def _validate_litellm_local_service_targets(
    models: tuple[str, ...],
    kwargs: Mapping[str, object],
    *,
    fallback_api_bases: Mapping[str, str] | None = None,
) -> None:
    fallback_bases = fallback_api_bases or {}
    for model in models:
        if not _litellm_model_uses_ollama(model):
            continue
        api_base = str(fallback_bases.get(model) or kwargs.get("api_base") or "").strip()
        if not api_base:
            continue
        reason = _unsafe_local_ollama_api_base_reason(api_base)
        if reason:
            raise LLMAPIError(f"Unsafe Ollama api_base: {reason}")


def _litellm_model_uses_ollama(model: object) -> bool:
    return str(model or "").strip().casefold().startswith(("ollama/", "ollama_chat/"))


def _unsafe_local_ollama_api_base_reason(api_base: str) -> str:
    text = str(api_base or "").strip()
    if not text:
        return ""
    if "://" not in text and not text.startswith("//"):
        text = f"http://{text}"
    try:
        parsed = urlsplit(text)
        port = parsed.port
    except ValueError:
        return "invalid URL"
    if parsed.scheme and parsed.scheme not in {"http", "https"}:
        return "scheme must be http or https"
    if parsed.username or parsed.password:
        return "credentials are not allowed"
    if parsed.query or parsed.fragment:
        return "query and fragment are not allowed"
    host = (parsed.hostname or "127.0.0.1").strip().casefold()
    if host not in LOCAL_OLLAMA_HOSTS:
        return "host must be loopback"
    if port is not None and port <= 0:
        return "invalid port"
    return ""


def _redact_litellm_error(exc: Exception, kwargs: dict[str, object]) -> str:
    text = str(exc)
    api_key = str(kwargs.get("api_key") or "").strip()
    if api_key:
        text = text.replace(api_key, "<redacted>")
    text = URL_CREDENTIAL_RE.sub(lambda match: _redact_url_credentials(match.group(0)), text)
    text = _redact_url_credentials(text)
    text = SECRET_ASSIGNMENT_RE.sub(_redact_secret_assignment, text)
    # Common provider-key shapes. Keep this conservative so normal diagnostics
    # remain readable while accidental secrets are removed.
    text = re.sub(r"\bsk-[A-Za-z0-9_-]{8,}\b", "sk-<redacted>", text)
    text = re.sub(r"\bxox[baprs]-[A-Za-z0-9_-]{8,}\b", "xox-<redacted>", text)
    text = re.sub(r"\bsyt_[A-Za-z0-9_=-]{8,}\b", "syt_<redacted>", text)
    text = re.sub(r"\bgh[pousr]_[A-Za-z0-9_]{8,}\b", "gh_<redacted>", text)
    text = re.sub(r"\bgithub_pat_[A-Za-z0-9_]{12,}\b", "github_pat_<redacted>", text)
    text = re.sub(r"\bglpat-[A-Za-z0-9_-]{8,}\b", "glpat-<redacted>", text)
    text = re.sub(r"\bhf_[A-Za-z0-9]{8,}\b", "hf_<redacted>", text)
    text = re.sub(r"\bgsk_[A-Za-z0-9]{8,}\b", "gsk_<redacted>", text)
    text = re.sub(r"\bAIza[0-9A-Za-z_-]{16,}\b", "AIza<redacted>", text)
    return text


def _redact_url_credentials(value: str) -> str:
    text = str(value or "")
    text = re.sub(r"(?<=://)[^\s/@:=]+:[^\s/@]+@", "<redacted>@", text)
    text = re.sub(r"\b[^\s/@:=]+:[^\s/@]+@", "<redacted>@", text)
    return re.sub(
        r"\b((?:target|base_url|api_base|url)=)[^\s/@:=]+:[^\s/@]+@",
        r"\1<redacted>@",
        text,
        flags=re.IGNORECASE,
    )


def _redact_secret_assignment(match: re.Match[str]) -> str:
    key = match.group(1)
    value = match.group(2)
    if _secret_assignment_key_is_usage_metric(key) and _looks_like_numeric_metric(value):
        return match.group(0)
    if _secret_assignment_key_is_env_name(key) and _looks_like_env_var_name(value):
        return match.group(0)
    return f"{key}=<redacted>"


def _secret_assignment_key_is_env_name(key: str) -> bool:
    normalized = re.sub(r"[\s-]+", "_", str(key or "").strip().casefold())
    return normalized.endswith("_env")


def _secret_assignment_key_is_usage_metric(key: str) -> bool:
    normalized = re.sub(r"[\s-]+", "_", str(key or "").strip().casefold())
    return normalized in {
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
        "cached_tokens",
        "completion_tokens",
        "input_token_count",
        "input_tokens",
        "max_tokens",
        "output_token_count",
        "output_tokens",
        "prompt_tokens",
        "reasoning_tokens",
        "tokens",
        "total_cached_tokens",
        "total_input_tokens",
        "total_output_tokens",
        "total_token_count",
        "total_tokens",
    }


def _looks_like_env_var_name(value: str) -> bool:
    return bool(re.fullmatch(r"[A-Z][A-Z0-9_]{2,}", str(value or "").strip().strip("\"'`")))


def _looks_like_numeric_metric(value: str) -> bool:
    return bool(re.fullmatch(r"[+-]?\d+(?:\.\d+)?", str(value or "").strip().strip("\"'`")))


def _extract_litellm_text(response: object) -> str:
    choices = _response_value(response, "choices")
    if not isinstance(choices, Sequence) or isinstance(choices, str | bytes | bytearray):
        return ""
    for choice in choices:
        text = _extract_litellm_choice_text(choice)
        if text:
            return text
    return ""


def _extract_litellm_citations(response: object) -> tuple[LLMCitation, ...]:
    choices = _response_value(response, "choices")
    if not isinstance(choices, Sequence) or isinstance(choices, str | bytes | bytearray):
        return ()
    citations: list[LLMCitation] = []
    seen: set[str] = set()
    for choice in choices[:8]:
        message = _response_value(choice, "message")
        annotations = _response_value(message, "annotations")
        if not isinstance(annotations, Sequence) or isinstance(annotations, str | bytes | bytearray):
            continue
        for annotation in annotations[:100]:
            citation = _response_value(annotation, "url_citation")
            source = citation if citation is not None else annotation
            url = str(_response_value(source, "url") or "").strip()
            title = str(_response_value(source, "title") or "").strip()
            if not _is_https_citation_url(url) or url in seen:
                continue
            seen.add(url)
            citations.append(LLMCitation(url=url[:2000], title=title[:300]))
    return tuple(citations)


def _is_https_citation_url(value: str) -> bool:
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    return parsed.scheme == "https" and bool(parsed.hostname) and not parsed.username and not parsed.password


def _extract_litellm_choice_text(choice: object) -> str:
    message = _response_value(choice, "message")
    if message is not None:
        content = _response_value(message, "content")
        text = _extract_litellm_content_text(content)
        if text:
            return text
    for key in ("text", "content", "output_text"):
        text = _extract_litellm_content_text(_response_value(choice, key))
        if text:
            return text
    return ""


def _extract_litellm_content_text(content: object) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, Mapping):
        return _extract_litellm_content_item_text(content)
    if isinstance(content, Sequence) and not isinstance(content, str | bytes | bytearray):
        parts = [_extract_litellm_content_item_text(item) for item in content]
        return "\n".join(part for part in parts if part).strip()
    if isinstance(content, int | float | bool):
        return str(content).strip()
    return _extract_litellm_content_item_text(content)


def _extract_litellm_content_item_text(item: object) -> str:
    if isinstance(item, str):
        return item.strip()
    item_type = str(_response_value(item, "type") or "").strip().casefold()
    if item_type and item_type not in {"text", "output_text", "refusal"}:
        return ""
    for key in ("text", "content", "output_text", "refusal", "value"):
        value = _response_value(item, key)
        if value is item:
            continue
        text = _extract_litellm_content_text(value)
        if text:
            return text
    return ""


def _extract_usage(response: object) -> dict[str, Any]:
    usage = _response_value(response, "usage")
    if usage is None:
        return {}
    if isinstance(usage, Mapping):
        return dict(usage)
    model_dump = _response_value(usage, "model_dump")
    if callable(model_dump):
        try:
            payload = model_dump()
        except Exception:
            payload = None
        if isinstance(payload, dict):
            return payload
    result: dict[str, Any] = {}
    for key in (
        "prompt_tokens",
        "completion_tokens",
        "input_tokens",
        "output_tokens",
        "input_token_count",
        "output_token_count",
        "total_input_tokens",
        "total_output_tokens",
        "total_token_count",
        "total_tokens",
        "cached_tokens",
        "total_cached_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
        "reasoning_tokens",
        "prompt_tokens_details",
        "completion_tokens_details",
        "input_tokens_details",
        "output_tokens_details",
    ):
        value = _response_value(usage, key)
        if value is not None:
            result[key] = value
    return result


def _extract_input_tokens(usage: Mapping[str, Any]) -> int | None:
    for key in ("prompt_tokens", "input_tokens", "input_token_count", "total_input_tokens"):
        value = usage.get(key)
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            continue
        if parsed >= 0:
            return parsed
    return None


def _add_litellm_response_cost(usage: dict[str, Any], response: object) -> None:
    cost = _litellm_response_cost(response)
    if cost is not None:
        usage.setdefault("response_cost", cost)


def _litellm_response_cost(response: object) -> object | None:
    hidden = _response_value(response, "_hidden_params")
    value = _response_value(hidden, "response_cost") if hidden is not None else None
    if value is None:
        value = _response_value(response, "response_cost")
    return value


def _quota_owner_provider(*, provider: str, model: str) -> str:
    if _model_uses_google_gemini(provider=provider, model=model):
        return "google_gemini_paid" if provider_is_paid_google_gemini(provider) else "google_gemini"
    return provider


def _safe_litellm_api_base(value: object) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        split = urlsplit(text)
        port_value = split.port
    except ValueError:
        return _redact_url_credentials(text)[:160]
    if not split.scheme or not split.netloc:
        return _redact_url_credentials(text)[:160]
    host = split.hostname or ""
    port = f":{port_value}" if port_value is not None else ""
    path = split.path.rstrip("/")
    return f"{split.scheme}://{host}{port}{path}"[:160]


def _compact_usage_for_log(usage: Mapping[str, Any]) -> dict[str, Any]:
    keys = (
        "input_tokens",
        "prompt_tokens",
        "input_token_count",
        "output_tokens",
        "completion_tokens",
        "output_token_count",
        "total_input_tokens",
        "total_output_tokens",
        "total_token_count",
        "total_tokens",
        "cached_tokens",
        "total_cached_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
        "reasoning_tokens",
        "response_cost",
    )
    return {key: usage[key] for key in keys if key in usage}


def _resolve_litellm_gemini_free_tier_limits(
    *,
    provider: str,
    model: str,
    fallback_models: tuple[str, ...] = (),
    explicit_limits: GeminiFreeTierLimits | None,
) -> GeminiFreeTierLimits:
    if provider_is_paid_google_gemini(provider):
        return GeminiFreeTierLimits(enabled=False, requests_per_minute=None, input_tokens_per_minute=None, requests_per_day=None)
    if _model_uses_google_gemini(provider=provider, model=model):
        return explicit_limits or resolve_gemini_free_tier_limits(provider=provider, model=model)
    fallback_model = next(
        (candidate for candidate in fallback_models if _model_uses_google_gemini(provider=provider, model=candidate)),
        "",
    )
    if fallback_model:
        return explicit_limits or resolve_gemini_free_tier_limits(provider=provider, model=fallback_model)
    return GeminiFreeTierLimits(enabled=False, requests_per_minute=None, input_tokens_per_minute=None, requests_per_day=None)


def _model_uses_google_gemini(*, provider: str, model: str) -> bool:
    if _has_explicit_litellm_model_prefix(model):
        return route_uses_google_gemini(provider="", model=model)
    return route_uses_google_gemini(provider=provider, model=model)


def _model_uses_gemini_api(*, provider: str, model: str) -> bool:
    if _has_explicit_litellm_model_prefix(model):
        return route_uses_gemini_api(provider="", model=model)
    return route_uses_gemini_api(provider=provider, model=model)


def _has_explicit_litellm_model_prefix(model: str) -> bool:
    return str(model or "").strip().casefold().startswith(KNOWN_LITELLM_MODEL_PREFIXES)


def _response_value(response: object, key: str) -> object:
    try:
        return response[key]  # type: ignore[index]
    except Exception:
        pass
    try:
        return getattr(response, key, None)
    except Exception:
        return None


__all__ = [
    "LITELLM_PROVIDER_ALIASES",
    "LiteLLMSettings",
    "LiteLLMTextClient",
    "normalize_llm_provider",
    "parse_fallback_models",
]
