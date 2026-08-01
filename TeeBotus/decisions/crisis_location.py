from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from pydantic import ValidationError

from TeeBotus.ai_structures.schemas import CrisisLocationDecision
from TeeBotus.decisions.parsing import coerce_decision_payload

ModelRunner = Callable[[str, type[Any]], Any]
MAX_CRISIS_LOCATION_CONTEXT_CHARS = 4096
MIN_CRISIS_LOCATION_CONFIDENCE = 0.8


def decide_crisis_location_context(
    text: str,
    *,
    reply_to_text: str | None = None,
    model_runner: ModelRunner | None = None,
) -> CrisisLocationDecision:
    if model_runner is None:
        return _fallback("No crisis-location decision runner available")
    current = str(text or "")[:MAX_CRISIS_LOCATION_CONTEXT_CHARS].strip()
    reply = str(reply_to_text or "")[:MAX_CRISIS_LOCATION_CONTEXT_CHARS].strip()
    try:
        payload = model_runner(_crisis_location_prompt(current, reply), CrisisLocationDecision)
        decision = coerce_decision_payload(payload, CrisisLocationDecision)
    except (TypeError, ValueError, ValidationError, json.JSONDecodeError):
        return _fallback("Structured crisis-location decision unavailable")
    if decision.confidence < MIN_CRISIS_LOCATION_CONFIDENCE:
        return decision.model_copy(update={"context": "unclear", "source": "model"})
    return decision.model_copy(update={"source": "model"})


def _crisis_location_prompt(text: str, reply_to_text: str) -> str:
    return (
        "Classify only whether the supplied conversation context indicates that a location was shared "
        "during an acute exceptional or crisis situation. Use context=crisis only for immediate danger, "
        "acute disorientation, inability to stay safe, urgent need for in-person help, or an explicit "
        "emergency-location request. Use context=ordinary for routine travel, meetings, weather, residence, "
        "or casual location sharing. Use context=unclear when context is missing or ambiguous. Do not choose "
        "a recipient, action, emergency service, or infer facts not stated.\n\n"
        f"Current message:\n{text or '[empty]'}\n\n"
        f"Replied-to message:\n{reply_to_text or '[none]'}"
    )


def _fallback(reason: str) -> CrisisLocationDecision:
    return CrisisLocationDecision(
        context="unclear",
        confidence=0.0,
        reason_short=reason,
        source="fallback",
    )


__all__ = [
    "CrisisLocationDecision",
    "MAX_CRISIS_LOCATION_CONTEXT_CHARS",
    "MIN_CRISIS_LOCATION_CONFIDENCE",
    "decide_crisis_location_context",
]
