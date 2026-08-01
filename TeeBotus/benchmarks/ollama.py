from __future__ import annotations

import json
import math
import time
import urllib.error
import urllib.request
from typing import Any

from TeeBotus.benchmarks.core import BenchmarkResult, result
from TeeBotus.runtime.ollama_health import (
    DEFAULT_OLLAMA_BASE_URL,
    _normalize_ollama_base_url,
    _safe_ollama_target,
    _unsafe_ollama_base_url_reason,
)

DEFAULT_ELECTRICITY_EUR_PER_KWH = 0.24
DEFAULT_FIXED_EUR_PER_HOUR = 0.20
MAX_OLLAMA_RESPONSE_BYTES = 1_048_576
OLLAMA_BENCHMARK_PROMPT = (
    "Erzeuge eine zusammenhaengende neutrale Testpassage. "
    "Nutze etwa 128 Ausgabetoken und keine Aufzaehlung."
)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN201
        raise urllib.error.HTTPError(req.full_url, code, "Ollama redirects are disabled", headers, fp)


_OLLAMA_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def calculate_ollama_costs(
    *,
    tokens_per_hour: float,
    power_watts: float,
    electricity_eur_per_kwh: float = DEFAULT_ELECTRICITY_EUR_PER_KWH,
    fixed_eur_per_hour: float = DEFAULT_FIXED_EUR_PER_HOUR,
) -> dict[str, float]:
    token_rate = _finite_float(tokens_per_hour, name="tokens_per_hour", positive=True)
    power = _finite_float(power_watts, name="power_watts", positive=True)
    electricity = _finite_float(electricity_eur_per_kwh, name="electricity_eur_per_kwh", nonnegative=True)
    fixed = _finite_float(fixed_eur_per_hour, name="fixed_eur_per_hour", nonnegative=True)
    hourly_cost = (power / 1_000.0) * electricity + fixed
    return {
        "hourly_cost_eur": hourly_cost,
        "cost_per_million_output_tokens_eur": hourly_cost / (token_rate / 1_000_000.0),
    }


def safe_ollama_target(base_url: str) -> str:
    return _safe_ollama_target(base_url)


def benchmark_ollama_live(
    *,
    model: str,
    power_watts: float,
    base_url: str = DEFAULT_OLLAMA_BASE_URL,
    electricity_eur_per_kwh: float = DEFAULT_ELECTRICITY_EUR_PER_KWH,
    fixed_eur_per_hour: float = DEFAULT_FIXED_EUR_PER_HOUR,
    timeout_seconds: float = 120.0,
) -> BenchmarkResult:
    model_name = str(model or "").strip()
    config_error = _configuration_error(
        model=model_name,
        power_watts=power_watts,
        base_url=base_url,
        electricity_eur_per_kwh=electricity_eur_per_kwh,
        fixed_eur_per_hour=fixed_eur_per_hour,
        timeout_seconds=timeout_seconds,
    )
    if config_error:
        return _skipped_result(config_error, model=model_name)

    normalized_url = _normalize_ollama_base_url(base_url)
    request_payload = {
        "model": model_name,
        "options": {"num_predict": 128, "temperature": 0},
        "prompt": OLLAMA_BENCHMARK_PROMPT,
        "stream": False,
    }
    request_bytes = json.dumps(request_payload, ensure_ascii=True, sort_keys=True).encode("utf-8")
    request = urllib.request.Request(
        f"{normalized_url}/api/generate",
        data=request_bytes,
        headers={"Content-Type": "application/json", "User-Agent": "TeeBotus/1 benchmark"},
        method="POST",
    )
    started = time.perf_counter()
    try:
        with _open_ollama_request(request, timeout_seconds=float(timeout_seconds)) as response:
            response_bytes = response.read(MAX_OLLAMA_RESPONSE_BYTES + 1)
        if len(response_bytes) > MAX_OLLAMA_RESPONSE_BYTES:
            return _failed_result(
                total_ms=(time.perf_counter() - started) * 1000.0,
                reason=f"Ollama response exceeds {MAX_OLLAMA_RESPONSE_BYTES} bytes",
                model=model_name,
                payload_bytes=len(response_bytes),
            )
        payload = json.loads(response_bytes.decode("utf-8"))
    except (OSError, TimeoutError, urllib.error.HTTPError, urllib.error.URLError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return _failed_result(
            total_ms=(time.perf_counter() - started) * 1000.0,
            reason=f"Ollama request failed: {type(exc).__name__}: {exc}",
            model=model_name,
        )

    total_ms = (time.perf_counter() - started) * 1000.0
    if not isinstance(payload, dict):
        return _failed_result(total_ms=total_ms, reason="Ollama response must be an object", model=model_name)
    output_tokens = payload.get("eval_count")
    eval_duration_ns = payload.get("eval_duration")
    if not _positive_number(output_tokens) or not _positive_number(eval_duration_ns):
        return _failed_result(
            total_ms=total_ms,
            reason="Ollama response requires positive eval_count and eval_duration",
            model=model_name,
            payload_bytes=len(response_bytes),
        )

    tokens_per_second = float(output_tokens) / (float(eval_duration_ns) / 1_000_000_000.0)
    tokens_per_hour = tokens_per_second * 3_600.0
    costs = calculate_ollama_costs(
        tokens_per_hour=tokens_per_hour,
        power_watts=power_watts,
        electricity_eur_per_kwh=electricity_eur_per_kwh,
        fixed_eur_per_hour=fixed_eur_per_hour,
    )
    return result(
        name="ollama_generation_live",
        category="ollama",
        iterations=1,
        total_ms=total_ms,
        ok=True,
        payload_bytes=len(response_bytes),
        note="explicit_local_ollama_generation_cost",
        mode="live_ollama",
        details={
            "model": model_name,
            "base_url": normalized_url,
            "output_tokens": int(output_tokens),
            "eval_duration_ns": int(eval_duration_ns),
            "tokens_per_second": tokens_per_second,
            "tokens_per_hour": tokens_per_hour,
            "power_watts": float(power_watts),
            "power_source": "manual_input",
            "electricity_eur_per_kwh": float(electricity_eur_per_kwh),
            "fixed_eur_per_hour": float(fixed_eur_per_hour),
            **costs,
            "network_calls": 1,
            "provider_calls": 1,
            "remote_calls": 0,
            "llm_calls": 1,
        },
    )


def _configuration_error(
    *,
    model: str,
    power_watts: object,
    base_url: str,
    electricity_eur_per_kwh: object,
    fixed_eur_per_hour: object,
    timeout_seconds: object,
) -> str:
    if not model:
        return "Ollama model is required"
    for value, name, positive in (
        (power_watts, "power_watts", True),
        (electricity_eur_per_kwh, "electricity_eur_per_kwh", False),
        (fixed_eur_per_hour, "fixed_eur_per_hour", False),
        (timeout_seconds, "timeout_seconds", True),
    ):
        try:
            _finite_float(value, name=name, positive=positive, nonnegative=not positive)
        except ValueError as exc:
            return f"Ollama {exc}"
    return _unsafe_ollama_base_url_reason(base_url)


def _open_ollama_request(request: urllib.request.Request, *, timeout_seconds: float):
    return _OLLAMA_OPENER.open(request, timeout=timeout_seconds)


def _finite_float(value: object, *, name: str, positive: bool = False, nonnegative: bool = False) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be numeric")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be numeric") from exc
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    if positive and number <= 0:
        raise ValueError(f"{name} must be > 0")
    if nonnegative and number < 0:
        raise ValueError(f"{name} must be >= 0")
    return number


def _positive_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value)) and value > 0


def _skipped_result(reason: str, *, model: str) -> BenchmarkResult:
    return result(
        name="ollama_generation_live",
        category="ollama",
        iterations=0,
        total_ms=0.0,
        ok=False,
        skipped=True,
        reason=reason,
        note="explicit_local_ollama_generation_cost",
        mode="live_ollama",
        details={"model": model},
    )


def _failed_result(
    *,
    total_ms: float,
    reason: str,
    model: str,
    payload_bytes: int = 0,
) -> BenchmarkResult:
    return result(
        name="ollama_generation_live",
        category="ollama",
        iterations=1,
        total_ms=total_ms,
        ok=False,
        errors=1,
        payload_bytes=payload_bytes,
        reason=reason,
        note="explicit_local_ollama_generation_cost",
        mode="live_ollama",
        details={
            "model": model,
            "network_calls": 1,
            "provider_calls": 1,
            "remote_calls": 0,
            "llm_calls": 1,
        },
    )


__all__ = [
    "DEFAULT_OLLAMA_BASE_URL",
    "DEFAULT_ELECTRICITY_EUR_PER_KWH",
    "DEFAULT_FIXED_EUR_PER_HOUR",
    "MAX_OLLAMA_RESPONSE_BYTES",
    "OLLAMA_BENCHMARK_PROMPT",
    "benchmark_ollama_live",
    "calculate_ollama_costs",
    "safe_ollama_target",
]
