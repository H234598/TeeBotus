from __future__ import annotations

from collections.abc import Callable
from typing import Any

from TeeBotus.ai_structures.decisions import bounded_intent_text, decide_intent, normalize_model_intent_decision
from TeeBotus.ai_structures.schemas import MessageDecision
from TeeBotus.decisions.parsing import coerce_decision_payload

ModelRunner = Callable[[str, type[Any]], Any]


def decide_message(
    text: str,
    *,
    reply_to_text: str = "",
    has_location: bool = False,
    now_iso: str = "",
    model_runner: ModelRunner | None = None,
) -> MessageDecision:
    value = str(text or "").strip()
    if not value or value.startswith("/") or model_runner is None:
        return _fallback(value)
    try:
        payload = model_runner(
            _message_prompt(
                value,
                reply_to_text=reply_to_text,
                has_location=has_location,
                now_iso=now_iso,
            ),
            MessageDecision,
        )
        decision = parse_message_decision(payload)
    except Exception:  # noqa: BLE001 - one optional preflight must preserve deterministic fallbacks.
        return _fallback(value)
    normalized_payload = decision.model_dump(mode="python")
    normalized_payload["intent"] = normalize_model_intent_decision(decision.intent, source_text=value).model_dump(mode="python")
    return parse_message_decision(normalized_payload)


def parse_message_decision(payload: object) -> MessageDecision:
    return coerce_decision_payload(payload, MessageDecision)


def _fallback(text: str) -> MessageDecision:
    return MessageDecision(intent=decide_intent(text))


def _message_prompt(text: str, *, reply_to_text: str, has_location: bool, now_iso: str) -> str:
    return (
        "Classify one TeeBotus user message once. Return only JSON for MessageDecision. "
        "intent selects exactly one semantic destination. Never select account, register, login, or memory_reset; "
        "authentication and exact commands are handled outside this model. "
        "Set reminder only for an explicit request for a later notification, using now_iso for relative time and an explicit UTC offset. "
        "Set youtube_options only for explicit live-output or post-transcription LLM preferences on a YouTube transcript request. "
        "Set bibliothekar only for a request to search stored books, documents, sources, citations, or library knowledge. "
        "Set intent=source_harvest only for an explicit request to find and store new external sources. "
        "Set intent=tool_request and tool only for an explicit read-only tool request. tool.name must be bibliothekar.search, "
        "memory.search, or none; put the requested search subject in tool.query and never invent another tool name. "
        "Set executive only for an explicit current public law-enforcement or executive-authority occupation. "
        "Set crisis_location only when has_location is true; classify crisis only for immediate danger or urgent in-person help. "
        "Set memory only for a stable user fact, preference, habit, project, relationship, therapy goal, coping strategy, or clinical signal; "
        "highly sensitive facts use sensitivity=high. Omit unrelated optional facets. Do not invent facts or entities.\n\n"
        f"now_iso: {str(now_iso or '').strip() or '[unknown]'}\n"
        f"has_location: {'true' if has_location else 'false'}\n"
        f"reply_to_text:\n{bounded_intent_text(reply_to_text) or '[none]'}\n\n"
        f"message:\n{bounded_intent_text(text)}"
    )


__all__ = ["MessageDecision", "ModelRunner", "decide_message", "parse_message_decision"]
