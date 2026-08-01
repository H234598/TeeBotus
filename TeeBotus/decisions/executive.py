from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from pydantic import ValidationError

from TeeBotus.ai_structures.schemas import ExecutiveOccupationDecision
from TeeBotus.decisions.parsing import coerce_decision_payload

ModelRunner = Callable[[str, type[Any]], Any]
MAX_EXECUTIVE_CANDIDATE_CHARS = 4096
MAX_EXECUTIVE_CANDIDATE_TOKENS = 256
_EXECUTIVE_TOPIC_PREFIXES = (
    "exekutiv",
    "justizvollzug",
    "kommissar",
    "kriminalbeam",
    "police",
    "poliz",
    "strafvollzug",
    "vollzugsbeam",
    "zoll",
)


def is_executive_occupation_candidate(text: str) -> bool:
    value = str(text or "")[:MAX_EXECUTIVE_CANDIDATE_CHARS].strip().casefold()
    if not value or value.startswith("/"):
        return False
    for token in _bounded_tokens(value):
        if token.startswith(_EXECUTIVE_TOPIC_PREFIXES):
            return True
    return False


def decide_executive_occupation(
    text: str,
    *,
    model_runner: ModelRunner | None = None,
) -> ExecutiveOccupationDecision:
    value = str(text or "")[:MAX_EXECUTIVE_CANDIDATE_CHARS].strip()
    if not value or model_runner is None:
        return _fallback("No executive occupation decision runner available")
    try:
        payload = model_runner(_executive_occupation_prompt(value), ExecutiveOccupationDecision)
        decision = coerce_decision_payload(payload, ExecutiveOccupationDecision)
    except (TypeError, ValueError, ValidationError, json.JSONDecodeError):
        return _fallback("Structured executive occupation decision unavailable")
    if not decision.is_executive or decision.confidence < 0.85:
        return decision.model_copy(update={"is_executive": False, "occupation": "", "source": "model"})
    return decision.model_copy(update={"source": "model"})


def _bounded_tokens(value: str) -> tuple[str, ...]:
    tokens: list[str] = []
    current: list[str] = []
    for character in value:
        if character.isalnum():
            current.append(character)
            continue
        if current:
            tokens.append("".join(current))
            current.clear()
            if len(tokens) >= MAX_EXECUTIVE_CANDIDATE_TOKENS:
                return tuple(tokens)
    if current and len(tokens) < MAX_EXECUTIVE_CANDIDATE_TOKENS:
        tokens.append("".join(current))
    return tuple(tokens)


def _executive_occupation_prompt(text: str) -> str:
    return (
        "Classify whether the author explicitly states that they currently work as a member "
        "of a public executive or law-enforcement authority. True includes current police, "
        "customs enforcement, or prison-service employment. False includes general discussion, "
        "another person's job, former or planned work, hypotheticals, fiction, and private security. "
        "Do not infer or invent an occupation. Copy only an occupation stated in the text.\n\n"
        f"User text:\n{text}"
    )


def _fallback(reason: str) -> ExecutiveOccupationDecision:
    return ExecutiveOccupationDecision(
        is_executive=False,
        occupation="",
        confidence=0.0,
        reason_short=reason,
        source="fallback",
    )


__all__ = [
    "ExecutiveOccupationDecision",
    "MAX_EXECUTIVE_CANDIDATE_CHARS",
    "decide_executive_occupation",
    "is_executive_occupation_candidate",
]
