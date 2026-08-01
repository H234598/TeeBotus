from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, Mapping

from TeeBotus.runtime.accounts import AccountStore
from TeeBotus.runtime.local_recommendation_research import (
    SalonResearchResult,
    salon_research_result_from_cache,
    salon_research_result_payload,
)


MASSAGE_INTEREST_INTERACTION = "massage_interest"
MASSAGE_INTEREST_COMMANDS: dict[str, Literal["yes", "no", "later"]] = {
    "/massage_interest_yes": "yes",
    "/massage_interest_no": "no",
    "/massage_interest_later": "later",
}
MASSAGE_INTEREST_SNOOZE = timedelta(days=30)
SALON_RESEARCH_CACHE_TTL = timedelta(days=7)
_ACTIVE_OUTBOX_STATUSES = frozenset({"queued", "review_pending", "dispatching", "sent"})


@dataclass(frozen=True)
class MassageInterestContext:
    city: str
    interest: Literal["unknown", "yes", "no", "later"]
    updated_at: datetime | None = None
    next_prompt_at: datetime | None = None
    memory_id: str = ""


@dataclass(frozen=True)
class MassagePromptEligibility:
    allowed: bool
    reason: str
    context: MassageInterestContext


def massage_interest_context(
    account_store: AccountStore,
    account_id: str,
    *,
    now: datetime | None = None,
) -> MassageInterestContext:
    del now
    state = account_store.read_agent_state(account_id)
    return _massage_interest_context_from_state(state)


def _massage_interest_context_from_state(state: Mapping[str, Any]) -> MassageInterestContext:
    weather = state.get("weather_context")
    city = _bounded_text(weather.get("city") if isinstance(weather, Mapping) else "", 80)
    recommendations = state.get("local_recommendations")
    massage = recommendations.get("massage") if isinstance(recommendations, Mapping) else None
    if not isinstance(massage, Mapping):
        massage = {}
    interest = str(massage.get("interest") or "unknown").strip().casefold()
    if interest not in {"yes", "no", "later"}:
        interest = "unknown"
    return MassageInterestContext(
        city=city,
        interest=interest,  # type: ignore[arg-type]
        updated_at=_parse_datetime(massage.get("updated_at")),
        next_prompt_at=_parse_datetime(massage.get("next_prompt_at")),
        memory_id=_bounded_text(massage.get("memory_id"), 160),
    )


def massage_interest_prompt_eligibility(
    account_store: AccountStore,
    account_id: str,
    *,
    now: datetime | None = None,
) -> MassagePromptEligibility:
    resolved_now = _utc_now(now)
    state = account_store.read_agent_state(account_id)
    context = _massage_interest_context_from_state(state)
    if not context.city:
        return MassagePromptEligibility(False, "missing_residence", context)
    if context.interest in {"yes", "no"}:
        return MassagePromptEligibility(False, "interest_known", context)
    if context.interest == "later" and context.next_prompt_at and context.next_prompt_at > resolved_now:
        return MassagePromptEligibility(False, "snoozed", context)
    proactive = state.get("proactive")
    if not isinstance(proactive, Mapping) or proactive.get("enabled") is not True:
        return MassagePromptEligibility(False, "proactive_disabled", context)
    if proactive.get("paused") is True:
        return MassagePromptEligibility(False, "proactive_paused", context)
    consent = state.get("consent")
    categories = consent.get("categories") if isinstance(consent, Mapping) else None
    if not isinstance(categories, list) or "tip" not in {
        str(category or "").strip().casefold() for category in categories
    }:
        return MassagePromptEligibility(False, "tip_not_consented", context)
    for item in account_store.read_proactive_outbox(account_id):
        if not isinstance(item, Mapping):
            continue
        if str(item.get("interaction") or "").strip() != MASSAGE_INTEREST_INTERACTION:
            continue
        if str(item.get("status") or "queued").strip().casefold() in _ACTIVE_OUTBOX_STATUSES:
            return MassagePromptEligibility(False, "prompt_already_exists", context)
    return MassagePromptEligibility(True, "eligible", context)


def record_massage_interest(
    account_store: AccountStore,
    account_id: str,
    *,
    choice: str,
    source: Mapping[str, Any],
    now: datetime | None = None,
) -> MassageInterestContext:
    normalized_choice = str(choice or "").strip().casefold()
    if normalized_choice not in {"yes", "no", "later"}:
        raise ValueError("unsupported massage interest choice")
    resolved_now = _utc_now(now)
    timestamp = resolved_now.isoformat(timespec="seconds")
    with account_store.account_memory_lock(account_id):
        previous_state = account_store.read_agent_state(account_id)
        previous_context = _massage_interest_context_from_state(previous_state)
        if previous_context.interest == normalized_choice and normalized_choice in {"yes", "no"}:
            return previous_context
        stores_preference = normalized_choice in {"yes", "no"}
        previous_rows = account_store.read_memory_entries(account_id) if stores_preference else []
        previous_index = deepcopy(account_store.read_memory_index(account_id)) if stores_preference else {}

        state = dict(previous_state)
        recommendations = _mapping_copy(state.get("local_recommendations"))
        massage = _mapping_copy(recommendations.get("massage"))
        massage.update(
            {
                "interest": normalized_choice,
                "updated_at": timestamp,
                "next_prompt_at": (
                    (resolved_now + MASSAGE_INTEREST_SNOOZE).isoformat(timespec="seconds")
                    if normalized_choice == "later"
                    else ""
                ),
            }
        )
        recommendations["massage"] = massage
        state["local_recommendations"] = recommendations
        memory_id = ""
        try:
            account_store.write_agent_state(account_id, state)
            if stores_preference:
                payload = {
                    "kind": "preference",
                    "memory_type": "semantic",
                    "user_text": (
                        "User mag Massagen."
                        if normalized_choice == "yes"
                        else "User moechte keine Massagesalon-Empfehlungen."
                    ),
                    "bot_text": "Explizite Auswahl im Massagen-Interessenflow.",
                    "importance": 3,
                    "valid_from": timestamp,
                    "source": _memory_source(source),
                    "provenance": {
                        "feature": "local_recommendations",
                        "interaction": MASSAGE_INTEREST_INTERACTION,
                        "choice": normalized_choice,
                    },
                }
                if previous_context.memory_id:
                    payload["supersedes"] = [previous_context.memory_id]
                memory_id = account_store.append_structured_memory_entry(account_id, payload)
                massage["memory_id"] = memory_id
                account_store.write_agent_state(account_id, state)
        except Exception:
            rollback_errors: list[Exception] = []
            restores = [lambda: account_store.write_agent_state(account_id, previous_state)]
            if stores_preference:
                restores[:0] = [
                    lambda: account_store.write_memory_entries(account_id, previous_rows),
                    lambda: account_store.write_memory_index(account_id, previous_index),
                ]
            for restore in restores:
                try:
                    restore()
                except Exception as rollback_exc:  # noqa: BLE001 - attempt every rollback component.
                    rollback_errors.append(rollback_exc)
            if rollback_errors:
                raise RuntimeError("massage interest rollback failed") from rollback_errors[0]
            raise
    return MassageInterestContext(
        city=previous_context.city,
        interest=normalized_choice,  # type: ignore[arg-type]
        updated_at=resolved_now,
        next_prompt_at=resolved_now + MASSAGE_INTEREST_SNOOZE if normalized_choice == "later" else None,
        memory_id=memory_id,
    )


def massage_interest_choice_from_command(command: str) -> Literal["yes", "no", "later"] | None:
    return MASSAGE_INTEREST_COMMANDS.get(str(command or "").strip().casefold())


def read_cached_salon_research(
    account_store: AccountStore,
    account_id: str,
    *,
    city: str,
    now: datetime | None = None,
) -> SalonResearchResult | None:
    state = account_store.read_agent_state(account_id)
    recommendations = state.get("local_recommendations")
    massage = recommendations.get("massage") if isinstance(recommendations, Mapping) else None
    cache = massage.get("research_cache") if isinstance(massage, Mapping) else None
    return salon_research_result_from_cache(cache, city=city, now=now, max_age=SALON_RESEARCH_CACHE_TTL)


def write_cached_salon_research(
    account_store: AccountStore,
    account_id: str,
    result: SalonResearchResult,
) -> None:
    with account_store.account_memory_lock(account_id):
        state = account_store.read_agent_state(account_id)
        recommendations = _mapping_copy(state.get("local_recommendations"))
        massage = _mapping_copy(recommendations.get("massage"))
        massage["research_cache"] = salon_research_result_payload(result)
        recommendations["massage"] = massage
        state["local_recommendations"] = recommendations
        account_store.write_agent_state(account_id, state)


def _memory_source(source: Mapping[str, Any]) -> dict[str, Any]:
    allowed = ("event_id", "channel", "adapter_slot", "chat_id", "sender_id")
    return {field: source[field] for field in allowed if field in source}


def _parse_datetime(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _utc_now(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return value.astimezone(timezone.utc)


def _bounded_text(value: object, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def _mapping_copy(value: object) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


__all__ = [
    "MASSAGE_INTEREST_COMMANDS",
    "MASSAGE_INTEREST_INTERACTION",
    "MassageInterestContext",
    "MassagePromptEligibility",
    "massage_interest_choice_from_command",
    "massage_interest_context",
    "massage_interest_prompt_eligibility",
    "read_cached_salon_research",
    "record_massage_interest",
    "write_cached_salon_research",
]
