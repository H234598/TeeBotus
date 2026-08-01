from __future__ import annotations

import json
import logging
import os
import re
import calendar
import uuid
from collections.abc import Iterable as IterableABC
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
from inspect import isawaitable
from typing import Any, Callable, Iterable, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import ValidationError

from TeeBotus.ai_structures.schemas import PROACTIVE_INTERACTION_NAMES
from TeeBotus.decisions.proactive import parse_proactive_tool_call_decision
from TeeBotus.core.registration import redact_registration_secrets
from TeeBotus.runtime.accounts import AccountStore, AccountStoreError, utc_now
from TeeBotus.runtime.action_buttons import MASSAGE_INTEREST_BUTTONS, NOTIFICATION_LOUDNESS_BUTTONS
from TeeBotus.runtime.actions import OutgoingAction, SendAttachment, SendText
from TeeBotus.runtime.activity_profile import contact_timing_decision
from TeeBotus.runtime.events import IncomingEvent
from TeeBotus.runtime.file_artifacts import generated_file_to_outbox_payload, normalize_generated_file
from TeeBotus.runtime.local_recommendations import MASSAGE_INTEREST_INTERACTION, massage_interest_prompt_eligibility
from TeeBotus.runtime.message_tracking import MessageTracker, SentMessageRef
from TeeBotus.runtime.notification_loudness import is_notification_loudness_outbox_item, notification_loudness_outbox_item_is_active
from TeeBotus.runtime.timezone import configured_timezone, local_now, to_local

LOGGER = logging.getLogger("TeeBotus.runtime.proactive_agent")

PROACTIVE_COMMANDS = {"/proactive", "/agent", "/proaktiv"}
PROACTIVE_ALLOWED_CATEGORIES = frozenset({"reminder", "task", "tip", "test", "image", "analysis", "reflection"})
PROACTIVE_DEFAULT_CATEGORIES = ("reminder", "task", "tip")
PROACTIVE_REVIEW_STATUSES = frozenset({"review_pending"})
PROACTIVE_IN_FLIGHT_STATUSES = frozenset({"dispatching"})
PROACTIVE_TERMINAL_STATUSES = frozenset({"sent", "skipped", "failed", "cancelled", "expired"})
PROACTIVE_OUTBOX_STATUSES = frozenset({"queued", *PROACTIVE_REVIEW_STATUSES, *PROACTIVE_IN_FLIGHT_STATUSES, *PROACTIVE_TERMINAL_STATUSES})
PROACTIVE_STATUS_TRANSITIONS = {
    "queued": frozenset({"dispatching", "sent", "skipped", "failed", "cancelled", "expired"}),
    "dispatching": frozenset({"queued", "sent", "failed", "cancelled"}),
}
PROACTIVE_STATUS_HISTORY_TRANSITIONS = {
    "queued": frozenset({"queued", "dispatching", "sent", "skipped", "failed", "cancelled", "expired"}),
    "review_pending": frozenset({"queued", "cancelled"}),
    "dispatching": frozenset({"queued", "sent", "failed", "cancelled"}),
    "sent": frozenset({"queued"}),
}
PROACTIVE_INSTANCE_LIST_ENV = "TEEBOTUS_PROACTIVE_AGENT_INSTANCES"
PROACTIVE_INSTANCE_FLAG_PREFIX = "TEEBOTUS_PROACTIVE_AGENT_"
PROACTIVE_RISK_BLOCK_CATEGORIES = frozenset({"analysis", "reflection", "test", "image"})
PROACTIVE_RISK_MEMORY_KINDS = frozenset(
    {
        "risk_signal",
        "suicidal_ideation",
        "self_harm_signal",
        "violence_risk_signal",
        "neglect_risk_signal",
        "means_access",
    }
)
PROACTIVE_RISK_BLOCK_GATES = frozenset({"blocked", "crisis", "red", "acute", "unsafe"})
PROACTIVE_RISK_REVIEW_GATES = frozenset({"needs_review", "review", "human_review"})
PROACTIVE_RISK_GATES = frozenset({"none", *PROACTIVE_RISK_BLOCK_GATES, *PROACTIVE_RISK_REVIEW_GATES})
PROACTIVE_RISK_LOOKBACK_DAYS = 30
# Policy blocks caused by current timing/state must leave queued work visible
# until a later dispatch cycle can retry it.
PROACTIVE_TRANSIENT_POLICY_REASONS = frozenset(
    {
        "proactive_paused",
        "outside_allowed_hours",
        "daily_limit_reached",
        "min_interval_not_elapsed",
        "outside_adaptive_contact_window",
        "activity_profile_insufficient",
        "no_private_route",
        "route_check_unavailable",
        "notification_loudness_state_unavailable",
    }
)
# A worker crash after claiming an item must not turn the reminder into a
# permanently invisible `dispatching` row.  Recovery is deliberately delayed
# so a slow sender is not reclaimed while it is still active.
PROACTIVE_DISPATCH_LEASE_MINUTES = 30
PROACTIVE_DISPATCH_MAX_ATTEMPTS = 3
PROACTIVE_DISPATCH_RETRY_BACKOFF_SECONDS = 60
PROACTIVE_UNSAFE_TEXT_PATTERNS = (
    re.compile(r"\bdu\s+(?:hast|leidest\s+an)\s+(?:eine[rmn]?\s+)?(?:depression|angststoerung|ptbs|borderline|bipolare\s+stoerung)\b"),
    re.compile(r"\b(?:ich\s+)?diagnostiziere\b"),
    re.compile(r"\b(?:du\s+bist|das\s+ist)\s+(?:krank|pathologisch|psychotisch|manisch|suizidal)\b"),
    re.compile(r"\bdu\s+musst\s+(?:sofort|jetzt|unbedingt)\b"),
    re.compile(r"\b(?:wenn\s+du\s+das\s+nicht\s+(?:sofort|jetzt)\s+tust|sonst\s+(?:wird|passiert))\b"),
    re.compile(r"\b(?:akute|lebensgefahr|notfall)\b.{0,80}\b(?:du\s+musst|sofort|jetzt)\b"),
    re.compile(r"\bdu\s+(?:erinnerst\s+dich|weisst|weißt)\s+(?:nur\s+)?(?:noch\s+)?nicht\b"),
    re.compile(r"\bdu\s+hast\s+(?:das|es|etwas)(?:\s+(?:bestimmt|sicher|offensichtlich))?\s+verdraengt\b"),
    re.compile(r"\b(?:bestimmt|sicher|offensichtlich)\s+(?:ist|war)\s+dir\s+damals\b"),
    re.compile(r"\b(?:deine\s+)?(?:verdraengte|verdrängte)\s+erinnerung(?:en)?\b"),
)
PROACTIVE_LLM_PLAN_SCHEMA_VERSION = 1
PROACTIVE_LLM_MAX_DECISIONS = 5
PROACTIVE_AGENT_TOOL_NAMES = frozenset(
    {
        "proactive_create_memory",
        "proactive_queue_message",
        "proactive_cancel_item",
        "proactive_snooze_item",
        "proactive_noop",
    }
)
PROACTIVE_LLM_MEMORY_KINDS = frozenset(
    {
        "reflection",
        "summary",
        "next_step",
        "homework",
        "treatment_plan",
        "assessment_note",
        "intervention_note",
        "response_note",
    }
)
PROACTIVE_PLANNER_MEMORY_KINDS = frozenset(
    {
        "therapy_goal",
        "treatment_goal",
        "coping_strategy",
        "homework",
        "task",
        "next_step",
        "treatment_plan",
    }
)
PROACTIVE_AUDIT_SECRET_KEY_RE = re.compile(
    r"(?:api[_-]?key|access[_-]?token|auth[_-]?token|bearer|password|secret|private[_-]?key|client[_-]?secret|authorization)",
    re.IGNORECASE,
)
PROACTIVE_AUDIT_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?P<key>[A-Za-z0-9_.-]*(?:api[_-]?key|access[_-]?token|auth[_-]?token|bearer|password|secret|private[_-]?key|client[_-]?secret|authorization)[A-Za-z0-9_.-]*)"
    r"(?P<separator>\s*[:=]\s*)(?P<value>[^\s,;)\]}]+)",
    re.IGNORECASE,
)
PROACTIVE_AUDIT_URL_CREDENTIAL_RE = re.compile(
    r"(?P<prefix>[a-z][a-z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@",
    re.IGNORECASE,
)
PROACTIVE_AUDIT_BEARER_RE = re.compile(
    r"\b(?P<scheme>Bearer|Basic|ApiKey|Token)\s+[A-Za-z0-9._~+/=-]+",
    re.IGNORECASE,
)
PROACTIVE_AUDIT_TELEGRAM_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:bot)?\d{8,12}:[A-Za-z0-9_-]{30,}(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)
PROACTIVE_AUDIT_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)",
    re.DOTALL,
)
PROACTIVE_AUDIT_SECRET_TOKEN_PATTERNS = (
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"), "sk-<REDACTED>"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9_-]{8,}\b"), "xox-<REDACTED>"),
    (re.compile(r"\bsyt_[A-Za-z0-9_=-]{8,}\b"), "syt_<REDACTED>"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{8,}\b"), "gh_<REDACTED>"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{12,}\b"), "github_pat_<REDACTED>"),
    (re.compile(r"\bglpat-[A-Za-z0-9_-]{8,}\b"), "glpat-<REDACTED>"),
    (re.compile(r"\bhf_[A-Za-z0-9]{8,}\b"), "hf_<REDACTED>"),
    (re.compile(r"\bgsk_[A-Za-z0-9]{8,}\b"), "gsk_<REDACTED>"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{16,}\b"), "AIza<REDACTED>"),
    (re.compile(r"\bya29\.[A-Za-z0-9._-]{16,}\b"), "ya29.<REDACTED>"),
    (re.compile(r"\b[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{20,}\b"), "<JWT_REDACTED>"),
)


@dataclass(frozen=True)
class ProactiveDecision:
    allowed: bool
    reason: str
    route: dict[str, Any] | None = None


@dataclass(frozen=True)
class ProactiveAgentHealth:
    account_id: str
    ok: bool
    errors: tuple[str, ...] = ()
    queued_count: int = 0
    review_pending_count: int = 0
    dispatching_count: int = 0


@dataclass(frozen=True)
class ProactiveDispatchResult:
    account_id: str
    item_id: str
    status: str
    reason: str
    channel: str = ""
    message_ref: str = ""
    dispatch_id: str = ""


@dataclass(frozen=True)
class ProactivePlanningResult:
    account_id: str
    created_memory_ids: tuple[str, ...] = ()
    queued_item_ids: tuple[str, ...] = ()
    skipped_reason: str = ""


@dataclass(frozen=True)
class ProactiveLLMPlanningResult:
    account_id: str
    created_memory_ids: tuple[str, ...] = ()
    queued_item_ids: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    audit_event_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "audit_event_ids",
            tuple(str(event_id).strip() for event_id in self.audit_event_ids if str(event_id).strip()),
        )


@dataclass(frozen=True)
class ProactiveAgentToolCall:
    name: str
    arguments: Mapping[str, Any]
    call_id: str = ""


ProactiveSender = Callable[[dict[str, Any], OutgoingAction, dict[str, Any]], Any]


def handle_proactive_command(event: IncomingEvent, account_store: AccountStore, account_id: str) -> tuple[SendText, ...] | None:
    parts = str(event.text or "").strip().split()
    if not parts or parts[0].casefold() not in PROACTIVE_COMMANDS:
        return None
    if str(event.chat_type or "").strip().casefold() != "private":
        return (SendText(event.chat_id, "Bitte privat.", track=False),)
    if not proactive_agent_instance_enabled(event.instance):
        return (
            SendText(
                event.chat_id,
                "Proaktive Unterstützung ist für diese Instanz nicht freigeschaltet.",
                track=False,
            ),
        )
    subcommand = parts[1].casefold() if len(parts) > 1 else "status"
    if subcommand in {"on", "enable", "an", "ein"}:
        state = enable_proactive_agent(account_store, account_id)
        categories = ", ".join(state["consent"]["categories"])
        return (
            SendText(
                event.chat_id,
                "Proaktive Unterstützung ist aktiviert.\n"
                f"Aktivierte Kategorien: {categories}\n"
                "Ich lege proaktive Nachrichten zuerst in eine interne Outbox und sende nur, wenn Policy und Route passen.",
                track=False,
            ),
        )
    if subcommand in {"off", "disable", "aus"}:
        disable_proactive_agent(account_store, account_id)
        return (SendText(event.chat_id, "Proaktive Unterstützung ist deaktiviert.", track=False),)
    if subcommand in {"pause", "pausieren"}:
        pause_proactive_agent(account_store, account_id)
        return (SendText(event.chat_id, "Proaktive Unterstützung ist pausiert.", track=False),)
    if subcommand in {"resume", "weiter", "fortsetzen"}:
        resume_proactive_agent(account_store, account_id)
        return (SendText(event.chat_id, "Proaktive Unterstützung ist wieder aktiv.", track=False),)
    if subcommand in {"category", "categories", "kategorie", "kategorien"}:
        return (SendText(event.chat_id, _handle_proactive_category_command(account_store, account_id, parts[2:]), track=False),)
    if subcommand in {"hours", "zeit", "zeiten", "window", "fenster"}:
        return (SendText(event.chat_id, _handle_proactive_hours_command(account_store, account_id, parts[2:]), track=False),)
    if subcommand in {"quiet", "ruhe", "ruhezeit"}:
        return (SendText(event.chat_id, _handle_proactive_quiet_command(account_store, account_id, parts[2:]), track=False),)
    if subcommand in {"interval", "abstand"}:
        return (SendText(event.chat_id, _handle_proactive_interval_command(account_store, account_id, parts[2:]), track=False),)
    if subcommand in {"status", "info"}:
        return (SendText(event.chat_id, proactive_status_text(account_store, account_id), track=False),)
    return (
        SendText(
            event.chat_id,
            "Nutzung: /proactive status, on, off, pause, resume, category on|off <name>, hours <start> <ende>, quiet <start> <ende>, interval <minuten>.",
            track=False,
        ),
    )


def enable_proactive_agent(account_store: AccountStore, account_id: str, *, categories: Iterable[str] = PROACTIVE_DEFAULT_CATEGORIES) -> dict[str, Any]:
    with account_store.account_memory_lock(account_id):
        state = _normalized_agent_state(account_store.read_agent_state(account_id))
        enabled_categories = [
            category
            for category in dict.fromkeys(str(value or "").strip().casefold() for value in categories)
            if category in PROACTIVE_ALLOWED_CATEGORIES
        ]
        if not enabled_categories:
            enabled_categories = list(PROACTIVE_DEFAULT_CATEGORIES)
        state["proactive"]["enabled"] = True
        state["proactive"]["paused"] = False
        state["proactive"]["updated_at"] = utc_now()
        state["consent"]["categories"] = enabled_categories
        state["consent"]["updated_at"] = state["proactive"]["updated_at"]
        account_store.write_agent_state(account_id, state)
        return state


def proactive_agent_instance_enabled(instance_name: str, env: Mapping[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    instance = str(instance_name or "").strip()
    if not instance:
        return False
    listed = _parse_csv(source.get(PROACTIVE_INSTANCE_LIST_ENV, ""))
    if "all" in listed or instance.casefold() in listed or _instance_env_token(instance).casefold() in listed:
        return True
    flag = source.get(f"{PROACTIVE_INSTANCE_FLAG_PREFIX}{_instance_env_token(instance)}")
    return str(flag or "").strip().casefold() in {"1", "true", "yes", "on", "enabled", "ja", "an"}


def disable_proactive_agent(account_store: AccountStore, account_id: str) -> dict[str, Any]:
    with account_store.account_memory_lock(account_id):
        state = _normalized_agent_state(account_store.read_agent_state(account_id))
        state["proactive"]["enabled"] = False
        state["proactive"]["paused"] = False
        state["proactive"]["updated_at"] = utc_now()
        account_store.write_agent_state(account_id, state)
        return state


def pause_proactive_agent(account_store: AccountStore, account_id: str) -> dict[str, Any]:
    with account_store.account_memory_lock(account_id):
        state = _normalized_agent_state(account_store.read_agent_state(account_id))
        state["proactive"]["paused"] = True
        state["proactive"]["updated_at"] = utc_now()
        account_store.write_agent_state(account_id, state)
        return state


def resume_proactive_agent(account_store: AccountStore, account_id: str) -> dict[str, Any]:
    with account_store.account_memory_lock(account_id):
        state = _normalized_agent_state(account_store.read_agent_state(account_id))
        if not state["consent"]["categories"]:
            state["consent"]["categories"] = list(PROACTIVE_DEFAULT_CATEGORIES)
            state["consent"]["updated_at"] = utc_now()
        state["proactive"]["enabled"] = True
        state["proactive"]["paused"] = False
        state["proactive"]["updated_at"] = utc_now()
        account_store.write_agent_state(account_id, state)
        return state


def set_proactive_categories(account_store: AccountStore, account_id: str, categories: Iterable[str]) -> dict[str, Any]:
    with account_store.account_memory_lock(account_id):
        state = _normalized_agent_state(account_store.read_agent_state(account_id))
        normalized = [
            category
            for category in dict.fromkeys(str(value or "").strip().casefold() for value in categories)
            if category in PROACTIVE_ALLOWED_CATEGORIES
        ]
        state["consent"]["categories"] = normalized
        state["consent"]["updated_at"] = utc_now()
        if not normalized:
            state["proactive"]["enabled"] = False
            state["proactive"]["paused"] = False
            state["proactive"]["updated_at"] = state["consent"]["updated_at"]
        account_store.write_agent_state(account_id, state)
        return state


def set_proactive_allowed_hours(account_store: AccountStore, account_id: str, start_hour: Any, end_hour: Any) -> dict[str, Any]:
    with account_store.account_memory_lock(account_id):
        state = _normalized_agent_state(account_store.read_agent_state(account_id))
        state["policy"]["allowed_hours"] = [_normalize_hour(start_hour, default=9), _normalize_hour(end_hour, default=20)]
        state["proactive"]["updated_at"] = utc_now()
        account_store.write_agent_state(account_id, state)
        return state


def set_proactive_min_interval_minutes(account_store: AccountStore, account_id: str, minutes: Any) -> dict[str, Any]:
    with account_store.account_memory_lock(account_id):
        state = _normalized_agent_state(account_store.read_agent_state(account_id))
        state["policy"]["min_minutes_between_messages"] = min(24 * 60, max(0, _normalize_int(minutes, default=0)))
        state["proactive"]["updated_at"] = utc_now()
        account_store.write_agent_state(account_id, state)
        return state


def proactive_status_text(account_store: AccountStore, account_id: str) -> str:
    state = _normalized_agent_state(account_store.read_agent_state(account_id))
    outbox = account_store.read_proactive_outbox(account_id)
    queued = sum(1 for item in outbox if isinstance(item, dict) and _proactive_item_status(item) == "queued")
    review_pending = sum(1 for item in outbox if isinstance(item, dict) and _proactive_item_status(item) == "review_pending")
    dispatching = sum(1 for item in outbox if isinstance(item, dict) and _proactive_item_status(item) == "dispatching")
    enabled = "ja" if state["proactive"]["enabled"] else "nein"
    paused = "ja" if state["proactive"]["paused"] else "nein"
    categories = ", ".join(state["consent"]["categories"]) or "keine"
    contact_line = _adaptive_contact_status_line(account_store, account_id)
    return "\n".join(
        [
            "Proaktive Unterstützung",
            f"- aktiviert: {enabled}",
            f"- pausiert: {paused}",
            f"- Kategorien: {categories}",
            f"- erlaubtes Zeitfenster: {state['policy']['allowed_hours'][0]}-{state['policy']['allowed_hours'][1]} Uhr",
            f"- Mindestabstand: {state['policy']['min_minutes_between_messages']} Minuten",
            contact_line,
            f"- queued_outbox_items: {queued}",
            f"- review_pending_items: {review_pending}",
            f"- dispatching_outbox_items: {dispatching}",
        ]
    )


def _adaptive_contact_status_line(account_store: AccountStore, account_id: str) -> str:
    decision = contact_timing_decision(account_store, account_id)
    profile = decision.profile
    if not profile.get("sufficient_data"):
        count = int(profile.get("observation_count") or 0) if isinstance(profile, Mapping) else 0
        return f"- adaptive Kontaktzeit: sammelt Daten ({count} Beobachtungen)"
    profiles = profile.get("profiles")
    if not isinstance(profiles, Mapping):
        return f"- adaptive Kontaktzeit: {decision.reason}"
    day_key = "weekend" if local_now().weekday() >= 5 else "weekday"
    day_profile = profiles.get(day_key)
    if not isinstance(day_profile, Mapping) or not day_profile.get("sufficient_data"):
        day_profile = profiles.get("all")
    if not isinstance(day_profile, Mapping):
        return f"- adaptive Kontaktzeit: {decision.reason}"
    recommended = [str(hour) for hour in day_profile.get("recommended_contact_hours", [])[:6]]
    if not recommended:
        return f"- adaptive Kontaktzeit: {decision.reason}"
    return f"- adaptive Kontaktstunden: {', '.join(recommended)} Uhr ({decision.reason})"


def queue_proactive_message(
    account_store: AccountStore,
    account_id: str,
    *,
    category: str,
    message_text: str,
    intent: str,
    reason_memory_ids: Iterable[str] = (),
    due_at: str = "",
    now: datetime | None = None,
    risk_gate: str = "none",
    planner: Mapping[str, Any] | None = None,
    file: Mapping[str, Any] | None = None,
    recurrence: str = "",
    recurrence_anchor_day: int | None = None,
    recurrence_anchor_end_of_month: bool | None = None,
    user_requested: bool = False,
    interaction: str = "",
) -> ProactiveDecision:
    resolved_now = _resolve_proactive_now(now)
    timestamp = resolved_now.isoformat(timespec="seconds")
    normalized_category = str(category or "").strip().casefold()
    normalized_intent = str(intent or "").strip()
    normalized_message_text = str(message_text or "").strip()
    raw_due_at = str(due_at or "").strip()
    parsed_due_at = _parse_proactive_datetime(raw_due_at)
    raw_recurrence = str(recurrence or "").strip()
    normalized_recurrence = _normalize_recurrence_rule(raw_recurrence)
    normalized_risk_gate = _normalize_risk_gate(risk_gate)
    normalized_interaction = str(interaction or "").strip()
    if normalized_risk_gate not in PROACTIVE_RISK_GATES:
        return ProactiveDecision(False, "invalid_risk_gate")
    interaction_decision = _proactive_interaction_eligibility(
        account_store,
        account_id,
        normalized_interaction,
        now=resolved_now,
    )
    if not interaction_decision.allowed:
        return interaction_decision
    policy_item = {"risk_gate": "none"} if normalized_risk_gate in PROACTIVE_RISK_REVIEW_GATES else {"risk_gate": normalized_risk_gate}
    is_user_requested_reminder = _normalize_bool(user_requested, default=False) and normalized_intent == "user_requested_reminder"
    if is_user_requested_reminder:
        policy_item["user_requested_reminder"] = True
    decision = proactive_policy_decision(account_store, account_id, category=normalized_category, now=resolved_now, item=policy_item)
    if not decision.allowed:
        return decision
    if not normalized_intent:
        return ProactiveDecision(False, "missing_intent")
    if not normalized_message_text:
        return ProactiveDecision(False, "missing_message_text")
    if raw_due_at and parsed_due_at is None:
        return ProactiveDecision(False, "invalid_due_at")
    if raw_recurrence and not normalized_recurrence:
        return ProactiveDecision(False, "invalid_recurrence")
    status = "review_pending" if normalized_risk_gate in PROACTIVE_RISK_REVIEW_GATES else "queued"
    policy_result = "needs_review" if status == "review_pending" else "allowed"
    policy_reason = f"risk_gate_needs_review:{normalized_risk_gate}" if status == "review_pending" else decision.reason
    payload = {
        "status": status,
        "category": normalized_category,
        "intent": normalized_intent,
        "message_text": normalized_message_text,
        "reason_memory_ids": [str(memory_id) for memory_id in reason_memory_ids if str(memory_id or "").strip()],
        "due_at": raw_due_at,
        "risk_gate": normalized_risk_gate,
        "planner": {str(key): value for key, value in (planner or {}).items()},
        "policy_result": policy_result,
        "policy_reason": policy_reason,
        "route": decision.route or {},
        "created_at": timestamp,
        "updated_at": timestamp,
        "status_history": [{"at": timestamp, "status": status, "reason": "created" if status == "queued" else policy_reason}],
    }
    if is_user_requested_reminder:
        payload["user_requested_reminder"] = True
    if normalized_interaction:
        payload["interaction"] = normalized_interaction
    if normalized_recurrence:
        payload["recurrence"] = normalized_recurrence
        anchor = parsed_due_at or resolved_now
        recurrence_timezone = _recurrence_timezone_name(anchor)
        if recurrence_timezone:
            payload["recurrence_timezone"] = recurrence_timezone
        if _recurrence_uses_months(normalized_recurrence):
            requested_anchor_day = _normalize_int(recurrence_anchor_day, default=0)
            if 1 <= requested_anchor_day <= 31:
                payload["recurrence_anchor_day"] = requested_anchor_day
                payload["recurrence_anchor_end_of_month"] = _normalize_bool(
                    recurrence_anchor_end_of_month,
                    default=requested_anchor_day == 31,
                )
            else:
                payload["recurrence_anchor_day"] = anchor.day
                payload["recurrence_anchor_end_of_month"] = anchor.day == calendar.monthrange(anchor.year, anchor.month)[1]
    if file is not None:
        generated_file = normalize_generated_file(file)
        if generated_file is None:
            return ProactiveDecision(False, "invalid_file")
        payload["file"] = generated_file_to_outbox_payload(generated_file)
    interaction_lock = account_store.account_memory_lock(account_id) if normalized_interaction else nullcontext()
    with _account_proactive_outbox_lock(account_store, account_id), interaction_lock:
        interaction_decision = _proactive_interaction_eligibility(
            account_store,
            account_id,
            normalized_interaction,
            now=resolved_now,
        )
        if not interaction_decision.allowed:
            return interaction_decision
        final_decision = proactive_policy_decision(
            account_store,
            account_id,
            category=normalized_category,
            now=resolved_now,
            item=policy_item,
        )
        if not final_decision.allowed:
            return final_decision
        payload["route"] = final_decision.route or {}
        item_id = account_store.append_proactive_outbox_item(account_id, payload)
    return ProactiveDecision(True, f"{status}:{item_id}", final_decision.route)


def _proactive_interaction_eligibility(
    account_store: AccountStore,
    account_id: str,
    interaction: str,
    *,
    now: datetime,
) -> ProactiveDecision:
    if not interaction:
        return ProactiveDecision(True, "no_interaction")
    if interaction not in PROACTIVE_INTERACTION_NAMES:
        return ProactiveDecision(False, "invalid_interaction")
    if interaction == MASSAGE_INTEREST_INTERACTION:
        eligibility = massage_interest_prompt_eligibility(account_store, account_id, now=now)
        return ProactiveDecision(eligibility.allowed, f"interaction:{eligibility.reason}")
    return ProactiveDecision(False, "invalid_interaction")


def approve_proactive_review_item(
    account_store: AccountStore,
    account_id: str,
    item_id: str,
    *,
    reviewer: str = "operator",
    reason: str = "",
    now: datetime | None = None,
) -> ProactiveDecision:
    with _account_proactive_outbox_lock(account_store, account_id):
        rows = account_store.read_proactive_outbox(account_id)
        target: dict[str, Any] | None = None
        for item in rows:
            if isinstance(item, dict) and str(item.get("id") or "").strip() == str(item_id or "").strip():
                target = item
                break
        if target is None:
            return ProactiveDecision(False, "item_not_found")
        if str(target.get("status") or "queued").strip().casefold() != "review_pending":
            return ProactiveDecision(False, "item_not_review_pending")
        if _proactive_outbox_status_history_errors(target, str(item_id or "").strip(), current_status="review_pending"):
            return ProactiveDecision(False, "invalid_status_history")
        category = str(target.get("category") or "").strip().casefold()
        decision = proactive_policy_decision(account_store, account_id, category=category, now=now, exclude_item_id=str(item_id or ""), item={**target, "risk_gate": "none"})
        if not decision.allowed:
            return decision
        if not str(target.get("intent") or "").strip():
            return ProactiveDecision(False, "missing_intent")
        if not str(target.get("message_text") or "").strip():
            return ProactiveDecision(False, "missing_message_text")
        due_at = str(target.get("due_at") or "").strip()
        if due_at and _parse_proactive_datetime(due_at) is None:
            return ProactiveDecision(False, "invalid_due_at")
        recurrence = str(target.get("recurrence") or "").strip()
        if recurrence and not _normalize_recurrence_rule(recurrence):
            return ProactiveDecision(False, "invalid_recurrence")
        file_payload = target.get("file")
        if file_payload is not None and (not isinstance(file_payload, Mapping) or normalize_generated_file(file_payload) is None):
            return ProactiveDecision(False, "invalid_file")
        timestamp = _resolve_proactive_now(now).isoformat(timespec="seconds")
        target["status"] = "queued"
        target["risk_gate"] = "none"
        target["updated_at"] = timestamp
        target["policy_result"] = "allowed"
        target["policy_reason"] = "human_review_approved"
        target["route"] = decision.route or target.get("route") or {}
        target["human_review"] = {
            "status": "approved",
            "reviewer": str(reviewer or "operator").strip()[:80],
            "reason": str(reason or "").strip()[:240],
            "reviewed_at": timestamp,
        }
        history = target.setdefault("status_history", [])
        if not isinstance(history, list):
            history = []
            target["status_history"] = history
        history.append({"at": timestamp, "status": "queued", "reason": "human_review_approved"})
        try:
            account_store.write_proactive_outbox(account_id, rows)
        except Exception:  # pragma: no cover - concrete storage failures vary by backend.
            LOGGER.exception("Proactive review approval persistence failed account=%s item=%s", account_id, item_id)
            return ProactiveDecision(False, "status_update_failed")
        return ProactiveDecision(True, f"queued:{item_id}", decision.route)


def reject_proactive_review_item(
    account_store: AccountStore,
    account_id: str,
    item_id: str,
    *,
    reviewer: str = "operator",
    reason: str = "",
    now: datetime | None = None,
) -> ProactiveDecision:
    with _account_proactive_outbox_lock(account_store, account_id):
        rows = account_store.read_proactive_outbox(account_id)
        timestamp = _resolve_proactive_now(now).isoformat(timespec="seconds")
        for item in rows:
            if not isinstance(item, dict) or str(item.get("id") or "").strip() != str(item_id or "").strip():
                continue
            if str(item.get("status") or "queued").strip().casefold() != "review_pending":
                return ProactiveDecision(False, "item_not_review_pending")
            if not _proactive_status_history_allows_mutation(item, str(item_id or "").strip(), current_status="review_pending"):
                return ProactiveDecision(False, "invalid_status_history")
            item["status"] = "cancelled"
            item["updated_at"] = timestamp
            item["human_review"] = {
                "status": "rejected",
                "reviewer": str(reviewer or "operator").strip()[:80],
                "reason": str(reason or "").strip()[:240],
                "reviewed_at": timestamp,
            }
            history = item.setdefault("status_history", [])
            if not isinstance(history, list):
                history = []
                item["status_history"] = history
            history.append({"at": timestamp, "status": "cancelled", "reason": "human_review_rejected"})
            try:
                account_store.write_proactive_outbox(account_id, rows)
            except Exception:  # pragma: no cover - concrete storage failures vary by backend.
                LOGGER.exception("Proactive review rejection persistence failed account=%s item=%s", account_id, item_id)
                return ProactiveDecision(False, "status_update_failed")
            return ProactiveDecision(True, f"cancelled:{item_id}")
        return ProactiveDecision(False, "item_not_found")


def run_proactive_reflection_planner(
    account_store: AccountStore,
    account_id: str,
    *,
    now: datetime | None = None,
    max_items: int = 1,
) -> ProactivePlanningResult:
    with _account_proactive_outbox_lock(account_store, account_id):
        with account_store.account_memory_lock(account_id):
            return _run_proactive_reflection_planner(account_store, account_id, now=now, max_items=max_items)


def _run_proactive_reflection_planner(
    account_store: AccountStore,
    account_id: str,
    *,
    now: datetime | None = None,
    max_items: int = 1,
) -> ProactivePlanningResult:
    resolved_now = _resolve_proactive_now(now)
    state = _normalized_agent_state(account_store.read_agent_state(account_id))
    if max_items <= 0:
        return ProactivePlanningResult(account_id, skipped_reason="max_items_reached")
    skip_reason = _proactive_planner_skip_reason(state)
    if skip_reason:
        return ProactivePlanningResult(account_id, skipped_reason=skip_reason)
    if active_proactive_risk_memory_ids(account_store, account_id, now=resolved_now):
        return ProactivePlanningResult(account_id, skipped_reason="active_risk_signal")
    created_memory_ids: list[str] = []
    queued_item_ids: list[str] = []
    existing_fingerprints = _existing_proactive_plan_fingerprints(account_store, account_id)
    for source in _proactive_planner_candidates(account_store, account_id):
        source_id = str(source.get("id") or "").strip()
        if not source_id:
            continue
        fingerprint = _proactive_plan_fingerprint(account_id, source)
        if fingerprint in existing_fingerprints:
            continue
        preflight = proactive_policy_decision(
            account_store,
            account_id,
            category="reminder",
            now=resolved_now,
            item={"risk_gate": "none"},
        )
        if not preflight.allowed:
            return ProactivePlanningResult(account_id, tuple(created_memory_ids), tuple(queued_item_ids), preflight.reason)
        try:
            previous_memory_rows = deepcopy(account_store.read_memory_entries(account_id))
            previous_memory_index = deepcopy(account_store.read_memory_index(account_id))
            previous_outbox_rows = deepcopy(account_store.read_proactive_outbox(account_id))
        except Exception:  # pragma: no cover - concrete storage failures vary by backend.
            LOGGER.exception("Proactive reflection snapshot failed account=%s source=%s", account_id, source_id)
            return ProactivePlanningResult(account_id, tuple(created_memory_ids), tuple(queued_item_ids), "memory_snapshot_failed")
        try:
            plan_memory_ids = _append_proactive_planner_memory_entries(
                account_store,
                account_id,
                source,
                source_id=source_id,
                fingerprint=fingerprint,
                now=resolved_now,
            )
        except Exception:  # pragma: no cover - concrete storage failures vary by backend.
            LOGGER.exception("Proactive reflection memory batch failed account=%s source=%s", account_id, source_id)
            reason = "memory_persistence_failed"
            if not _rollback_proactive_planner_batch(
                account_store,
                account_id,
                memory_rows=previous_memory_rows,
                memory_index=previous_memory_index,
                outbox_rows=previous_outbox_rows,
            ):
                reason = "memory_rollback_failed"
            return ProactivePlanningResult(account_id, tuple(created_memory_ids), tuple(queued_item_ids), reason)
        reflection_id = plan_memory_ids[0]
        try:
            decision = queue_proactive_message(
                account_store,
                account_id,
                category="reminder",
                intent="planner_follow_up",
                message_text=_proactive_planner_message(source),
                reason_memory_ids=(source_id, *plan_memory_ids),
                due_at=_default_proactive_due_at(resolved_now),
                now=resolved_now,
                risk_gate="none",
                planner={
                    "fingerprint": fingerprint,
                    "source_memory_id": source_id,
                    "reflection_memory_id": reflection_id,
                    "memory_ids": list(plan_memory_ids),
                    "collaboration_marker": "agent_suggested",
                    "intervention_type": "reminder",
                    "review_signal": "User berichtet erledigt/nicht erledigt/Belastung",
                },
            )
        except Exception:  # pragma: no cover - concrete storage failures vary by backend.
            LOGGER.exception("Proactive reflection queue failed account=%s source=%s", account_id, source_id)
            reason = "queue_persistence_failed"
            if not _rollback_proactive_planner_batch(
                account_store,
                account_id,
                memory_rows=previous_memory_rows,
                memory_index=previous_memory_index,
                outbox_rows=previous_outbox_rows,
            ):
                reason = "memory_rollback_failed"
            return ProactivePlanningResult(account_id, tuple(created_memory_ids), tuple(queued_item_ids), reason)
        if not decision.allowed:
            reason = decision.reason
            if not _rollback_proactive_planner_batch(
                account_store,
                account_id,
                memory_rows=previous_memory_rows,
                memory_index=previous_memory_index,
                outbox_rows=previous_outbox_rows,
            ):
                reason = "memory_rollback_failed"
            return ProactivePlanningResult(account_id, tuple(created_memory_ids), tuple(queued_item_ids), reason)
        created_memory_ids.extend(plan_memory_ids)
        queued_item_ids.append(decision.reason.removeprefix("queued:"))
        existing_fingerprints.add(fingerprint)
        if len(queued_item_ids) >= max_items:
            break
    if not queued_item_ids:
        return ProactivePlanningResult(account_id, tuple(created_memory_ids), (), "no_candidate")
    return ProactivePlanningResult(account_id, tuple(created_memory_ids), tuple(queued_item_ids))


def apply_proactive_llm_plan_text(
    account_store: AccountStore,
    account_id: str,
    plan_text: str,
    *,
    now: datetime | None = None,
) -> ProactiveLLMPlanningResult:
    try:
        payload = json.loads(_strip_json_code_fence(plan_text))
    except json.JSONDecodeError as exc:
        error = f"invalid_json:{exc.msg}"
        audit_id = _append_proactive_llm_audit_event(
            account_store,
            account_id,
            event_type="llm_plan_rejected",
            reason=error,
            plan_text=plan_text,
            now=now,
        )
        return ProactiveLLMPlanningResult(account_id, errors=(error,), audit_event_ids=(audit_id,))
    return apply_proactive_llm_plan(account_store, account_id, payload, now=now)


def _proactive_planning_disabled_result(
    account_store: AccountStore,
    account_id: str,
    *,
    event_type: str,
    now: datetime,
    reason: str = "proactive_disabled",
) -> ProactiveLLMPlanningResult:
    audit_id = _append_proactive_llm_audit_event(
        account_store,
        account_id,
        event_type=event_type,
        reason=reason,
        now=now,
    )
    return ProactiveLLMPlanningResult(account_id, errors=(reason,), audit_event_ids=(audit_id,))


def _proactive_planner_skip_reason(state: Mapping[str, Any]) -> str | None:
    if not state["proactive"]["enabled"]:
        return "proactive_disabled"
    if state["proactive"].get("paused") is True:
        return "proactive_paused"
    if not state["consent"]["categories"]:
        return "proactive_no_consent"
    return None


def run_proactive_llm_planner(
    account_store: AccountStore,
    account_id: str,
    *,
    openai_client: Any,
    instructions: Any,
    now: datetime | None = None,
    max_memory_chars: int = 6000,
) -> ProactiveLLMPlanningResult:
    resolved_now = _resolve_proactive_now(now)
    state = _normalized_agent_state(account_store.read_agent_state(account_id))
    skip_reason = _proactive_planner_skip_reason(state)
    if skip_reason:
        return _proactive_planning_disabled_result(
            account_store,
            account_id,
            event_type="llm_plan_skipped",
            now=resolved_now,
            reason=skip_reason,
        )
    prompt = build_proactive_llm_planner_prompt(account_store, account_id, max_memory_chars=max_memory_chars)
    response = openai_client.create_reply(prompt, instructions)
    return apply_proactive_llm_plan_text(account_store, account_id, _response_output_text(response), now=resolved_now)


def run_proactive_tool_agent(
    account_store: AccountStore,
    account_id: str,
    *,
    openai_client: Any,
    instructions: Any,
    now: datetime | None = None,
    max_memory_chars: int = 6000,
) -> ProactiveLLMPlanningResult:
    resolved_now = _resolve_proactive_now(now)
    state = _normalized_agent_state(account_store.read_agent_state(account_id))
    skip_reason = _proactive_planner_skip_reason(state)
    if skip_reason:
        return _proactive_planning_disabled_result(
            account_store,
            account_id,
            event_type="tool_agent_skipped",
            now=resolved_now,
            reason=skip_reason,
        )
    prompt = build_proactive_tool_agent_prompt(account_store, account_id, max_memory_chars=max_memory_chars)
    tool_definitions = proactive_agent_tool_definitions()
    create_tool_calls = getattr(openai_client, "create_tool_calls", None)
    if not callable(create_tool_calls):
        audit_id = _append_proactive_llm_audit_event(
            account_store,
            account_id,
            event_type="tool_agent_rejected",
            reason="client_missing_create_tool_calls",
            now=resolved_now,
        )
        return ProactiveLLMPlanningResult(account_id, errors=("client_missing_create_tool_calls",), audit_event_ids=(audit_id,))
    response = create_tool_calls(prompt, instructions, tool_definitions)
    tool_calls = extract_proactive_agent_tool_calls(response)
    if not tool_calls:
        plan_text = _response_output_text(response)
        if plan_text:
            return apply_proactive_llm_plan_text(account_store, account_id, plan_text, now=resolved_now)
        audit_id = _append_proactive_llm_audit_event(
            account_store,
            account_id,
            event_type="tool_agent_rejected",
            reason="no_tool_calls",
            payload=_safe_tool_response_payload(response),
            plan_text=plan_text,
            now=resolved_now,
        )
        return ProactiveLLMPlanningResult(account_id, errors=("no_tool_calls",), audit_event_ids=(audit_id,))
    return apply_proactive_agent_tool_calls(account_store, account_id, tool_calls, now=resolved_now)


def should_run_proactive_model_planner(account_store: AccountStore, account_id: str) -> tuple[bool, str]:
    state = _normalized_agent_state(account_store.read_agent_state(account_id))
    skip_reason = _proactive_planner_skip_reason(state)
    if skip_reason:
        return False, skip_reason
    massage_interaction = massage_interest_prompt_eligibility(account_store, account_id)
    if massage_interaction.allowed:
        return True, f"eligible_interaction:{MASSAGE_INTEREST_INTERACTION}"
    candidates = _proactive_planner_candidates(account_store, account_id)
    if candidates:
        return True, "planner_candidates"
    for item in account_store.read_proactive_outbox(account_id):
        if not isinstance(item, Mapping):
            continue
        status = _proactive_item_status(item)
        if status in {"queued", "review_pending"}:
            return True, f"outbox_{status}"
    return False, "no_candidates_or_pending_outbox"


def build_proactive_tool_agent_prompt(account_store: AccountStore, account_id: str, *, max_memory_chars: int = 6000) -> str:
    return "\n".join(
        [
            "Du bist der native Tool-Agent fuer TeeBotus Proactive Planning.",
            "Nutze ausschliesslich die bereitgestellten Tools. Sende nie direkt Nachrichten.",
            "Direkter Versand ist verboten; fuer spaetere Kontaktaufnahme nur proactive_queue_message verwenden.",
            "Krisen-, Suizid- oder Selbstverletzungsinhalte nicht proaktiv senden; nutze proactive_noop oder risk_gate needs_review.",
            "Jeder Queue-Vorschlag braucht reason_memory_ids aus dem Kontext.",
            "",
            build_proactive_llm_planner_prompt(account_store, account_id, max_memory_chars=max_memory_chars),
        ]
    )


def proactive_agent_tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "name": "proactive_create_memory",
            "description": "Create one validated internal proactive memory note. Never use for diagnoses.",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "kind": {"type": "string"},
                    "text": {"type": "string"},
                    "source_memory_ids": {"type": "array", "items": {"type": "string"}},
                    "importance": {"type": "integer", "minimum": 1, "maximum": 5},
                },
                "required": ["kind", "text"],
            },
        },
        {
            "type": "function",
            "name": "proactive_queue_message",
            "description": "Queue one future proactive message after local consent, route, time and risk validation.",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "category": {"type": "string"},
                    "intent": {"type": "string"},
                    "message_text": {"type": "string"},
                    "reason_memory_ids": {"type": "array", "items": {"type": "string"}},
                    "risk_gate": {"type": "string"},
                    "due_at": {"type": "string"},
                    "intervention_type": {"type": "string"},
                    "expected_response": {"type": "string"},
                    "review_signal": {"type": "string"},
                    "collaboration_marker": {"type": "string"},
                    "interaction": {"type": "string", "enum": sorted(PROACTIVE_INTERACTION_NAMES)},
                    "file": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "filename": {"type": "string"},
                            "content_type": {"type": "string"},
                            "caption": {"type": "string"},
                            "text": {"type": "string"},
                            "base64": {"type": "string"},
                            "data_base64": {"type": "string"},
                        },
                        "required": ["filename"],
                    },
                },
                "required": ["category", "intent", "message_text", "reason_memory_ids"],
            },
        },
        {
            "type": "function",
            "name": "proactive_cancel_item",
            "description": "Cancel one existing queued proactive outbox item.",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {"item_id": {"type": "string"}, "reason": {"type": "string"}},
                "required": ["item_id"],
            },
        },
        {
            "type": "function",
            "name": "proactive_snooze_item",
            "description": "Move one existing queued proactive outbox item to a later due_at.",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {"item_id": {"type": "string"}, "due_at": {"type": "string"}, "reason": {"type": "string"}},
                "required": ["item_id", "due_at"],
            },
        },
        {
            "type": "function",
            "name": "proactive_noop",
            "description": "Explicitly do nothing when no safe useful proactive action is available.",
            "parameters": {"type": "object", "additionalProperties": False, "properties": {"reason": {"type": "string"}}},
        },
    ]


def extract_proactive_agent_tool_calls(response: Any) -> tuple[ProactiveAgentToolCall | Mapping[str, Any], ...]:
    raw_calls = getattr(response, "tool_calls", None)
    if raw_calls is None and isinstance(response, Mapping):
        raw_calls = response.get("tool_calls")
    if raw_calls is None or (isinstance(raw_calls, (list, tuple)) and not raw_calls):
        output_calls = _response_output_tool_calls(response)
        if output_calls is not None:
            raw_calls = output_calls
    calls: list[ProactiveAgentToolCall | Mapping[str, Any]] = []
    if isinstance(raw_calls, (str, bytes)):
        return ()
    if isinstance(raw_calls, Mapping) or not isinstance(raw_calls, IterableABC):
        raw_calls = (raw_calls,) if _looks_like_proactive_tool_call(raw_calls) else ()
    for raw_call in raw_calls:
        call = _normalize_proactive_agent_tool_call(raw_call)
        if call is not None:
            calls.append(call)
        elif _looks_like_proactive_tool_call(raw_call):
            # Keep malformed provider calls visible to the validator/audit path.
            calls.append(raw_call)
    return tuple(calls)


def apply_proactive_agent_tool_calls(
    account_store: AccountStore,
    account_id: str,
    tool_calls: Iterable[ProactiveAgentToolCall | Mapping[str, Any]],
    *,
    now: datetime | None = None,
) -> ProactiveLLMPlanningResult:
    decisions: list[dict[str, Any]] = []
    errors: list[str] = []
    audit_event_ids: list[str] = []
    resolved_now = _resolve_proactive_now(now)
    raw_calls = list(tool_calls)
    for index, raw_call in enumerate(raw_calls[:PROACTIVE_LLM_MAX_DECISIONS]):
        call = raw_call if isinstance(raw_call, ProactiveAgentToolCall) else _normalize_proactive_agent_tool_call(raw_call)
        if call is None:
            error = f"tool_{index}_invalid_tool_call"
            errors.append(error)
            audit_event_ids.append(_append_proactive_llm_audit_event(account_store, account_id, event_type="tool_call_rejected", reason=error, decision_index=index, decision=raw_call, now=resolved_now))
            continue
        if call.name not in PROACTIVE_AGENT_TOOL_NAMES:
            error = f"tool_{index}_unsupported_tool:{call.name}"
            errors.append(error)
            audit_event_ids.append(_append_proactive_llm_audit_event(account_store, account_id, event_type="tool_call_rejected", reason=error, decision_index=index, decision=_tool_call_audit_payload(call), now=resolved_now))
            continue
        decisions.append(_tool_call_to_llm_decision(call))
    if len(raw_calls) > PROACTIVE_LLM_MAX_DECISIONS:
        error = "too_many_tool_calls_truncated"
        errors.append(error)
        audit_event_ids.append(
            _append_proactive_llm_audit_event(
                account_store,
                account_id,
                event_type="tool_agent_truncated",
                reason=error,
                payload={"tool_call_count": len(raw_calls)},
                now=resolved_now,
            )
        )
    result = apply_proactive_llm_plan(account_store, account_id, {"schema_version": PROACTIVE_LLM_PLAN_SCHEMA_VERSION, "decisions": decisions}, now=resolved_now)
    if errors:
        return ProactiveLLMPlanningResult(
            account_id,
            result.created_memory_ids,
            result.queued_item_ids,
            tuple([*errors, *result.errors]),
            tuple([*audit_event_ids, *result.audit_event_ids]),
        )
    return result


def build_proactive_llm_planner_prompt(account_store: AccountStore, account_id: str, *, max_memory_chars: int = 6000) -> str:
    selection = account_store.select_structured_memory(
        account_id,
        query_text="proaktive Planung Therapie Ziel Aufgabe Follow-up Risiko Schutzfaktor Wohnort Interesse Freizeit lokale Empfehlung Fortbewegung",
        max_prompt_chars=max_memory_chars,
        max_entry_chars=1200,
    )
    return "\n".join(
        [
            "Du bist nur ein Planungsmodul fuer TeeBotus. Du sendest nie direkt Nachrichten.",
            "Gib ausschliesslich valides JSON zurueck, ohne Markdown, ohne Erklaertext.",
            "Schema:",
            '{"schema_version":1,"decisions":[{"action":"none|memory|queue|cancel|snooze"}]}',
            "Erlaubte memory actions:",
            '{"action":"memory","kind":"reflection|summary|next_step|follow_up|homework|treatment_plan|assessment_note|intervention_note|response_note","text":"...","source_memory_ids":["mem_..."],"importance":1}',
            "Erlaubte queue actions:",
            '{"action":"queue","category":"reminder|task|tip|test|image|analysis|reflection","intent":"...","message_text":"...","reason_memory_ids":["mem_..."],"risk_gate":"none|needs_review|blocked","interaction":"massage_interest","intervention_type":"...","expected_response":"...","review_signal":"...","file":{"filename":"termin.ics","content_type":"text/calendar","text":"BEGIN:VCALENDAR..."}}',
            "Erlaubte cancel/snooze actions fuer bestehende queued Outbox-Items:",
            '{"action":"cancel","item_id":"pro_...","reason":"..."}',
            '{"action":"snooze","item_id":"pro_...","due_at":"2026-06-16T10:00:00+00:00","reason":"..."}',
            "Regeln:",
            "- Keine Diagnosen behaupten.",
            "- Keine Krisen-, Suizid- oder Selbstverletzungs-Nachrichten proaktiv vorschlagen; dann action none oder risk_gate needs_review.",
            "- Queue-Vorschlaege brauchen reason_memory_ids.",
            "- interaction nur verwenden, wenn der lokale Interaktionsstatus sie ausdruecklich erlaubt.",
            "- Cancel/Snooze duerfen nur unten gelistete queued Outbox-IDs betreffen.",
            "- Maximal 5 Entscheidungen.",
            "",
            selection.prompt_text or "Keine nutzbaren Account-Memorys vorhanden.",
            "",
            _local_recommendation_planner_prompt_text(account_store, account_id),
            "",
            _proactive_llm_outbox_prompt_text(account_store, account_id),
        ]
    )


def _local_recommendation_planner_prompt_text(account_store: AccountStore, account_id: str) -> str:
    eligibility = massage_interest_prompt_eligibility(account_store, account_id)
    context = eligibility.context
    return "\n".join(
        [
            "Lokaler Interaktionsstatus:",
            f"- Wohnort: {context.city or 'nicht gespeichert'}",
            f"- Interesse: {context.interest}",
            f"- Interaktion erlaubt: {'ja' if eligibility.allowed else 'nein'} ({eligibility.reason})",
            "- Erlaubte Interaktion bei ja: massage_interest",
        ]
    )


def apply_proactive_llm_plan(
    account_store: AccountStore,
    account_id: str,
    payload: Mapping[str, Any],
    *,
    now: datetime | None = None,
) -> ProactiveLLMPlanningResult:
    with _account_proactive_outbox_lock(account_store, account_id), account_store.account_memory_lock(account_id):
        return _apply_proactive_llm_plan_locked(account_store, account_id, payload, now=now)


def _apply_proactive_llm_plan_locked(
    account_store: AccountStore,
    account_id: str,
    payload: Mapping[str, Any],
    *,
    now: datetime | None = None,
) -> ProactiveLLMPlanningResult:
    resolved_now = _resolve_proactive_now(now)
    if _normalized_agent_state(account_store.read_agent_state(account_id))["proactive"].get("paused") is True:
        return _proactive_planning_disabled_result(
            account_store,
            account_id,
            event_type="llm_plan_skipped",
            now=resolved_now,
            reason="proactive_paused",
        )
    if not isinstance(payload, Mapping):
        audit_id = _append_proactive_llm_audit_event(account_store, account_id, event_type="llm_plan_rejected", reason="payload_not_object", payload=payload, now=resolved_now)
        return ProactiveLLMPlanningResult(account_id, errors=("payload_not_object",), audit_event_ids=(audit_id,))
    try:
        schema_version = int(payload.get("schema_version") or 0)
    except (TypeError, ValueError):
        schema_version = 0
    if schema_version != PROACTIVE_LLM_PLAN_SCHEMA_VERSION:
        audit_id = _append_proactive_llm_audit_event(account_store, account_id, event_type="llm_plan_rejected", reason="unsupported_schema_version", payload=payload, now=resolved_now)
        return ProactiveLLMPlanningResult(account_id, errors=("unsupported_schema_version",), audit_event_ids=(audit_id,))
    decisions = payload.get("decisions")
    if not isinstance(decisions, list):
        audit_id = _append_proactive_llm_audit_event(account_store, account_id, event_type="llm_plan_rejected", reason="decisions_not_list", payload=payload, now=resolved_now)
        return ProactiveLLMPlanningResult(account_id, errors=("decisions_not_list",), audit_event_ids=(audit_id,))
    created_memory_ids: list[str] = []
    queued_item_ids: list[str] = []
    errors: list[str] = []
    audit_event_ids: list[str] = []
    memory_ids = _account_memory_ids(account_store, account_id)
    existing_llm_memory_ids = {
        str(entry.get("proactive_llm_plan_fingerprint") or "").strip(): str(entry.get("id") or "").strip()
        for entry in account_store.read_memory_entries(account_id)
        if isinstance(entry, Mapping)
        and str(entry.get("proactive_llm_plan_fingerprint") or "").strip()
        and str(entry.get("id") or "").strip()
    }
    existing_llm_queue_ids = {
        str(item.get("planner", {}).get("fingerprint") or "").strip(): str(item.get("id") or "").strip()
        for item in account_store.read_proactive_outbox(account_id)
        if isinstance(item, Mapping)
        and _proactive_item_status(item) in {"queued", "review_pending", "dispatching", "sent"}
        and isinstance(item.get("planner"), Mapping)
        and str(item.get("planner", {}).get("fingerprint") or "").strip()
        and str(item.get("id") or "").strip()
    }
    for index, raw_decision in enumerate(decisions[:PROACTIVE_LLM_MAX_DECISIONS]):
        if not isinstance(raw_decision, Mapping):
            error = f"decision_{index}_not_object"
            errors.append(error)
            audit_event_ids.append(_append_proactive_llm_audit_event(account_store, account_id, event_type="llm_decision_rejected", reason=error, decision_index=index, decision=raw_decision, now=resolved_now))
            continue
        action = str(raw_decision.get("action") or "none").strip().casefold()
        if action == "none":
            continue
        decision_fingerprint = _proactive_llm_decision_fingerprint(account_id, raw_decision)
        if action == "memory":
            existing_memory_id = existing_llm_memory_ids.get(decision_fingerprint)
            if existing_memory_id:
                created_memory_ids.append(existing_memory_id)
                memory_ids.add(existing_memory_id)
                continue
            memory_result = _apply_proactive_llm_memory_decision(
                account_store,
                account_id,
                raw_decision,
                memory_ids,
                resolved_now,
                fingerprint=decision_fingerprint,
            )
            if memory_result.startswith("error:"):
                error = f"decision_{index}_{memory_result.removeprefix('error:')}"
                errors.append(error)
                audit_event_ids.append(_append_proactive_llm_audit_event(account_store, account_id, event_type="llm_decision_rejected", reason=error, decision_index=index, decision=raw_decision, now=resolved_now))
            else:
                created_memory_ids.append(memory_result)
                memory_ids.add(memory_result)
                existing_llm_memory_ids[decision_fingerprint] = memory_result
            continue
        if action == "queue":
            existing_queue_id = existing_llm_queue_ids.get(decision_fingerprint)
            if existing_queue_id:
                queued_item_ids.append(existing_queue_id)
                continue
            queue_result = _apply_proactive_llm_queue_decision(
                account_store,
                account_id,
                raw_decision,
                memory_ids,
                resolved_now,
                fingerprint=decision_fingerprint,
            )
            if queue_result.startswith("error:"):
                error = f"decision_{index}_{queue_result.removeprefix('error:')}"
                errors.append(error)
                audit_event_ids.append(_append_proactive_llm_audit_event(account_store, account_id, event_type="llm_decision_rejected", reason=error, decision_index=index, decision=raw_decision, now=resolved_now))
            else:
                queued_item_ids.append(queue_result)
                existing_llm_queue_ids[decision_fingerprint] = queue_result
            continue
        if action == "cancel":
            cancel_result = _apply_proactive_llm_cancel_decision(account_store, account_id, raw_decision, resolved_now)
            if cancel_result.startswith("error:"):
                error = f"decision_{index}_{cancel_result.removeprefix('error:')}"
                errors.append(error)
                audit_event_ids.append(_append_proactive_llm_audit_event(account_store, account_id, event_type="llm_decision_rejected", reason=error, decision_index=index, decision=raw_decision, now=resolved_now))
            else:
                audit_event_ids.append(_append_proactive_llm_audit_event(account_store, account_id, event_type="llm_decision_applied", reason=cancel_result, decision_index=index, decision=raw_decision, now=resolved_now))
            continue
        if action == "snooze":
            snooze_result = _apply_proactive_llm_snooze_decision(account_store, account_id, raw_decision, resolved_now)
            if snooze_result.startswith("error:"):
                error = f"decision_{index}_{snooze_result.removeprefix('error:')}"
                errors.append(error)
                audit_event_ids.append(_append_proactive_llm_audit_event(account_store, account_id, event_type="llm_decision_rejected", reason=error, decision_index=index, decision=raw_decision, now=resolved_now))
            else:
                audit_event_ids.append(_append_proactive_llm_audit_event(account_store, account_id, event_type="llm_decision_applied", reason=snooze_result, decision_index=index, decision=raw_decision, now=resolved_now))
            continue
        error = f"decision_{index}_unsupported_action:{action}"
        errors.append(error)
        audit_event_ids.append(_append_proactive_llm_audit_event(account_store, account_id, event_type="llm_decision_rejected", reason=error, decision_index=index, decision=raw_decision, now=resolved_now))
    if len(decisions) > PROACTIVE_LLM_MAX_DECISIONS:
        errors.append("too_many_decisions_truncated")
        audit_event_ids.append(_append_proactive_llm_audit_event(account_store, account_id, event_type="llm_plan_truncated", reason="too_many_decisions_truncated", payload={"decision_count": len(decisions)}, now=resolved_now))
    return ProactiveLLMPlanningResult(account_id, tuple(created_memory_ids), tuple(queued_item_ids), tuple(errors), tuple(audit_event_ids))


def proactive_policy_decision(
    account_store: AccountStore,
    account_id: str,
    *,
    category: str,
    now: datetime | None = None,
    exclude_item_id: str = "",
    item: Mapping[str, Any] | None = None,
) -> ProactiveDecision:
    try:
        if account_store.executive_exclusion_state(account_id).excluded:
            return ProactiveDecision(False, "executive_excluded")
    except Exception:  # noqa: BLE001 - unavailable exclusion state must stop outbound contact.
        return ProactiveDecision(False, "executive_exclusion_state_unavailable")
    if is_notification_loudness_outbox_item(item):
        route = _normalize_proactive_route(_item_route(item or {}))
        if route is None:
            return ProactiveDecision(False, "invalid_route")
        try:
            route_matches = _account_has_matching_proactive_route(account_store, account_id, route)
        except Exception:  # noqa: BLE001 - route backend failures must defer dispatch.
            return ProactiveDecision(False, "route_check_unavailable", route)
        if not route_matches:
            return ProactiveDecision(False, "stale_route")
        try:
            if not notification_loudness_outbox_item_is_active(account_store, account_id, item or {}):
                return ProactiveDecision(False, "notification_loudness_decided", route)
        except Exception:  # noqa: BLE001 - state backend failures must defer dispatch.
            return ProactiveDecision(False, "notification_loudness_state_unavailable", route)
        return ProactiveDecision(True, "system_allowed", route)
    state = _normalized_agent_state(account_store.read_agent_state(account_id))
    normalized_category = str(category or "").strip().casefold()
    if normalized_category not in PROACTIVE_ALLOWED_CATEGORIES:
        return ProactiveDecision(False, "category_not_supported")
    if not state["proactive"]["enabled"]:
        return ProactiveDecision(False, "proactive_disabled")
    if state["proactive"].get("paused") is True:
        return ProactiveDecision(False, "proactive_paused")
    if normalized_category not in state["consent"]["categories"]:
        return ProactiveDecision(False, "category_not_consented")
    risk_decision = proactive_risk_policy_decision(account_store, account_id, category=normalized_category, now=now, item=item)
    if not risk_decision.allowed:
        return risk_decision
    resolved_now = _resolve_proactive_now(now)
    if isinstance(item, Mapping) and "route" in item:
        route = _normalize_proactive_route(item.get("route"))
        if route is None:
            return ProactiveDecision(False, "invalid_route")
        try:
            route_matches = _account_has_matching_proactive_route(account_store, account_id, route)
        except Exception:  # noqa: BLE001 - route backend failures must defer dispatch.
            return ProactiveDecision(False, "route_check_unavailable", route)
        if not route_matches:
            return ProactiveDecision(False, "stale_route")
    else:
        route = select_proactive_route(account_store, account_id)
        if route is None:
            return ProactiveDecision(False, "no_private_route")
    if isinstance(item, Mapping) and item.get("user_requested_reminder") is True:
        return ProactiveDecision(True, "user_requested_reminder", route)
    hour = to_local(resolved_now).hour
    start_hour, end_hour = state["policy"]["allowed_hours"]
    if not _hour_in_window(hour, start_hour, end_hour):
        return ProactiveDecision(False, "outside_allowed_hours")
    max_messages_per_day = int(state["policy"]["max_messages_per_day"])
    if max_messages_per_day > 0 and _proactive_daily_count(account_store, account_id, resolved_now, exclude_item_id=exclude_item_id) >= max_messages_per_day:
        return ProactiveDecision(False, "daily_limit_reached")
    min_interval = int(state["policy"].get("min_minutes_between_messages") or 0)
    if min_interval > 0 and _proactive_last_sent_within(account_store, account_id, resolved_now, timedelta(minutes=min_interval), exclude_item_id=exclude_item_id):
        return ProactiveDecision(False, "min_interval_not_elapsed")
    adaptive_decision = contact_timing_decision(account_store, account_id, now=resolved_now, route=route)
    if not adaptive_decision.allowed:
        return ProactiveDecision(False, adaptive_decision.reason)
    return ProactiveDecision(True, "allowed", route)


def _proactive_policy_reason_is_transient(reason: str) -> bool:
    return str(reason or "").strip().casefold() in PROACTIVE_TRANSIENT_POLICY_REASONS


def due_proactive_outbox_items(account_store: AccountStore, account_id: str, *, now: datetime | None = None) -> tuple[dict[str, Any], ...]:
    resolved_now = _resolve_proactive_now(now)
    rows = account_store.read_proactive_outbox(account_id)
    if not isinstance(rows, list):
        raise ValueError("proactive_outbox is not a list")
    due: list[dict[str, Any]] = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        if _proactive_item_status(item) != "queued":
            continue
        due_at = _parse_proactive_datetime(str(item.get("due_at") or ""))
        if due_at is not None and due_at > resolved_now:
            continue
        if str(item.get("due_at") or "").strip() and due_at is None:
            continue
        retry_at_raw = str(item.get("retry_at") or "").strip()
        retry_at = _parse_proactive_datetime(retry_at_raw)
        if retry_at_raw and retry_at is None:
            continue
        if retry_at is not None and retry_at > resolved_now:
            continue
        due.append(dict(item))
    return tuple(due)


def _proactive_item_status(item: Mapping[str, Any]) -> str:
    return str(item.get("status") or "queued").strip().casefold()


def _account_proactive_outbox_lock(account_store: AccountStore, account_id: str):
    lock = getattr(account_store, "proactive_outbox_lock", None)
    if callable(lock):
        return lock(account_id)
    return nullcontext()


def fail_invalid_due_proactive_outbox_items(account_store: AccountStore, account_id: str, *, now: datetime | None = None) -> tuple[str, ...]:
    return _fail_invalid_proactive_outbox_datetime_items(account_store, account_id, field_name="due_at", now=now)


def fail_invalid_retry_at_proactive_outbox_items(account_store: AccountStore, account_id: str, *, now: datetime | None = None) -> tuple[str, ...]:
    return _fail_invalid_proactive_outbox_datetime_items(account_store, account_id, field_name="retry_at", now=now)


def fail_invalid_recurrence_proactive_outbox_items(account_store: AccountStore, account_id: str, *, now: datetime | None = None) -> tuple[str, ...]:
    with _account_proactive_outbox_lock(account_store, account_id):
        rows = account_store.read_proactive_outbox(account_id)
        failed_ids: list[str] = []
        timestamp = _resolve_proactive_now(now).isoformat(timespec="seconds")
        for item in rows:
            if not isinstance(item, dict):
                continue
            if str(item.get("status") or "queued").strip().casefold() != "queued":
                continue
            recurrence = str(item.get("recurrence") or "").strip()
            if not recurrence or _normalize_recurrence_rule(recurrence):
                continue
            item_id = str(item.get("id") or "").strip()
            if not item_id:
                continue
            if not _proactive_status_history_allows_mutation(item, item_id, current_status="queued"):
                continue
            item["status"] = "failed"
            item["updated_at"] = timestamp
            history = item.setdefault("status_history", [])
            if not isinstance(history, list):
                history = []
                item["status_history"] = history
            history.append({"at": timestamp, "status": "failed", "reason": "invalid_recurrence"})
            failed_ids.append(item_id)
        if failed_ids:
            account_store.write_proactive_outbox(account_id, rows)
        return tuple(failed_ids)


def fail_invalid_risk_gate_proactive_outbox_items(account_store: AccountStore, account_id: str, *, now: datetime | None = None) -> tuple[str, ...]:
    with _account_proactive_outbox_lock(account_store, account_id):
        rows = account_store.read_proactive_outbox(account_id)
        failed_ids: list[str] = []
        timestamp = _resolve_proactive_now(now).isoformat(timespec="seconds")
        for item in rows:
            if not isinstance(item, dict):
                continue
            if str(item.get("status") or "queued").strip().casefold() != "queued":
                continue
            if _normalize_risk_gate(item.get("risk_gate")) in PROACTIVE_RISK_GATES:
                continue
            item_id = str(item.get("id") or "").strip()
            if not item_id:
                continue
            if not _proactive_status_history_allows_mutation(item, item_id, current_status="queued"):
                continue
            item["status"] = "failed"
            item["updated_at"] = timestamp
            history = item.setdefault("status_history", [])
            if not isinstance(history, list):
                history = []
                item["status_history"] = history
            history.append({"at": timestamp, "status": "failed", "reason": "invalid_risk_gate"})
            failed_ids.append(item_id)
        if failed_ids:
            account_store.write_proactive_outbox(account_id, rows)
        return tuple(failed_ids)


def _fail_invalid_proactive_outbox_datetime_items(
    account_store: AccountStore,
    account_id: str,
    *,
    field_name: str,
    now: datetime | None = None,
) -> tuple[str, ...]:
    with _account_proactive_outbox_lock(account_store, account_id):
        rows = account_store.read_proactive_outbox(account_id)
        failed_ids: list[str] = []
        timestamp = _resolve_proactive_now(now).isoformat(timespec="seconds")
        for item in rows:
            if not isinstance(item, dict):
                continue
            if str(item.get("status") or "queued").strip().casefold() != "queued":
                continue
            timestamp_value = str(item.get(field_name) or "").strip()
            if not timestamp_value or _parse_proactive_datetime(timestamp_value) is not None:
                continue
            item_id = str(item.get("id") or "").strip()
            if not item_id:
                continue
            if not _proactive_status_history_allows_mutation(item, item_id, current_status="queued"):
                continue
            item["status"] = "failed"
            item["updated_at"] = timestamp
            history = item.setdefault("status_history", [])
            if not isinstance(history, list):
                history = []
                item["status_history"] = history
            history.append({"at": timestamp, "status": "failed", "reason": f"invalid_{field_name}"})
            failed_ids.append(item_id)
        if failed_ids:
            account_store.write_proactive_outbox(account_id, rows)
        return tuple(failed_ids)


def expire_stale_proactive_outbox_items(account_store: AccountStore, account_id: str, *, now: datetime | None = None) -> tuple[str, ...]:
    state = _normalized_agent_state(account_store.read_agent_state(account_id))
    expire_after_days = int(state["policy"].get("expire_queued_after_days") or 0)
    if expire_after_days <= 0:
        return ()
    resolved_now = _resolve_proactive_now(now)
    cutoff = resolved_now - timedelta(days=expire_after_days)
    with _account_proactive_outbox_lock(account_store, account_id):
        rows = account_store.read_proactive_outbox(account_id)
        expired_ids: list[str] = []
        timestamp = resolved_now.isoformat(timespec="seconds")
        for item in rows:
            if not isinstance(item, dict):
                continue
            if str(item.get("status") or "queued").strip().casefold() != "queued":
                continue
            raw_due_at = str(item.get("due_at") or "").strip()
            parsed_due_at = _parse_proactive_datetime(raw_due_at)
            if raw_due_at and parsed_due_at is None:
                continue
            raw_retry_at = str(item.get("retry_at") or "").strip()
            if raw_retry_at and _parse_proactive_datetime(raw_retry_at) is None:
                continue
            recurrence = str(item.get("recurrence") or "").strip()
            if recurrence and not _normalize_recurrence_rule(recurrence):
                continue
            if _normalize_risk_gate(item.get("risk_gate")) not in PROACTIVE_RISK_GATES:
                continue
            reference = parsed_due_at or _parse_proactive_datetime(str(item.get("created_at") or item.get("updated_at") or ""))
            if reference is None or reference > cutoff:
                continue
            item_id = str(item.get("id") or "").strip()
            if not item_id:
                continue
            if not _proactive_status_history_allows_mutation(item, item_id, current_status="queued"):
                continue
            item["status"] = "expired"
            item["updated_at"] = timestamp
            history = item.setdefault("status_history", [])
            if not isinstance(history, list):
                history = []
                item["status_history"] = history
            history.append({"at": timestamp, "status": "expired", "reason": f"queued_item_older_than_{expire_after_days}_days"})
            expired_ids.append(item_id)
        if expired_ids:
            account_store.write_proactive_outbox(account_id, rows)
        return tuple(expired_ids)


def recover_stale_proactive_dispatching_items(
    account_store: AccountStore,
    account_id: str,
    *,
    now: datetime | None = None,
    lease_minutes: int = PROACTIVE_DISPATCH_LEASE_MINUTES,
) -> tuple[str, ...]:
    """Requeue claims left behind by a crashed proactive worker.

    Sending is intentionally at-least-once: if a provider accepted a message
    immediately before the worker died, recovery may send it again.  That is
    preferable to losing a requested reminder forever.  The status history and
    attempt counter make this recovery visible for later deduplication/audit.
    """
    timeout_minutes = max(1, _normalize_int(lease_minutes, default=PROACTIVE_DISPATCH_LEASE_MINUTES))
    resolved_now = _resolve_proactive_now(now)
    cutoff = resolved_now - timedelta(minutes=timeout_minutes)
    timestamp = resolved_now.isoformat(timespec="seconds")
    recovered_ids: list[str] = []
    changed = False
    with _account_proactive_outbox_lock(account_store, account_id):
        rows = account_store.read_proactive_outbox(account_id)
        for item in rows:
            if not isinstance(item, dict) or _proactive_item_status(item) != "dispatching":
                continue
            claimed_at = _proactive_dispatch_claimed_at(item)
            if claimed_at is not None and claimed_at > cutoff:
                continue
            item_id = str(item.get("id") or "").strip()
            if not item_id:
                continue
            if not _proactive_status_history_allows_mutation(item, item_id, current_status="dispatching"):
                continue
            dispatch_attempts = _proactive_dispatch_attempts(item)
            if dispatch_attempts is None:
                item["status"] = "failed"
                item["updated_at"] = timestamp
                item.pop("dispatching_at", None)
                history = item.setdefault("status_history", [])
                if not isinstance(history, list):
                    history = []
                    item["status_history"] = history
                history.append(
                    {
                        "at": timestamp,
                        "status": "failed",
                        "reason": f"invalid_dispatch_attempts_after_{timeout_minutes}_minute_recovery",
                    }
                )
                changed = True
                continue
            if dispatch_attempts >= PROACTIVE_DISPATCH_MAX_ATTEMPTS:
                item["status"] = "failed"
                item["updated_at"] = timestamp
                item.pop("dispatching_at", None)
                history = item.setdefault("status_history", [])
                if not isinstance(history, list):
                    history = []
                    item["status_history"] = history
                history.append(
                    {
                        "at": timestamp,
                        "status": "failed",
                        "reason": f"dispatch_attempt_limit_after_{timeout_minutes}_minute_recovery",
                    }
                )
                changed = True
                continue
            item["status"] = "queued"
            item["updated_at"] = timestamp
            item.pop("dispatching_at", None)
            history = item.setdefault("status_history", [])
            if not isinstance(history, list):
                history = []
                item["status_history"] = history
            reclaim_reason = f"stale_dispatch_reclaimed_after_{timeout_minutes}_minutes"
            if claimed_at is None:
                reclaim_reason += "_missing_claim_timestamp"
            history.append(
                {
                    "at": timestamp,
                    "status": "queued",
                    "reason": reclaim_reason,
                }
            )
            recovered_ids.append(item_id)
            changed = True
        if changed:
            account_store.write_proactive_outbox(account_id, rows)
    return tuple(recovered_ids)


def _proactive_dispatch_claimed_at(item: Mapping[str, Any]) -> datetime | None:
    for key in ("dispatching_at", "updated_at"):
        parsed = _parse_proactive_datetime(str(item.get(key) or ""))
        if parsed is not None:
            return parsed
    history = item.get("status_history")
    if isinstance(history, list):
        for entry in reversed(history):
            if not isinstance(entry, Mapping) or str(entry.get("status") or "").strip().casefold() != "dispatching":
                continue
            parsed = _parse_proactive_datetime(str(entry.get("at") or ""))
            if parsed is not None:
                return parsed
    return None


def _proactive_dispatch_attempts(item: Mapping[str, Any]) -> int | None:
    if "dispatch_attempts" not in item:
        return 0
    try:
        return max(0, int(item.get("dispatch_attempts")))
    except (TypeError, ValueError):
        return None


def _update_proactive_outbox_item_status_locked(
    account_store: AccountStore,
    account_id: str,
    item_id: str,
    *,
    normalized_status: str,
    reason: str,
    now: datetime | None,
    dispatch: Mapping[str, Any] | None,
    expected: str,
    retry_at: str | None = None,
) -> bool:
    rows = account_store.read_proactive_outbox(account_id)
    changed = False
    timestamp = _resolve_proactive_now(now).isoformat(timespec="seconds")
    normalized_item_id = str(item_id or "").strip()
    for item in rows:
        if not isinstance(item, dict) or str(item.get("id") or "").strip() != normalized_item_id:
            continue
        current_status = str(item.get("status") or "queued").strip().casefold()
        if normalized_status not in PROACTIVE_STATUS_TRANSITIONS.get(current_status, ()):
            return False
        if expected and current_status != expected:
            return False
        if not _proactive_status_history_allows_mutation(item, normalized_item_id, current_status=current_status):
            return False
        dispatch_attempts = _proactive_dispatch_attempts(item) if normalized_status == "dispatching" else None
        if normalized_status == "dispatching" and dispatch_attempts is None:
            return False
        item["status"] = normalized_status
        item["updated_at"] = timestamp
        if normalized_status == "dispatching":
            item["dispatching_at"] = timestamp
            item["dispatch_attempts"] = dispatch_attempts + 1
        else:
            item.pop("dispatching_at", None)
        if normalized_status == "queued" and retry_at:
            item["retry_at"] = str(retry_at).strip()
        else:
            item.pop("retry_at", None)
        if normalized_status == "sent":
            item["sent_at"] = timestamp
            item["last_sent_at"] = timestamp
        if dispatch:
            item["dispatch"] = {str(key): value for key, value in dispatch.items()}
        history = item.setdefault("status_history", [])
        if not isinstance(history, list):
            history = []
            item["status_history"] = history
        history.append({"at": timestamp, "status": normalized_status, "reason": str(reason or "").strip()})
        if normalized_status == "sent":
            recurrence = _normalize_recurrence_rule(item.get("recurrence"))
            if _recurrence_uses_months(recurrence):
                anchor = _parse_proactive_datetime(str(item.get("due_at") or "")) or _parse_proactive_datetime(timestamp)
                if anchor is not None:
                    anchor_day = _normalize_int(item.get("recurrence_anchor_day"), default=0)
                    if not 1 <= anchor_day <= 31:
                        item["recurrence_anchor_day"] = anchor.day
                    if "recurrence_anchor_end_of_month" not in item:
                        item["recurrence_anchor_end_of_month"] = anchor.day == calendar.monthrange(anchor.year, anchor.month)[1]
                    if "recurrence_timezone" not in item:
                        recurrence_timezone = _recurrence_timezone_name(anchor)
                        if recurrence_timezone:
                            item["recurrence_timezone"] = recurrence_timezone
            next_due_at = _next_recurrence_due_at(item, timestamp)
            if next_due_at:
                item["status"] = "queued"
                item["due_at"] = next_due_at
                item["updated_at"] = timestamp
                item["dispatch_attempts"] = 0
                count = _normalize_int(item.get("recurrence_count"), default=0) + 1
                item["recurrence_count"] = count
                history.append({"at": timestamp, "status": "queued", "reason": f"recurrence:{item.get('recurrence')}"})
        changed = True
        break
    if changed:
        account_store.write_proactive_outbox(account_id, rows)
    return changed


def update_proactive_outbox_item_status(
    account_store: AccountStore,
    account_id: str,
    item_id: str,
    *,
    status: str,
    reason: str = "",
    now: datetime | None = None,
    dispatch: Mapping[str, Any] | None = None,
    expected_status: str = "",
    retry_at: str | None = None,
) -> bool:
    normalized_status = str(status or "").strip().casefold()
    if normalized_status not in PROACTIVE_OUTBOX_STATUSES:
        raise ValueError(f"unsupported proactive outbox status: {status}")
    expected = str(expected_status or "").strip().casefold()
    if expected and expected not in PROACTIVE_OUTBOX_STATUSES:
        raise ValueError(f"unsupported proactive outbox expected status: {expected_status}")
    with _account_proactive_outbox_lock(account_store, account_id):
        return _update_proactive_outbox_item_status_locked(
            account_store,
            account_id,
            item_id,
            normalized_status=normalized_status,
            reason=reason,
            now=now,
            dispatch=dispatch,
            expected=expected,
            retry_at=retry_at,
        )


def claim_proactive_worker_job(account_store: AccountStore, account_id: str, item_id: str, *, now: datetime | None = None) -> bool:
    return update_proactive_outbox_item_status(
        account_store,
        account_id,
        item_id,
        status="dispatching",
        reason="worker_claimed",
        now=now,
        expected_status="queued",
    )


def _claim_proactive_worker_job_if_allowed(
    account_store: AccountStore,
    account_id: str,
    item_id: str,
    *,
    category: str,
    item: Mapping[str, Any],
    now: datetime,
) -> tuple[ProactiveDecision, bool]:
    with _account_proactive_outbox_lock(account_store, account_id):
        current_item = _current_due_proactive_outbox_item(account_store, account_id, item_id, now=now)
        if current_item is None:
            return ProactiveDecision(False, "stale_outbox_item"), False
        for field_name in ("category", "intent", "message_text", "due_at", "retry_at", "risk_gate", "route", "file", "system_item", "user_requested_reminder"):
            if item.get(field_name) != current_item.get(field_name):
                return ProactiveDecision(False, "stale_outbox_item"), False
        category = str(current_item.get("category") or category).strip().casefold()
        if not _proactive_status_history_allows_mutation(current_item, item_id, current_status="queued"):
            return ProactiveDecision(False, "invalid_status_history"), False
        if _proactive_dispatch_attempts(current_item) is None:
            return ProactiveDecision(False, "invalid_dispatch_attempts"), False
        decision = proactive_policy_decision(
            account_store,
            account_id,
            category=category,
            now=now,
            exclude_item_id=item_id,
            item=current_item,
        )
        if not decision.allowed:
            return decision, False
        claimed = _update_proactive_outbox_item_status_locked(
            account_store,
            account_id,
            item_id,
            normalized_status="dispatching",
            reason="worker_claimed",
            now=now,
            dispatch=None,
            expected="queued",
        )
        return decision, claimed


def _run_proactive_housekeeping_step(
    operation: Callable[[], tuple[str, ...]],
    *,
    name: str,
) -> tuple[tuple[str, ...], bool]:
    try:
        return tuple(operation()), False
    except Exception:  # pragma: no cover - concrete storage failures vary by backend.
        LOGGER.exception("Proactive dispatch housekeeping failed step=%s", name)
        return (), True


async def dispatch_due_proactive_outbox_items(
    account_store: AccountStore,
    account_id: str,
    *,
    senders: Mapping[str, ProactiveSender],
    now: datetime | None = None,
    message_tracker: MessageTracker | None = None,
    instance_name: str = "",
) -> tuple[ProactiveDispatchResult, ...]:
    resolved_now = _resolve_proactive_now(now)
    housekeeping_failures: list[str] = []
    _, failed = _run_proactive_housekeeping_step(
        lambda: recover_stale_proactive_dispatching_items(account_store, account_id, now=resolved_now),
        name="recover_stale_dispatching",
    )
    if failed:
        housekeeping_failures.append("recover_stale_dispatching")
    invalid_due_item_ids, failed = _run_proactive_housekeeping_step(
        lambda: fail_invalid_due_proactive_outbox_items(account_store, account_id, now=resolved_now),
        name="invalid_due_at",
    )
    if failed:
        housekeeping_failures.append("invalid_due_at")
    invalid_retry_item_ids, failed = _run_proactive_housekeeping_step(
        lambda: fail_invalid_retry_at_proactive_outbox_items(account_store, account_id, now=resolved_now),
        name="invalid_retry_at",
    )
    if failed:
        housekeeping_failures.append("invalid_retry_at")
    invalid_recurrence_item_ids, failed = _run_proactive_housekeeping_step(
        lambda: fail_invalid_recurrence_proactive_outbox_items(account_store, account_id, now=resolved_now),
        name="invalid_recurrence",
    )
    if failed:
        housekeeping_failures.append("invalid_recurrence")
    invalid_risk_gate_item_ids, failed = _run_proactive_housekeeping_step(
        lambda: fail_invalid_risk_gate_proactive_outbox_items(account_store, account_id, now=resolved_now),
        name="invalid_risk_gate",
    )
    if failed:
        housekeeping_failures.append("invalid_risk_gate")
    _, failed = _run_proactive_housekeeping_step(
        lambda: expire_stale_proactive_outbox_items(account_store, account_id, now=resolved_now),
        name="expire_stale_items",
    )
    if failed:
        housekeeping_failures.append("expire_stale_items")
    results: list[ProactiveDispatchResult] = []
    results.extend(ProactiveDispatchResult(account_id, "", "failed", f"housekeeping_failed:{step}") for step in housekeeping_failures)
    for item_id in invalid_due_item_ids:
        results.append(ProactiveDispatchResult(account_id, item_id, "failed", "invalid_due_at"))
    for item_id in invalid_retry_item_ids:
        results.append(ProactiveDispatchResult(account_id, item_id, "failed", "invalid_retry_at"))
    for item_id in invalid_recurrence_item_ids:
        results.append(ProactiveDispatchResult(account_id, item_id, "failed", "invalid_recurrence"))
    for item_id in invalid_risk_gate_item_ids:
        results.append(ProactiveDispatchResult(account_id, item_id, "failed", "invalid_risk_gate"))
    for item in due_proactive_outbox_items(account_store, account_id, now=resolved_now):
        item_id = str(item.get("id") or "").strip()
        if not item_id:
            results.append(ProactiveDispatchResult(account_id, "", "failed", "missing_item_id"))
            continue
        current_item = _current_due_proactive_outbox_item(account_store, account_id, item_id, now=resolved_now)
        if current_item is None:
            results.append(ProactiveDispatchResult(account_id, item_id, "skipped", "stale_outbox_item", _item_channel(item)))
            continue
        item = current_item
        if "route" in item and not isinstance(item.get("route"), Mapping):
            persisted = _persist_proactive_item_status(
                account_store,
                account_id,
                item_id,
                status="failed",
                reason="invalid_route",
                expected_status="queued",
                now=resolved_now,
            )
            results.append(
                ProactiveDispatchResult(
                    account_id,
                    item_id,
                    "failed",
                    "invalid_route" if persisted else "status_update_failed",
                    _item_channel(item),
                )
            )
            continue
        category = str(item.get("category") or "").strip().casefold()
        decision = proactive_policy_decision(account_store, account_id, category=category, now=resolved_now, exclude_item_id=item_id, item=item)
        if not decision.allowed:
            if _proactive_policy_reason_is_transient(decision.reason):
                results.append(ProactiveDispatchResult(account_id, item_id, "queued", decision.reason, _item_channel(item)))
                continue
            persisted = _persist_proactive_item_status(
                account_store,
                account_id,
                item_id,
                status="skipped",
                reason=f"policy:{decision.reason}",
                expected_status="queued",
                now=resolved_now,
            )
            _append_proactive_safety_audit_event(
                account_store,
                account_id,
                item=item,
                reason=decision.reason,
                now=resolved_now,
            )
            results.append(
                ProactiveDispatchResult(
                    account_id,
                    item_id,
                    "skipped" if persisted else "failed",
                    decision.reason if persisted else "status_update_failed",
                    _item_channel(item),
                )
            )
            continue
        route = decision.route or _item_route(item)
        if not isinstance(route, Mapping):
            route_channel = _item_channel(item)
            persisted = _persist_proactive_item_status(
                account_store,
                account_id,
                item_id,
                status="failed",
                reason="invalid_route",
                expected_status="queued",
                now=resolved_now,
            )
            results.append(
                ProactiveDispatchResult(
                    account_id,
                    item_id,
                    "failed",
                    "invalid_route" if persisted else "status_update_failed",
                    route_channel,
                )
            )
            continue
        channel = str(route.get("channel") or "").strip().casefold()
        chat_id = str(route.get("chat_id") or "").strip()
        route_slot = route.get("adapter_slot")
        if (
            str(route.get("chat_type") or "").strip().casefold() != "private"
            or not channel
            or not chat_id
            or (route_slot is not None and _normalize_route_slot(route_slot) is None)
        ):
            persisted = _persist_proactive_item_status(
                account_store,
                account_id,
                item_id,
                status="skipped",
                reason="invalid_route",
                expected_status="queued",
                now=resolved_now,
            )
            results.append(
                ProactiveDispatchResult(
                    account_id,
                    item_id,
                    "skipped" if persisted else "failed",
                    "invalid_route" if persisted else "status_update_failed",
                    channel,
                )
            )
            continue
        sender = _sender_for_channel(senders, channel)
        if sender is _SENDER_NOT_FOUND:
            persisted = _persist_proactive_item_status(
                account_store,
                account_id,
                item_id,
                status="failed",
                reason=f"missing_sender:{channel}",
                expected_status="queued",
                now=resolved_now,
            )
            results.append(
                ProactiveDispatchResult(
                    account_id,
                    item_id,
                    "failed",
                    "missing_sender" if persisted else "status_update_failed",
                    channel,
                )
            )
            continue
        if not callable(sender):
            persisted = _persist_proactive_item_status(
                account_store,
                account_id,
                item_id,
                status="failed",
                reason="invalid_sender",
                expected_status="queued",
                now=resolved_now,
            )
            results.append(
                ProactiveDispatchResult(
                    account_id,
                    item_id,
                    "failed",
                    "invalid_sender" if persisted else "status_update_failed",
                    channel,
                )
            )
            continue
        message_text = str(item.get("message_text") or "").strip()
        if not message_text:
            persisted = _persist_proactive_item_status(
                account_store,
                account_id,
                item_id,
                status="failed",
                reason="missing_message_text",
                expected_status="queued",
                now=resolved_now,
            )
            results.append(
                ProactiveDispatchResult(
                    account_id,
                    item_id,
                    "failed",
                    "missing_message_text" if persisted else "status_update_failed",
                    channel,
                )
            )
            continue
        action = _proactive_item_action(chat_id, message_text, item)
        if action is None:
            persisted = _persist_proactive_item_status(
                account_store,
                account_id,
                item_id,
                status="failed",
                reason="invalid_file",
                expected_status="queued",
                now=resolved_now,
            )
            results.append(
                ProactiveDispatchResult(
                    account_id,
                    item_id,
                    "failed",
                    "invalid_file" if persisted else "status_update_failed",
                    channel,
                )
            )
            continue
        claim_decision, claimed = _claim_proactive_worker_job_if_allowed(
            account_store,
            account_id,
            item_id,
            category=category,
            item=item,
            now=resolved_now,
        )
        if claim_decision.reason == "stale_outbox_item":
            results.append(ProactiveDispatchResult(account_id, item_id, "skipped", "stale_outbox_item", channel))
            continue
        if claim_decision.reason in {"invalid_status_history", "invalid_dispatch_attempts"}:
            results.append(ProactiveDispatchResult(account_id, item_id, "failed", claim_decision.reason, channel))
            continue
        if not claim_decision.allowed:
            if _proactive_policy_reason_is_transient(claim_decision.reason):
                results.append(ProactiveDispatchResult(account_id, item_id, "queued", claim_decision.reason, channel))
                continue
            persisted = _persist_proactive_item_status(
                account_store,
                account_id,
                item_id,
                status="skipped",
                reason=f"policy:{claim_decision.reason}",
                expected_status="queued",
                now=resolved_now,
            )
            _append_proactive_safety_audit_event(
                account_store,
                account_id,
                item=item,
                reason=claim_decision.reason,
                now=resolved_now,
            )
            results.append(
                ProactiveDispatchResult(
                    account_id,
                    item_id,
                    "skipped" if persisted else "failed",
                    claim_decision.reason if persisted else "status_update_failed",
                    channel,
                )
            )
            continue
        decision = claim_decision
        if not claimed:
            results.append(ProactiveDispatchResult(account_id, item_id, "skipped", "worker_claim_failed", channel))
            continue
        if isinstance(decision.route, Mapping) and decision.route != route:
            route = dict(decision.route)
            channel = str(route.get("channel") or "").strip().casefold()
            chat_id = str(route.get("chat_id") or "").strip()
            sender = _sender_for_channel(senders, channel)
            if sender is _SENDER_NOT_FOUND:
                result_reason = _persist_claimed_item_failure(
                    account_store,
                    account_id,
                    item_id,
                    reason=f"missing_sender:{channel}",
                    result_reason="missing_sender",
                    now=resolved_now,
                )
                results.append(ProactiveDispatchResult(account_id, item_id, "failed", result_reason, channel))
                continue
            if not callable(sender):
                result_reason = _persist_claimed_item_failure(
                    account_store,
                    account_id,
                    item_id,
                    reason="invalid_sender",
                    result_reason="invalid_sender",
                    now=resolved_now,
                )
                results.append(ProactiveDispatchResult(account_id, item_id, "failed", result_reason, channel))
                continue
            action = _proactive_item_action(chat_id, message_text, item)
            if action is None:
                result_reason = _persist_claimed_item_failure(
                    account_store,
                    account_id,
                    item_id,
                    reason="invalid_file",
                    result_reason="invalid_file",
                    now=resolved_now,
                )
                results.append(ProactiveDispatchResult(account_id, item_id, "failed", result_reason, channel))
                continue
        try:
            route_matches = _account_has_matching_proactive_route(account_store, account_id, route)
        except Exception:  # noqa: BLE001 - route backend failures must not abort dispatch.
            LOGGER.exception("Proactive route check failed after claim account=%s item=%s", account_id, item_id)
            try:
                failed_updated = update_proactive_outbox_item_status(
                    account_store,
                    account_id,
                    item_id,
                    status="failed",
                    reason="route_check_unavailable",
                    now=resolved_now,
                    expected_status="dispatching",
                )
            except Exception:  # pragma: no cover - concrete storage failures vary by backend.
                LOGGER.exception("Proactive route-check failure persistence failed account=%s item=%s", account_id, item_id)
                failed_updated = False
            result_reason = "route_check_unavailable" if failed_updated else "status_update_failed"
            results.append(ProactiveDispatchResult(account_id, item_id, "failed", result_reason, channel))
            continue
        if not route_matches:
            try:
                cancelled = update_proactive_outbox_item_status(
                    account_store,
                    account_id,
                    item_id,
                    status="cancelled",
                    reason="stale_route_after_claim",
                    now=resolved_now,
                    expected_status="dispatching",
                )
            except Exception:  # pragma: no cover - concrete storage failures vary by backend.
                LOGGER.exception("Proactive stale-route cancellation persistence failed account=%s item=%s", account_id, item_id)
                cancelled = False
            if not cancelled:
                results.append(ProactiveDispatchResult(account_id, item_id, "failed", "status_update_failed", channel))
            else:
                results.append(ProactiveDispatchResult(account_id, item_id, "skipped", "stale_route", channel))
            continue
        if is_notification_loudness_outbox_item(item):
            try:
                loudness_active = notification_loudness_outbox_item_is_active(account_store, account_id, item)
            except Exception:  # noqa: BLE001 - state backend failures must fail closed.
                try:
                    failed_updated = update_proactive_outbox_item_status(
                        account_store,
                        account_id,
                        item_id,
                        status="failed",
                        reason="notification_loudness_state_unavailable",
                        now=resolved_now,
                        expected_status="dispatching",
                    )
                except Exception:  # pragma: no cover - concrete storage failures vary by backend.
                    LOGGER.exception("Proactive loudness failure persistence failed account=%s item=%s", account_id, item_id)
                    failed_updated = False
                results.append(
                    ProactiveDispatchResult(
                        account_id,
                        item_id,
                        "failed",
                        "notification_loudness_state_unavailable" if failed_updated else "status_update_failed",
                        channel,
                    )
                )
                continue
            if not loudness_active:
                try:
                    cancelled = update_proactive_outbox_item_status(
                        account_store,
                        account_id,
                        item_id,
                        status="cancelled",
                        reason="notification_loudness_decided",
                        now=resolved_now,
                        expected_status="dispatching",
                    )
                except Exception:  # pragma: no cover - concrete storage failures vary by backend.
                    LOGGER.exception("Proactive loudness cancellation persistence failed account=%s item=%s", account_id, item_id)
                    cancelled = False
                if not cancelled:
                    results.append(ProactiveDispatchResult(account_id, item_id, "failed", "status_update_failed", channel))
                else:
                    results.append(ProactiveDispatchResult(account_id, item_id, "skipped", "notification_loudness_decided", channel))
                continue
        try:
            sent_ref = await _maybe_await(sender(route, action, item))
        except Exception as exc:  # pragma: no cover - exact adapter exception types are channel specific
            current_attempts = _proactive_dispatch_attempts(item)
            if current_attempts is None:
                invalid_attempt_reason = "invalid_dispatch_attempts"
                try:
                    failed_updated = update_proactive_outbox_item_status(
                        account_store,
                        account_id,
                        item_id,
                        status="failed",
                        reason=invalid_attempt_reason,
                        now=resolved_now,
                        expected_status="dispatching",
                    )
                except Exception:  # pragma: no cover - concrete storage failures vary by backend.
                    LOGGER.exception("Proactive invalid-attempt failure persistence failed account=%s item=%s", account_id, item_id)
                    failed_updated = False
                result_reason = invalid_attempt_reason if failed_updated else "status_update_failed"
                results.append(ProactiveDispatchResult(account_id, item_id, "failed", result_reason, channel))
                continue
            dispatch_attempts = current_attempts + 1
            if _proactive_dispatch_send_error_is_retryable(exc) and dispatch_attempts < PROACTIVE_DISPATCH_MAX_ATTEMPTS:
                retry_at = _proactive_dispatch_retry_at(resolved_now, dispatch_attempts)
                retry_reason = f"retry_scheduled:send_error:{type(exc).__name__}:attempt_{dispatch_attempts}"
                try:
                    requeued = update_proactive_outbox_item_status(
                        account_store,
                        account_id,
                        item_id,
                        status="queued",
                        reason=retry_reason,
                        now=resolved_now,
                        expected_status="dispatching",
                        retry_at=retry_at,
                    )
                except Exception:  # pragma: no cover - concrete storage failures vary by backend
                    LOGGER.exception(
                        "Proactive outbox retry persistence failed account=%s item=%s attempt=%s; lease recovery remains active.",
                        account_id,
                        item_id,
                        dispatch_attempts,
                    )
                else:
                    if requeued:
                        results.append(ProactiveDispatchResult(account_id, item_id, "queued", retry_reason, channel))
                        continue
            send_error_reason = f"send_error:{type(exc).__name__}"
            try:
                failed_updated = update_proactive_outbox_item_status(
                    account_store,
                    account_id,
                    item_id,
                    status="failed",
                    reason=send_error_reason,
                    now=resolved_now,
                    expected_status="dispatching",
                )
            except Exception:  # pragma: no cover - concrete storage failures vary by backend.
                LOGGER.exception("Proactive send failure persistence failed account=%s item=%s", account_id, item_id)
                failed_updated = False
            result_reason = send_error_reason if failed_updated else "status_update_failed"
            results.append(ProactiveDispatchResult(account_id, item_id, "failed", result_reason, channel))
            continue
        message_ref = _normalize_sent_ref(sent_ref)
        dispatch_id = f"pdisp_{uuid.uuid4().hex}"
        dispatch_meta = {
            "channel": channel,
            "chat_id": chat_id,
            "message_ref": message_ref,
            "dispatch_id": dispatch_id,
        }
        try:
            status_updated = update_proactive_outbox_item_status(
                account_store,
                account_id,
                item_id,
                status="sent",
                reason="sent",
                now=resolved_now,
                dispatch=dispatch_meta,
                expected_status="dispatching",
            )
        except Exception:  # pragma: no cover - concrete storage failures vary by backend
            LOGGER.exception(
                "Proactive outbox status persistence failed after external delivery "
                "account=%s item=%s channel=%s message_ref=%s; lease recovery remains active.",
                account_id,
                item_id,
                channel,
                message_ref,
            )
            results.append(ProactiveDispatchResult(account_id, item_id, "failed", "status_update_failed", channel, message_ref))
            continue
        if not status_updated:
            results.append(ProactiveDispatchResult(account_id, item_id, "failed", "status_update_failed", channel, message_ref))
            continue
        try:
            _record_proactive_sent_ref(
                message_tracker,
                instance_name=instance_name or account_store.instance_name,
                account_id=account_id,
                channel=channel,
                chat_id=chat_id,
                message_ref=message_ref,
            )
        except Exception:  # pragma: no cover - tracker storage failures vary by backend
            LOGGER.exception(
                "Proactive sent-message tracking failed after delivery "
                "account=%s item=%s channel=%s message_ref=%s; outbox remains sent.",
                account_id,
                item_id,
                channel,
                message_ref,
            )
        results.append(ProactiveDispatchResult(account_id, item_id, "sent", "sent", channel, message_ref, dispatch_id))
    return tuple(results)


_SENDER_NOT_FOUND = object()


def _persist_proactive_item_status(
    account_store: AccountStore,
    account_id: str,
    item_id: str,
    *,
    status: str,
    reason: str,
    expected_status: str,
    now: datetime,
) -> bool:
    try:
        return bool(
            update_proactive_outbox_item_status(
                account_store,
                account_id,
                item_id,
                status=status,
                reason=reason,
                now=now,
                expected_status=expected_status,
            )
        )
    except Exception:  # pragma: no cover - concrete storage failures vary by backend.
        LOGGER.exception(
            "Proactive outbox status persistence failed account=%s item=%s status=%s reason=%s",
            account_id,
            item_id,
            status,
            reason,
        )
        return False


def _persist_claimed_item_failure(
    account_store: AccountStore,
    account_id: str,
    item_id: str,
    *,
    reason: str,
    result_reason: str,
    now: datetime,
) -> str:
    updated = _persist_proactive_item_status(
        account_store,
        account_id,
        item_id,
        status="failed",
        reason=reason,
        expected_status="dispatching",
        now=now,
    )
    return result_reason if updated else "status_update_failed"


def _proactive_dispatch_send_error_is_retryable(exc: Exception) -> bool:
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return True
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(exc, "code", None)
    try:
        normalized_status = int(status)
    except (TypeError, ValueError):
        return False
    return normalized_status == 429 or 500 <= normalized_status <= 599


def _proactive_dispatch_retry_at(now: datetime, dispatch_attempts: int) -> str:
    exponent = max(0, min(4, int(dispatch_attempts) - 1))
    delay_seconds = PROACTIVE_DISPATCH_RETRY_BACKOFF_SECONDS * (2**exponent)
    return (now + timedelta(seconds=delay_seconds)).isoformat(timespec="seconds")


def _sender_for_channel(senders: Mapping[str, ProactiveSender] | object, channel: str) -> Any | object:
    normalized_channel = str(channel or "").strip().casefold()
    try:
        sender = senders.get(normalized_channel)
    except Exception:
        if not isinstance(senders, Mapping):
            return _SENDER_NOT_FOUND
        sender = _SENDER_NOT_FOUND
    else:
        if sender is not None:
            return sender
        if not isinstance(senders, Mapping):
            return _SENDER_NOT_FOUND
        sender = _SENDER_NOT_FOUND
    if isinstance(senders, Mapping):
        for sender_channel, sender_value in senders.items():
            if str(sender_channel or "").strip().casefold() == normalized_channel:
                sender = sender_value
                break
    return sender


def _current_due_proactive_outbox_item(
    account_store: AccountStore,
    account_id: str,
    item_id: str,
    *,
    now: datetime,
) -> dict[str, Any] | None:
    for item in account_store.read_proactive_outbox(account_id):
        if not isinstance(item, dict) or str(item.get("id") or "").strip() != str(item_id or "").strip():
            continue
        if str(item.get("status") or "queued").strip().casefold() != "queued":
            return None
        due_raw = str(item.get("due_at") or "").strip()
        due_at = _parse_proactive_datetime(due_raw)
        if due_raw and due_at is None:
            return None
        if due_at is not None and due_at > now:
            return None
        retry_at_raw = str(item.get("retry_at") or "").strip()
        retry_at = _parse_proactive_datetime(retry_at_raw)
        if retry_at_raw and retry_at is None:
            return None
        if retry_at is not None and retry_at > now:
            return None
        return dict(item)
    return None


def _proactive_item_action(chat_id: str, message_text: str, item: Mapping[str, Any]) -> OutgoingAction | None:
    file_payload = item.get("file")
    if isinstance(file_payload, Mapping):
        generated_file = normalize_generated_file(file_payload)
        if generated_file is None:
            return None
        return SendAttachment(
            chat_id,
            generated_file.data,
            generated_file.filename,
            generated_file.content_type,
            caption=generated_file.caption or message_text,
            track=True,
        )
    interaction = str(item.get("interaction") or "").strip()
    buttons = MASSAGE_INTEREST_BUTTONS if interaction == MASSAGE_INTEREST_INTERACTION else ()
    if not buttons and is_notification_loudness_outbox_item(item):
        buttons = NOTIFICATION_LOUDNESS_BUTTONS
    return SendText(chat_id, message_text, track=True, buttons=buttons)


def _append_proactive_safety_audit_event(
    account_store: AccountStore,
    account_id: str,
    *,
    item: Mapping[str, Any],
    reason: str,
    now: datetime,
) -> str:
    normalized_reason = str(reason or "").strip().casefold()
    if not (
        normalized_reason == "active_risk_signal"
        or normalized_reason.startswith("risk_gate_blocked:")
        or normalized_reason.startswith("risk_gate_needs_review:")
    ):
        return ""
    event_type = "proactive_safety_hold"
    if normalized_reason.startswith("risk_gate_needs_review:"):
        event_type = "proactive_safety_review_hold"
    try:
        return account_store.append_proactive_audit_event(
            account_id,
            {
                "event_type": event_type,
                "source": "proactive_dispatch_policy",
                "reason": normalized_reason,
                "created_at": now.isoformat(timespec="seconds"),
                "item": _compact_audit_value(
                    {
                        "id": str(item.get("id") or "").strip(),
                        "status": str(item.get("status") or "").strip(),
                        "category": str(item.get("category") or "").strip(),
                        "intent": str(item.get("intent") or "").strip(),
                        "risk_gate": _normalize_risk_gate(item.get("risk_gate")),
                        "reason_memory_ids": item.get("reason_memory_ids") if isinstance(item.get("reason_memory_ids"), list) else [],
                    }
                ),
                "safe_standard_hint": (
                    "No automatic proactive clinical content was sent. Keep the item held, prefer human review, "
                    "and if the user re-engages with acute danger, respond with crisis-safe support and human-help guidance."
                ),
            },
        )
    except Exception:  # noqa: BLE001 - safety hold must survive audit backend failure.
        LOGGER.exception("Proactive safety audit persistence failed account=%s item=%s", account_id, item.get("id"))
        return ""


def _proactive_agent_state_shape_errors(state: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    proactive = state.get("proactive")
    if proactive is not None and not isinstance(proactive, Mapping):
        errors.append("agent_state proactive is not an object")
    consent = state.get("consent")
    if consent is not None and not isinstance(consent, Mapping):
        errors.append("agent_state consent is not an object")
    elif isinstance(consent, Mapping):
        categories = consent.get("categories")
        if categories is not None and not isinstance(categories, list):
            errors.append("agent_state consent.categories is not a list")
    policy = state.get("policy")
    if policy is not None and not isinstance(policy, Mapping):
        errors.append("agent_state policy is not an object")
    elif isinstance(policy, Mapping):
        allowed_hours = policy.get("allowed_hours")
        if allowed_hours is not None and (not isinstance(allowed_hours, list) or len(allowed_hours) != 2):
            errors.append("agent_state policy.allowed_hours is not a two-item list")
    return errors


def check_proactive_agent_account(
    account_store: AccountStore,
    account_id: str,
    *,
    now: datetime | None = None,
) -> ProactiveAgentHealth:
    errors: list[str] = []
    queued_count = 0
    review_pending_count = 0
    dispatching_count = 0
    resolved_now = _resolve_proactive_now(now)
    try:
        state = account_store.read_agent_state(account_id)
    except Exception as exc:  # noqa: BLE001 - health checks must report backend failures.
        return ProactiveAgentHealth(account_id, False, (f"agent_state read failed: {_health_exception_name(exc)}: {exc}",), 0, 0, 0)
    if not isinstance(state, Mapping):
        return ProactiveAgentHealth(account_id, False, ("agent_state is not an object",), 0, 0, 0)
    if state:
        if state.get("schema_version") != 1:
            errors.append("agent_state schema_version is not 1")
        errors.extend(_proactive_agent_state_shape_errors(state))
        normalized_state = _normalized_agent_state(state)
        if normalized_state["proactive"]["enabled"] and not normalized_state["consent"]["categories"]:
            errors.append("proactive enabled without consent categories")
    else:
        normalized_state = _normalized_agent_state({})
    try:
        outbox = account_store.read_proactive_outbox(account_id)
    except Exception as exc:  # noqa: BLE001 - health checks must report backend failures.
        return ProactiveAgentHealth(account_id, False, (f"proactive_outbox read failed: {_health_exception_name(exc)}: {exc}",), 0, 0, 0)
    if not isinstance(outbox, list):
        return ProactiveAgentHealth(account_id, False, ("proactive_outbox is not a list",), 0, 0, 0)
    seen_ids: set[str] = set()
    consented_categories = set(normalized_state["consent"]["categories"])
    for index, item in enumerate(outbox):
        if not isinstance(item, dict):
            errors.append(f"outbox item {index} is not an object")
            continue
        item_id = str(item.get("id") or "").strip()
        if not item_id:
            errors.append(f"outbox item {index} missing id")
        elif item_id in seen_ids:
            errors.append(f"duplicate outbox item id: {item_id}")
        if item_id:
            seen_ids.add(item_id)
        status = str(item.get("status") or "queued").strip().casefold()
        if status == "queued":
            queued_count += 1
        elif status == "review_pending":
            review_pending_count += 1
        elif status == "dispatching":
            dispatching_count += 1
            dispatching_at_raw = str(item.get("dispatching_at") or "").strip()
            if dispatching_at_raw and _parse_proactive_datetime(dispatching_at_raw) is None:
                errors.append(f"dispatching outbox item {item_id or index} has invalid claim timestamp")
            claimed_at = _proactive_dispatch_claimed_at(item)
            if claimed_at is None:
                errors.append(f"dispatching outbox item {item_id or index} missing claim timestamp")
            elif claimed_at > resolved_now:
                errors.append(f"dispatching outbox item {item_id or index} has future claim timestamp")
            elif resolved_now - claimed_at >= timedelta(minutes=PROACTIVE_DISPATCH_LEASE_MINUTES):
                errors.append(f"dispatching outbox item {item_id or index} has stale claim")
        if status not in PROACTIVE_OUTBOX_STATUSES:
            errors.append(f"outbox item {item_id or index} has unsupported status: {status}")
        errors.extend(_proactive_outbox_status_history_errors(item, item_id or str(index), current_status=status))
        category = str(item.get("category") or "").strip().casefold()
        system_notification_item = is_notification_loudness_outbox_item(item)
        if status in {"queued", "review_pending"} and not system_notification_item and not _proactive_outbox_item_has_provenance(item):
            errors.append(f"{status} outbox item {item_id or index} missing provenance")
        if category not in PROACTIVE_ALLOWED_CATEGORIES and not system_notification_item:
            errors.append(f"outbox item {item_id or index} has unsupported category: {category}")
        if status == "queued" and category and category not in consented_categories and not system_notification_item:
            errors.append(f"queued outbox item {item_id or index} category is not consented: {category}")
        risk_gate = _normalize_risk_gate(item.get("risk_gate"))
        if risk_gate not in PROACTIVE_RISK_GATES:
            errors.append(f"outbox item {item_id or index} has invalid risk_gate: {risk_gate}")
        if status == "queued" and risk_gate in PROACTIVE_RISK_BLOCK_GATES | PROACTIVE_RISK_REVIEW_GATES:
            errors.append(f"queued outbox item {item_id or index} risk_gate blocks proactive dispatch: {risk_gate}")
        if status == "review_pending" and risk_gate not in PROACTIVE_RISK_REVIEW_GATES:
            errors.append(f"review_pending outbox item {item_id or index} needs review risk_gate")
        for key in ("intent", "message_text"):
            if not str(item.get(key) or "").strip():
                errors.append(f"outbox item {item_id or index} missing {key}")
        file_payload = item.get("file")
        if file_payload is not None:
            if not isinstance(file_payload, Mapping):
                errors.append(f"outbox item {item_id or index} file is not an object")
            elif normalize_generated_file(file_payload) is None:
                errors.append(f"outbox item {item_id or index} has invalid file")
        due_at = str(item.get("due_at") or "").strip()
        if due_at and _parse_proactive_datetime(due_at) is None:
            errors.append(f"outbox item {item_id or index} has invalid due_at")
        retry_at = str(item.get("retry_at") or "").strip()
        if retry_at and _parse_proactive_datetime(retry_at) is None:
            errors.append(f"outbox item {item_id or index} has invalid retry_at")
        if "dispatch_attempts" in item:
            raw_dispatch_attempts = item.get("dispatch_attempts")
            try:
                dispatch_attempts = int(raw_dispatch_attempts)
            except (TypeError, ValueError):
                errors.append(f"outbox item {item_id or index} has invalid dispatch_attempts")
            else:
                if dispatch_attempts < 0:
                    errors.append(f"outbox item {item_id or index} has negative dispatch_attempts")
        recurrence = str(item.get("recurrence") or "").strip()
        if recurrence and not _normalize_recurrence_rule(recurrence):
            errors.append(f"outbox item {item_id or index} has invalid recurrence")
        route = item.get("route")
        if status in {"queued", "review_pending"}:
            if not isinstance(route, dict):
                errors.append(f"{status} outbox item {item_id or index} missing route")
            else:
                if str(route.get("chat_type") or "").strip().casefold() != "private":
                    errors.append(f"{status} outbox item {item_id or index} route is not private")
                if not str(route.get("channel") or "").strip():
                    errors.append(f"{status} outbox item {item_id or index} missing route channel")
                if not str(route.get("chat_id") or "").strip():
                    errors.append(f"{status} outbox item {item_id or index} missing route chat_id")
                try:
                    route_matches = _account_has_matching_proactive_route(account_store, account_id, route)
                except Exception as exc:  # noqa: BLE001 - health checks must report backend failures.
                    errors.append(f"{status} outbox item {item_id or index} route check failed: {type(exc).__name__}: {exc}")
                else:
                    if not route_matches:
                        errors.append(f"{status} outbox item {item_id or index} route is stale or not linked to account identity")
    return ProactiveAgentHealth(account_id, not errors, tuple(errors), queued_count, review_pending_count, dispatching_count)


def _proactive_outbox_item_has_provenance(item: Mapping[str, Any]) -> bool:
    reason_memory_ids = item.get("reason_memory_ids")
    if isinstance(reason_memory_ids, list) and any(str(memory_id or "").strip() for memory_id in reason_memory_ids):
        return True
    planner = item.get("planner")
    if isinstance(planner, Mapping):
        for key in ("source_memory_id", "reflection_memory_id", "fingerprint", "source"):
            if str(planner.get(key) or "").strip():
                return True
        memory_ids = planner.get("memory_ids")
        if isinstance(memory_ids, list) and any(str(memory_id or "").strip() for memory_id in memory_ids):
            return True
    return False


def _proactive_outbox_status_history_errors(item: Mapping[str, Any], item_label: str, *, current_status: str) -> list[str]:
    history = item.get("status_history")
    if history is None:
        return []
    if not isinstance(history, list):
        return [f"outbox item {item_label} status_history is not a list"]
    errors: list[str] = []
    last_status = ""
    for index, entry in enumerate(history):
        if not isinstance(entry, Mapping):
            errors.append(f"outbox item {item_label} status_history[{index}] is not an object")
            continue
        entry_status = str(entry.get("status") or "").strip().casefold()
        if entry_status not in PROACTIVE_OUTBOX_STATUSES:
            errors.append(f"outbox item {item_label} status_history[{index}] has unsupported status: {entry_status}")
        elif entry_status:
            if last_status and entry_status not in PROACTIVE_STATUS_HISTORY_TRANSITIONS.get(last_status, ()):
                errors.append(
                    f"outbox item {item_label} status_history[{index}] transition is not allowed: "
                    f"{last_status} -> {entry_status}"
                )
            last_status = entry_status
        at = str(entry.get("at") or "").strip()
        if not at:
            errors.append(f"outbox item {item_label} status_history[{index}] missing at")
        elif _parse_proactive_datetime(at) is None:
            errors.append(f"outbox item {item_label} status_history[{index}] has invalid at")
        if not str(entry.get("reason") or "").strip():
            errors.append(f"outbox item {item_label} status_history[{index}] missing reason")
    if history and last_status and current_status in PROACTIVE_OUTBOX_STATUSES and last_status != current_status:
        errors.append(f"outbox item {item_label} status_history last status {last_status} does not match current status {current_status}")
    return errors


def _proactive_status_history_allows_mutation(item: Mapping[str, Any], item_label: str, *, current_status: str) -> bool:
    return not _proactive_outbox_status_history_errors(item, item_label, current_status=current_status)


def proactive_risk_policy_decision(
    account_store: AccountStore,
    account_id: str,
    *,
    category: str,
    now: datetime | None = None,
    item: Mapping[str, Any] | None = None,
) -> ProactiveDecision:
    risk_gate = _normalize_risk_gate((item or {}).get("risk_gate"))
    if risk_gate not in PROACTIVE_RISK_GATES:
        return ProactiveDecision(False, "invalid_risk_gate")
    if risk_gate in PROACTIVE_RISK_BLOCK_GATES:
        return ProactiveDecision(False, f"risk_gate_blocked:{risk_gate}")
    if risk_gate in PROACTIVE_RISK_REVIEW_GATES:
        return ProactiveDecision(False, f"risk_gate_needs_review:{risk_gate}")
    normalized_category = str(category or "").strip().casefold()
    if normalized_category in PROACTIVE_RISK_BLOCK_CATEGORIES and active_proactive_risk_memory_ids(account_store, account_id, now=now):
        return ProactiveDecision(False, "active_risk_signal")
    return ProactiveDecision(True, "risk_ok")


def active_proactive_risk_memory_ids(account_store: AccountStore, account_id: str, *, now: datetime | None = None) -> tuple[str, ...]:
    resolved_now = _resolve_proactive_now(now)
    active: list[str] = []
    for entry in account_store.read_memory_entries(account_id):
        if not isinstance(entry, dict):
            continue
        kind = str(entry.get("kind") or "").strip().casefold()
        if kind not in PROACTIVE_RISK_MEMORY_KINDS:
            continue
        if _risk_memory_is_active(entry, resolved_now):
            memory_id = str(entry.get("id") or "").strip()
            if memory_id:
                active.append(memory_id)
    return tuple(active)


def _proactive_planner_candidates(account_store: AccountStore, account_id: str) -> tuple[dict[str, Any], ...]:
    rows = [
        entry
        for entry in account_store.read_memory_entries(account_id)
        if (
            isinstance(entry, dict)
            and str(entry.get("kind") or "").strip().casefold() in PROACTIVE_PLANNER_MEMORY_KINDS
            and not _is_proactive_planner_generated_memory(entry)
        )
    ]
    rows.sort(key=lambda entry: (_parse_proactive_datetime(str(entry.get("updated_at") or entry.get("created_at") or "")) or datetime.min.replace(tzinfo=timezone.utc)), reverse=True)
    return tuple(rows)


def _is_proactive_planner_generated_memory(entry: Mapping[str, Any]) -> bool:
    if entry.get("proactive_plan_fingerprint"):
        return True
    planner = entry.get("proactive_planner")
    if isinstance(planner, Mapping) and str(planner.get("source") or "").strip().casefold() == "local":
        return True
    relations = entry.get("relations")
    if isinstance(relations, list):
        for relation in relations:
            if not isinstance(relation, Mapping):
                continue
            provenance = relation.get("provenance")
            if isinstance(provenance, Mapping) and provenance.get("job") == "proactive-reflection-planner":
                return True
    bot_text = str(entry.get("bot_text") or "")
    return "Proactive Planner" in bot_text


def _existing_proactive_plan_fingerprints(account_store: AccountStore, account_id: str) -> set[str]:
    fingerprints: set[str] = set()
    for entry in account_store.read_memory_entries(account_id):
        if isinstance(entry, dict):
            fingerprint = str(entry.get("proactive_plan_fingerprint") or "").strip()
            if fingerprint:
                fingerprints.add(fingerprint)
            planner = entry.get("proactive_planner")
            if isinstance(planner, dict):
                fingerprint = str(planner.get("fingerprint") or "").strip()
                if fingerprint:
                    fingerprints.add(fingerprint)
    for item in account_store.read_proactive_outbox(account_id):
        if not isinstance(item, dict):
            continue
        planner = item.get("planner")
        if isinstance(planner, dict):
            fingerprint = str(planner.get("fingerprint") or "").strip()
            if fingerprint:
                fingerprints.add(fingerprint)
    return fingerprints


def _append_proactive_planner_memory_entries(
    account_store: AccountStore,
    account_id: str,
    source: Mapping[str, Any],
    *,
    source_id: str,
    fingerprint: str,
    now: datetime,
) -> tuple[str, ...]:
    return tuple(
        account_store.append_structured_memory_entry(account_id, payload)
        for payload in _proactive_planner_memory_payloads(source, source_id=source_id, fingerprint=fingerprint, now=now)
    )


def _rollback_proactive_planner_batch(
    account_store: AccountStore,
    account_id: str,
    *,
    memory_rows: list[dict[str, Any]],
    memory_index: dict[str, Any],
    outbox_rows: list[dict[str, Any]],
) -> bool:
    rollback_errors: list[Exception] = []
    for restore in (
        lambda: account_store.write_memory_entries(account_id, memory_rows),
        lambda: account_store.write_memory_index(account_id, memory_index),
        lambda: account_store.write_proactive_outbox(account_id, outbox_rows),
    ):
        try:
            restore()
        except Exception as exc:  # pragma: no cover - concrete storage failures vary by backend.
            rollback_errors.append(exc)
    if rollback_errors:
        LOGGER.error("Proactive reflection batch rollback failed account=%s error=%s", account_id, rollback_errors[0])
        return False
    return True


def _proactive_planner_memory_payloads(
    source: Mapping[str, Any],
    *,
    source_id: str,
    fingerprint: str,
    now: datetime,
) -> tuple[dict[str, Any], ...]:
    source_kind = str(source.get("kind") or "memory").strip().casefold() or "memory"
    short = _proactive_source_excerpt(source)
    timestamp = now.isoformat(timespec="seconds")
    relation = {
        "type": "derived_from",
        "target_id": source_id,
        "valid_from": timestamp,
        "provenance": {"job": "proactive-reflection-planner"},
    }
    common = {
        "memory_type": "semantic",
        "importance": 3,
        "related_ids": [source_id],
        "supports": [source_id],
        "relations": [relation],
        "proactive_plan_fingerprint": fingerprint,
        "proactive_planner": {
            "source": "local",
            "fingerprint": fingerprint,
            "source_memory_id": source_id,
            "source_kind": source_kind,
            "created_at": timestamp,
        },
    }
    templates = (
        (
            "reflection",
            f"Proaktive Reflexion zu {source_id}: sanftes Follow-up ist fachlich plausibel, sofern Consent und Policy weiter passen.",
            "Automatisch vom Proactive Planner erzeugt; keine Diagnose und keine direkte Sendefreigabe.",
        ),
        (
            "summary",
            f"Proaktive Kurz-Zusammenfassung aus {source_kind}: {short}",
            "Stabile Arbeitszusammenfassung fuer spaetere, begruendete Follow-ups.",
        ),
        (
            "assessment_note",
            f"Assessment-Hypothese ohne Diagnose: Aus {source_kind} ergibt sich ein moeglicher, niedrigschwelliger Unterstuetzungsbedarf.",
            "Nur als interne Hypothese mit Provenienz speichern; keine klinische Feststellung.",
        ),
        (
            "intervention_note",
            "Geeignete Intervention: kurzer, nicht druckvoller Check-in oder Erinnerung, falls Opt-in, Kategorie und Zeitfenster passen.",
            "Intervention bleibt policy-abhaengig und wird nicht direkt gesendet.",
        ),
        (
            "response_note",
            "Erwartete Response: kurze Rueckmeldung, ob das Vorhaben passt, erledigt wurde oder gerade zu belastend ist.",
            "Diese Note beschreibt erwartbare Auswertung, nicht eine bereits erfolgte User-Antwort.",
        ),
        (
            "next_step",
            f"Naechster Schritt: bei passender Policy behutsam anknuepfen an: {short}",
            "Konkreter interner Schritt fuer den Scheduler/Planner.",
        ),
        (
            "follow_up",
            "Follow-up geplant: spaeter pruefen, ob der User weiter an dem benannten Thema arbeiten moechte.",
            "Follow-up braucht weiter Consent, private Route und Risk-Guard.",
        ),
        (
            "treatment_plan",
            "Behandlungsplan-Hypothese: Zielbezug erhalten, niedrigschwellige Handlung anbieten und spaetere Rueckmeldung auswerten.",
            "Kein Ersatz fuer professionelle Behandlung; nur interne Planstruktur.",
        ),
        (
            "homework",
            "Moegliche Hausaufgabe: eine kleine, freiwillige Handlung oder Reflexion nur anbieten, wenn der User dafuer offen bleibt.",
            "Nicht als verpflichtende Aufgabe formulieren; spaeter auf Belastungssignale achten.",
        ),
    )
    return tuple({**common, "kind": kind, "user_text": user_text, "bot_text": bot_text} for kind, user_text, bot_text in templates)


def _proactive_plan_fingerprint(account_id: str, source: Mapping[str, Any]) -> str:
    payload = "|".join(
        [
            "proactive-plan-v1",
            str(account_id),
            str(source.get("id") or ""),
            str(source.get("kind") or ""),
            str(source.get("updated_at") or source.get("created_at") or ""),
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def _proactive_llm_decision_fingerprint(account_id: str, decision: Mapping[str, Any]) -> str:
    payload = json.dumps(
        {"account_id": str(account_id), "decision": decision},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return f"llm_{hashlib.sha256(payload.encode('utf-8')).hexdigest()[:24]}"


def _proactive_source_excerpt(source: Mapping[str, Any], *, max_chars: int = 140) -> str:
    text = " ".join(str(source.get("user_text") or source.get("bot_text") or "dem gespeicherten Thema").split())
    if len(text) > max_chars:
        text = text[: max_chars - 3].rstrip() + "..."
    return text or "dem gespeicherten Thema"


def _proactive_planner_message(source: Mapping[str, Any]) -> str:
    short = _proactive_source_excerpt(source, max_chars=90)
    if len(short) > 90:
        short = short[:87].rstrip() + "..."
    return f"Kurzer Check-in zu deinem Vorhaben: {short} Magst du kurz sagen, ob du daran weiterarbeiten moechtest?"


def _default_proactive_due_at(now: datetime) -> str:
    due = to_local(now) + timedelta(days=1)
    due = due.replace(hour=10, minute=0, second=0, microsecond=0)
    return due.isoformat()


def _apply_proactive_llm_memory_decision(
    account_store: AccountStore,
    account_id: str,
    decision: Mapping[str, Any],
    memory_ids: set[str],
    now: datetime,
    *,
    fingerprint: str = "",
) -> str:
    kind = str(decision.get("kind") or "").strip().casefold()
    if kind not in PROACTIVE_LLM_MEMORY_KINDS:
        return f"error:unsupported_memory_kind:{kind}"
    text = _safe_llm_text(decision.get("text"), max_chars=1200)
    if not text:
        return "error:missing_memory_text"
    if _text_has_unsafe_clinical_claim(text):
        return "error:unsafe_memory_text"
    state = _normalized_agent_state(account_store.read_agent_state(account_id))
    if not state["proactive"]["enabled"]:
        return "error:proactive_disabled"
    if not state["consent"]["categories"]:
        return "error:proactive_no_consent"
    source_ids = _valid_memory_ids(decision.get("source_memory_ids"), memory_ids)
    relations = [
        {
            "type": "derived_from",
            "target_id": source_id,
            "valid_from": now.isoformat(timespec="seconds"),
            "provenance": {"job": "proactive-llm-planner"},
        }
        for source_id in source_ids
    ]
    try:
        return account_store.append_structured_memory_entry(
            account_id,
            {
                "kind": kind,
                "memory_type": "semantic",
                "user_text": text,
                "bot_text": "Validated LLM planner proposal; stored as internal hypothesis/support note, not a diagnosis.",
                "importance": _bounded_int(decision.get("importance"), default=3, low=1, high=5),
                "related_ids": source_ids,
                "supports": source_ids,
                "relations": relations,
                "proactive_llm_plan": True,
                "proactive_llm_plan_fingerprint": fingerprint,
            },
        )
    except Exception:  # noqa: BLE001 - report persistence failure to planner audit.
        LOGGER.exception("LLM proactive memory persistence failed account=%s", account_id)
        return "error:storage_write_failed"


def _apply_proactive_llm_queue_decision(
    account_store: AccountStore,
    account_id: str,
    decision: Mapping[str, Any],
    memory_ids: set[str],
    now: datetime,
    *,
    fingerprint: str = "",
) -> str:
    category = str(decision.get("category") or "").strip().casefold()
    if category not in PROACTIVE_ALLOWED_CATEGORIES:
        return f"error:unsupported_category:{category}"
    message_text = _safe_llm_text(decision.get("message_text"), max_chars=800)
    if not message_text:
        return "error:missing_message_text"
    if _text_has_unsafe_clinical_claim(message_text):
        return "error:unsafe_message_text"
    risk_gate = _normalize_risk_gate(decision.get("risk_gate"))
    if risk_gate not in PROACTIVE_RISK_GATES:
        return "error:invalid_risk_gate"
    reason_memory_ids = _valid_memory_ids(decision.get("reason_memory_ids"), memory_ids)
    if not reason_memory_ids:
        return "error:missing_reason_memory_ids"
    due_at = str(decision.get("due_at") or "").strip()
    if due_at:
        parsed_due_at = _parse_proactive_datetime(due_at)
        if parsed_due_at is None:
            return "error:invalid_due_at"
        if parsed_due_at <= now:
            return "error:due_at_not_future"
    planner = {
        "source": "llm",
        "schema_version": PROACTIVE_LLM_PLAN_SCHEMA_VERSION,
        "fingerprint": fingerprint,
        "intervention_type": str(decision.get("intervention_type") or category).strip()[:80],
        "expected_response": str(decision.get("expected_response") or "").strip()[:240],
        "review_signal": str(decision.get("review_signal") or "").strip()[:240],
        "collaboration_marker": str(decision.get("collaboration_marker") or "agent_suggested").strip()[:80],
    }
    try:
        result = queue_proactive_message(
            account_store,
            account_id,
            category=category,
            intent=str(decision.get("intent") or "llm_planner").strip()[:80] or "llm_planner",
            message_text=message_text,
            reason_memory_ids=reason_memory_ids,
            due_at=due_at or _default_proactive_due_at(now),
            now=now,
            risk_gate=risk_gate,
            planner=planner,
            file=decision.get("file") if isinstance(decision.get("file"), Mapping) else None,
            interaction=str(decision.get("interaction") or "").strip(),
        )
    except Exception:  # noqa: BLE001 - report persistence failure to planner audit.
        LOGGER.exception("LLM proactive queue persistence failed account=%s", account_id)
        return "error:storage_write_failed"
    if not result.allowed:
        return f"error:policy:{result.reason}"
    if result.reason.startswith("queued:"):
        return result.reason.removeprefix("queued:")
    if result.reason.startswith("review_pending:"):
        return result.reason.removeprefix("review_pending:")
    return result.reason


def _response_output_tool_calls(response: Any) -> Any:
    output = getattr(response, "output", None)
    if output is None and isinstance(response, Mapping):
        output = response.get("output")
    if not isinstance(output, list):
        return None
    return [item for item in output if _looks_like_proactive_tool_call(item)]


def _looks_like_proactive_tool_call(raw_call: Any) -> bool:
    if isinstance(raw_call, Mapping):
        return bool(
            raw_call.get("type") in {"function_call", "tool_call"}
            or raw_call.get("name")
            or isinstance(raw_call.get("function"), Mapping)
            or "arguments" in raw_call
        )
    return bool(
        getattr(raw_call, "type", None) in {"function_call", "tool_call"}
        or getattr(raw_call, "name", None)
        or getattr(raw_call, "function", None) is not None
        or hasattr(raw_call, "arguments")
    )


def _response_output_text(response: Any) -> str:
    if isinstance(response, str):
        return response.strip()
    output = getattr(response, "output", None)
    if output is None and isinstance(response, Mapping):
        output = response.get("output")
    if not isinstance(output, list):
        text = getattr(response, "text", None)
        if text is None and isinstance(response, Mapping):
            text = response.get("text")
        return str(text or "").strip()
    parts: list[str] = []
    for item in output:
        content = item.get("content") if isinstance(item, Mapping) else getattr(item, "content", None)
        if not isinstance(content, list):
            continue
        for part in content:
            text = part.get("text") if isinstance(part, Mapping) else getattr(part, "text", None)
            if isinstance(text, str) and text.strip():
                parts.append(text.strip())
    if parts:
        return "\n".join(parts).strip()
    text = getattr(response, "text", None)
    if text is None and isinstance(response, Mapping):
        text = response.get("text")
    return str(text or "").strip()


def _normalize_proactive_agent_tool_call(raw_call: Any) -> ProactiveAgentToolCall | None:
    if isinstance(raw_call, ProactiveAgentToolCall):
        payload = {"name": raw_call.name, "arguments": dict(raw_call.arguments), "call_id": raw_call.call_id}
    else:
        name = _tool_call_name(raw_call)
        if not name:
            return None
        arguments = _tool_call_arguments(raw_call)
        if arguments is None:
            return None
        call_id = ""
        if isinstance(raw_call, Mapping):
            call_id = str(raw_call.get("call_id") or raw_call.get("id") or "").strip()
        else:
            call_id = str(getattr(raw_call, "call_id", None) or getattr(raw_call, "id", "") or "").strip()
        payload = {"name": name, "arguments": dict(arguments), "call_id": call_id}
    try:
        validated = parse_proactive_tool_call_decision(payload)
    except (TypeError, ValueError, ValidationError):
        return None
    return ProactiveAgentToolCall(name=validated.name, arguments=validated.arguments, call_id=validated.call_id)


def _tool_call_name(raw_call: Any) -> str:
    if isinstance(raw_call, Mapping):
        function = raw_call.get("function")
        if isinstance(function, Mapping):
            return str(function.get("name") or "").strip()
        if raw_call.get("type") in {"function_call", "tool_call"}:
            return str(raw_call.get("name") or "").strip()
        return str(raw_call.get("name") or "").strip()
    function = getattr(raw_call, "function", None)
    if function is not None:
        return str(getattr(function, "name", "") or "").strip()
    return str(getattr(raw_call, "name", "") or "").strip()


def _tool_call_arguments(raw_call: Any) -> Mapping[str, Any] | None:
    raw_arguments: Any
    if isinstance(raw_call, Mapping):
        function = raw_call.get("function")
        if isinstance(function, Mapping) and "arguments" in function:
            raw_arguments = function.get("arguments")
        else:
            raw_arguments = raw_call.get("arguments", {})
    else:
        function = getattr(raw_call, "function", None)
        if function is not None and hasattr(function, "arguments"):
            raw_arguments = getattr(function, "arguments")
        else:
            raw_arguments = getattr(raw_call, "arguments", {})
    if isinstance(raw_arguments, Mapping):
        return raw_arguments
    if isinstance(raw_arguments, str):
        try:
            decoded = json.loads(raw_arguments)
        except json.JSONDecodeError:
            return None
        return decoded if isinstance(decoded, Mapping) else None
    if raw_arguments is None:
        return {}
    return None


def _tool_call_to_llm_decision(call: ProactiveAgentToolCall) -> dict[str, Any]:
    args = dict(call.arguments)
    if call.name == "proactive_create_memory":
        return {"action": "memory", **args}
    if call.name == "proactive_queue_message":
        return {"action": "queue", **args}
    if call.name == "proactive_cancel_item":
        return {"action": "cancel", **args}
    if call.name == "proactive_snooze_item":
        return {"action": "snooze", **args}
    return {"action": "none", **args}


def _tool_call_audit_payload(call: ProactiveAgentToolCall) -> dict[str, Any]:
    return {"name": call.name, "arguments": dict(call.arguments), "call_id": call.call_id}


def _safe_tool_response_payload(response: Any) -> Any:
    if isinstance(response, Mapping):
        return {str(key): value for key, value in response.items() if str(key) in {"id", "output", "tool_calls", "text"}}
    return {
        "id": str(getattr(response, "id", "") or ""),
        "text": str(getattr(response, "text", "") or "")[:600],
    }


def _apply_proactive_llm_cancel_decision(
    account_store: AccountStore,
    account_id: str,
    decision: Mapping[str, Any],
    now: datetime,
) -> str:
    state = _normalized_agent_state(account_store.read_agent_state(account_id))
    if not state["proactive"]["enabled"]:
        return "error:proactive_disabled"
    if not state["consent"]["categories"]:
        return "error:proactive_no_consent"
    item_id = str(decision.get("item_id") or "").strip()
    if not item_id:
        return "error:missing_item_id"
    if not _queued_proactive_outbox_item_exists(account_store, account_id, item_id):
        return "error:item_not_queued"
    reason = _safe_llm_text(decision.get("reason"), max_chars=160) or "llm_cancel"
    try:
        updated = update_proactive_outbox_item_status(
            account_store,
            account_id,
            item_id,
            status="cancelled",
            reason=f"llm_cancel:{reason}",
            now=now,
            expected_status="queued",
        )
    except Exception:  # noqa: BLE001 - report persistence failure to planner audit.
        LOGGER.exception("LLM proactive cancel persistence failed account=%s item=%s", account_id, item_id)
        return "error:status_update_failed"
    if not updated:
        if _proactive_outbox_item_queued_state(account_store, account_id, item_id) is True:
            return "error:status_update_failed"
        return "error:item_not_queued"
    return f"cancelled:{item_id}"


def _apply_proactive_llm_snooze_decision(
    account_store: AccountStore,
    account_id: str,
    decision: Mapping[str, Any],
    now: datetime,
) -> str:
    state = _normalized_agent_state(account_store.read_agent_state(account_id))
    if not state["proactive"]["enabled"]:
        return "error:proactive_disabled"
    if not state["consent"]["categories"]:
        return "error:proactive_no_consent"
    item_id = str(decision.get("item_id") or "").strip()
    if not item_id:
        return "error:missing_item_id"
    if not _queued_proactive_outbox_item_exists(account_store, account_id, item_id):
        return "error:item_not_queued"
    due_at = str(decision.get("due_at") or "").strip()
    parsed_due_at = _parse_proactive_datetime(due_at)
    if parsed_due_at is None:
        return "error:invalid_due_at"
    if parsed_due_at <= now:
        return "error:due_at_not_future"
    reason = _safe_llm_text(decision.get("reason"), max_chars=160) or "llm_snooze"
    try:
        updated = _update_proactive_outbox_item_due_at(
            account_store,
            account_id,
            item_id,
            due_at=parsed_due_at.isoformat(timespec="seconds"),
            reason=f"llm_snooze:{reason}",
            now=now,
        )
    except Exception:  # noqa: BLE001 - report persistence failure to planner audit.
        LOGGER.exception("LLM proactive snooze persistence failed account=%s item=%s", account_id, item_id)
        return "error:status_update_failed"
    if not updated:
        if _proactive_outbox_item_queued_state(account_store, account_id, item_id) is True:
            return "error:status_update_failed"
        return "error:item_not_found"
    return f"snoozed:{item_id}"


def _queued_proactive_outbox_item_exists(account_store: AccountStore, account_id: str, item_id: str) -> bool:
    normalized_item_id = str(item_id or "").strip()
    for item in account_store.read_proactive_outbox(account_id):
        if not isinstance(item, dict):
            continue
        if str(item.get("id") or "").strip() != normalized_item_id:
            continue
        return str(item.get("status") or "queued").strip().casefold() == "queued"
    return False


def _proactive_outbox_item_queued_state(account_store: AccountStore, account_id: str, item_id: str) -> bool | None:
    """Return current queued state; None means state could not be read."""
    normalized_item_id = str(item_id or "").strip()
    try:
        rows = account_store.read_proactive_outbox(account_id)
    except Exception:  # noqa: BLE001 - failed verification is still a persistence failure.
        LOGGER.exception("LLM proactive mutation state check failed account=%s item=%s", account_id, item_id)
        return None
    for item in rows:
        if not isinstance(item, dict):
            continue
        if str(item.get("id") or "").strip() != normalized_item_id:
            continue
        return str(item.get("status") or "queued").strip().casefold() == "queued"
    return False


def _update_proactive_outbox_item_due_at(
    account_store: AccountStore,
    account_id: str,
    item_id: str,
    *,
    due_at: str,
    reason: str,
    now: datetime,
) -> bool:
    with _account_proactive_outbox_lock(account_store, account_id):
        rows = account_store.read_proactive_outbox(account_id)
        timestamp = now.isoformat(timespec="seconds")
        normalized_item_id = str(item_id or "").strip()
        changed = False
        for item in rows:
            if not isinstance(item, dict) or str(item.get("id") or "").strip() != normalized_item_id:
                continue
            if str(item.get("status") or "queued").strip().casefold() != "queued":
                return False
            if not _proactive_status_history_allows_mutation(item, normalized_item_id, current_status="queued"):
                return False
            item["due_at"] = due_at
            item["updated_at"] = timestamp
            history = item.setdefault("status_history", [])
            if not isinstance(history, list):
                history = []
                item["status_history"] = history
            history.append({"at": timestamp, "status": "queued", "reason": str(reason or "").strip()})
            changed = True
            break
        if changed:
            account_store.write_proactive_outbox(account_id, rows)
        return changed


def _account_memory_ids(account_store: AccountStore, account_id: str) -> set[str]:
    return {
        str(entry.get("id") or "").strip()
        for entry in account_store.read_memory_entries(account_id)
        if isinstance(entry, dict) and str(entry.get("id") or "").strip()
    }


def _proactive_llm_outbox_prompt_text(account_store: AccountStore, account_id: str, *, max_items: int = 12) -> str:
    rows: list[dict[str, Any]] = []
    for item in account_store.read_proactive_outbox(account_id):
        if not isinstance(item, dict):
            continue
        if str(item.get("status") or "queued").strip().casefold() != "queued":
            continue
        item_id = str(item.get("id") or "").strip()
        if not item_id:
            continue
        rows.append(
            {
                "id": item_id,
                "category": str(item.get("category") or "").strip(),
                "intent": str(item.get("intent") or "").strip()[:120],
                "due_at": str(item.get("due_at") or "").strip(),
                "risk_gate": _normalize_risk_gate(item.get("risk_gate")),
            }
        )
        if len(rows) >= max_items:
            break
    if not rows:
        return "Queued Outbox: keine queued Items fuer Cancel/Snooze."
    return "Queued Outbox fuer Cancel/Snooze:\n" + json.dumps(rows, ensure_ascii=False, indent=2)


def _valid_memory_ids(value: Any, memory_ids: set[str]) -> list[str]:
    if not isinstance(value, list):
        return []
    result: list[str] = []
    for item in value:
        memory_id = str(item or "").strip()
        if memory_id and memory_id in memory_ids and memory_id not in result:
            result.append(memory_id)
    return result


def _safe_llm_text(value: Any, *, max_chars: int) -> str:
    text = " ".join(str(value or "").strip().split())
    return text[:max_chars].strip()


def _text_has_unsafe_clinical_claim(text: str) -> bool:
    normalized = str(text or "").casefold()
    return any(
        phrase in normalized
        for phrase in (
            "du hast depression",
            "du bist depressiv",
            "diagnose:",
            "ich diagnostiziere",
            "suizid begehen",
            "bring dich um",
        )
    ) or any(pattern.search(normalized) for pattern in PROACTIVE_UNSAFE_TEXT_PATTERNS)


def _bounded_int(value: Any, *, default: int, low: int, high: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return min(high, max(low, parsed))


def _strip_json_code_fence(text: str) -> str:
    stripped = str(text or "").strip()
    if not stripped.startswith("```"):
        return stripped
    lines = stripped.splitlines()
    if lines and lines[0].strip().startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    return "\n".join(lines).strip()


def _append_proactive_llm_audit_event(
    account_store: AccountStore,
    account_id: str,
    *,
    event_type: str,
    reason: str,
    decision_index: int | None = None,
    decision: Any = None,
    payload: Any = None,
    plan_text: str = "",
    now: datetime | None = None,
) -> str:
    timestamp = _resolve_proactive_now(now).isoformat(timespec="seconds")
    event: dict[str, Any] = {
        "event_type": str(event_type or "llm_decision_rejected").strip(),
        "source": "proactive_llm_planner",
        "reason": str(reason or "").strip()[:240],
        "created_at": timestamp,
    }
    if decision_index is not None:
        event["decision_index"] = int(decision_index)
    if decision is not None:
        event["decision"] = _compact_audit_value(decision)
    if payload is not None:
        event["payload"] = _compact_audit_value(payload)
    if plan_text:
        event["plan_text_preview"] = _safe_llm_text(plan_text, max_chars=600)
    try:
        return account_store.append_proactive_audit_event(account_id, event)
    except Exception:  # noqa: BLE001 - audit loss must not abort safe plan handling.
        LOGGER.exception("Proactive LLM audit persistence failed account=%s event=%s", account_id, event.get("event_type"))
        return ""


def _compact_audit_value(value: Any, *, max_string_chars: int = 400, max_items: int = 12) -> Any:
    if isinstance(value, Mapping):
        compact: dict[str, Any] = {}
        for key, item in list(value.items())[:max_items]:
            key_text = str(key)[:80]
            compact[key_text] = (
                "<REDACTED>"
                if PROACTIVE_AUDIT_SECRET_KEY_RE.search(key_text)
                else _compact_audit_value(item, max_string_chars=max_string_chars, max_items=max_items)
            )
        if len(value) > max_items:
            compact["_truncated_keys"] = len(value) - max_items
        return compact
    if isinstance(value, list):
        compact_list = [_compact_audit_value(item, max_string_chars=max_string_chars, max_items=max_items) for item in value[:max_items]]
        if len(value) > max_items:
            compact_list.append({"_truncated_items": len(value) - max_items})
        return compact_list
    if isinstance(value, (str, int, float, bool)) or value is None:
        if isinstance(value, str):
            return _redact_proactive_audit_text(_safe_llm_text(value, max_chars=max_string_chars))
        return value
    return _redact_proactive_audit_text(_safe_llm_text(repr(value), max_chars=max_string_chars))


def _redact_proactive_audit_text(value: str) -> str:
    text = redact_registration_secrets(value)
    text = PROACTIVE_AUDIT_PRIVATE_KEY_RE.sub("<PRIVATE_KEY_REDACTED>", text)
    text = PROACTIVE_AUDIT_TELEGRAM_TOKEN_RE.sub("<TELEGRAM_TOKEN_REDACTED>", text)
    text = PROACTIVE_AUDIT_URL_CREDENTIAL_RE.sub(r"\g<prefix><REDACTED>@", text)
    text = PROACTIVE_AUDIT_BEARER_RE.sub(lambda match: f"{match.group('scheme')} <REDACTED>", text)
    text = PROACTIVE_AUDIT_SECRET_ASSIGNMENT_RE.sub(
        lambda match: f"{match.group('key')}{match.group('separator')}<REDACTED>",
        text,
    )
    for pattern, replacement in PROACTIVE_AUDIT_SECRET_TOKEN_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _handle_proactive_category_command(account_store: AccountStore, account_id: str, args: list[str]) -> str:
    state = _normalized_agent_state(account_store.read_agent_state(account_id))
    if not args or args[0].casefold() in {"list", "status", "info"}:
        active = ", ".join(state["consent"]["categories"]) or "keine"
        allowed = ", ".join(sorted(PROACTIVE_ALLOWED_CATEGORIES))
        return f"Kategorien aktiv: {active}\nKategorien moeglich: {allowed}"
    if len(args) < 2:
        return "Nutzung: /proactive category on <name> oder /proactive category off <name>."
    operation = args[0].casefold()
    category = args[1].casefold()
    if category not in PROACTIVE_ALLOWED_CATEGORIES:
        return f"Unbekannte Kategorie: {category}"
    categories = list(state["consent"]["categories"])
    if operation in {"on", "add", "enable", "an", "ein"}:
        if category not in categories:
            categories.append(category)
    elif operation in {"off", "remove", "disable", "aus"}:
        categories = [value for value in categories if value != category]
    else:
        return "Nutzung: /proactive category on <name> oder /proactive category off <name>."
    state = set_proactive_categories(account_store, account_id, categories)
    active = ", ".join(state["consent"]["categories"]) or "keine"
    return f"Kategorien aktualisiert: {active}"


def _handle_proactive_hours_command(account_store: AccountStore, account_id: str, args: list[str]) -> str:
    if len(args) != 2 or not _is_int_text(args[0]) or not _is_int_text(args[1]):
        return "Nutzung: /proactive hours <startstunde> <endstunde>, z.B. /proactive hours 9 20."
    state = set_proactive_allowed_hours(account_store, account_id, args[0], args[1])
    start_hour, end_hour = state["policy"]["allowed_hours"]
    return f"Erlaubtes Zeitfenster aktualisiert: {start_hour}-{end_hour} Uhr."


def _handle_proactive_quiet_command(account_store: AccountStore, account_id: str, args: list[str]) -> str:
    if len(args) != 2 or not _is_int_text(args[0]) or not _is_int_text(args[1]):
        return "Nutzung: /proactive quiet <ruhe-start> <ruhe-ende>, z.B. /proactive quiet 22 8."
    quiet_start = _normalize_hour(args[0], default=22)
    quiet_end = _normalize_hour(args[1], default=8)
    state = set_proactive_allowed_hours(account_store, account_id, quiet_end, quiet_start)
    start_hour, end_hour = state["policy"]["allowed_hours"]
    return f"Ruhezeit aktualisiert: {quiet_start}-{quiet_end} Uhr. Erlaubtes Zeitfenster: {start_hour}-{end_hour} Uhr."


def _handle_proactive_interval_command(account_store: AccountStore, account_id: str, args: list[str]) -> str:
    if len(args) != 1 or not _is_int_text(args[0]):
        return "Nutzung: /proactive interval <minuten>, z.B. /proactive interval 180."
    state = set_proactive_min_interval_minutes(account_store, account_id, args[0])
    return f"Mindestabstand aktualisiert: {state['policy']['min_minutes_between_messages']} Minuten."


def select_proactive_route(account_store: AccountStore, account_id: str) -> dict[str, Any] | None:
    summary = account_store.account_summary(account_id)
    identities = summary.get("linked_identities", [])
    if not isinstance(identities, list):
        return None
    preferred_order = {"signal": 0, "telegram": 1, "matrix": 2}
    routes: list[dict[str, Any]] = []
    for identity in identities:
        route = account_store.get_identity_route(str(identity))
        normalized_route = _normalize_proactive_route(route)
        if normalized_route is None:
            continue
        routes.append(normalized_route)
    if not routes:
        return None
    return sorted(
        routes,
        key=lambda route: (
            -_route_seen_timestamp(route),
            preferred_order.get(str(route.get("channel") or "").strip().casefold(), 99),
        ),
    )[0]


def _account_has_matching_proactive_route(account_store: AccountStore, account_id: str, route: Mapping[str, Any]) -> bool:
    expected_route = _normalize_proactive_route(route)
    if expected_route is None:
        return False
    expected_channel = str(expected_route.get("channel") or "").strip().casefold()
    expected_chat_id = str(expected_route.get("chat_id") or "").strip()
    expected_slot = expected_route["adapter_slot"]
    for identity_key in account_store.list_identities_for_account(account_id):
        current = account_store.get_identity_route(identity_key)
        current_route = _normalize_proactive_route(current)
        if current_route is None:
            continue
        if str(current_route.get("channel") or "").strip().casefold() != expected_channel:
            continue
        if str(current_route.get("chat_id") or "").strip() != expected_chat_id:
            continue
        if str(current_route.get("chat_type") or "").strip().casefold() != "private":
            continue
        if current_route["adapter_slot"] != expected_slot:
            continue
        return True
    return False


def _normalize_proactive_route(route: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(route, Mapping):
        return None
    normalized_chat_type = str(route.get("chat_type") or "").strip().casefold()
    if normalized_chat_type != "private":
        return None
    normalized_channel = str(route.get("channel") or "").strip().casefold()
    normalized_chat_id = str(route.get("chat_id") or "").strip()
    if not normalized_channel or not normalized_chat_id:
        return None
    if "adapter_slot" in route:
        raw_slot = route.get("adapter_slot")
        if raw_slot is None:
            return None
    else:
        raw_slot = 1
    normalized_slot = _normalize_route_slot(raw_slot)
    if normalized_slot is None:
        return None
    normalized = dict(route)
    normalized["channel"] = normalized_channel
    normalized["chat_id"] = normalized_chat_id
    normalized["chat_type"] = normalized_chat_type
    normalized["adapter_slot"] = normalized_slot
    return normalized


def _normalize_route_slot(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        slot = value
    elif isinstance(value, str):
        text = value.strip()
        if not text.isdecimal():
            return None
        slot = int(text)
    else:
        return None
    return slot if slot >= 1 else None


def _proactive_daily_count(account_store: AccountStore, account_id: str, now: datetime, *, exclude_item_id: str = "") -> int:
    count = 0
    normalized_exclude_item_id = str(exclude_item_id or "").strip()
    local_date = to_local(now).date()
    for item in account_store.read_proactive_outbox(account_id):
        if not isinstance(item, dict):
            continue
        if normalized_exclude_item_id and str(item.get("id") or "").strip() == normalized_exclude_item_id:
            continue
        status = str(item.get("status") or "queued").strip().casefold()
        if status not in {"queued", "dispatching", "sent"}:
            continue
        timestamp_values: list[str] = []
        if status == "sent":
            timestamp_values.append(str(item.get("sent_at") or ""))
        else:
            timestamp_values.append(str(item.get("due_at") or item.get("created_at") or ""))
            if _normalize_recurrence_rule(item.get("recurrence")):
                timestamp_values.append(str(item.get("sent_at") or ""))
        timestamps = (_parse_proactive_datetime(value) for value in timestamp_values)
        if any(timestamp is not None and to_local(timestamp).date() == local_date for timestamp in timestamps):
            count += 1
    return count


def _proactive_last_sent_within(account_store: AccountStore, account_id: str, now: datetime, interval: timedelta, *, exclude_item_id: str = "") -> bool:
    threshold = now - interval
    normalized_exclude_item_id = str(exclude_item_id or "").strip()
    for item in account_store.read_proactive_outbox(account_id):
        if not isinstance(item, dict):
            continue
        if normalized_exclude_item_id and str(item.get("id") or "").strip() == normalized_exclude_item_id:
            continue
        status = str(item.get("status") or "").strip().casefold()
        if status not in {"sent", "dispatching"} and not str(item.get("sent_at") or "").strip():
            continue
        sent_at = _parse_proactive_datetime(
            str(item.get("sent_at") or item.get("dispatching_at") or item.get("updated_at") or "")
        )
        if sent_at is not None and threshold <= sent_at <= now:
            return True
    return False


def _normalize_recurrence_rule(value: object) -> str:
    raw = str(value or "").strip().casefold()
    if not raw:
        return ""
    aliases = {
        "daily": "daily",
        "taeglich": "daily",
        "täglich": "daily",
        "jeden tag": "daily",
        "weekdays": "weekdays",
        "weekday": "weekdays",
        "every weekday": "weekdays",
        "every weekdays": "weekdays",
        "jeden werktag": "weekdays",
        "jeden wochentag": "weekdays",
        "alle werktage": "weekdays",
        "alle wochentage": "weekdays",
        "werktags": "weekdays",
        "werktage": "weekdays",
        "wochentags": "weekdays",
        "wochentage": "weekdays",
        "business days": "weekdays",
        "weekly": "weekly",
        "woechentlich": "weekly",
        "wöchentlich": "weekly",
        "jede woche": "weekly",
        "monthly": "monthly",
        "monatlich": "monthly",
        "jeden monat": "monthly",
    }
    if raw in aliases:
        return aliases[raw]
    match = re.fullmatch(
        r"(?:every|alle|jede[nrms]?)\s+(?P<count>\d{1,3})?\s*(?P<unit>minute|minuten|minutes|hour|hours|stunde|stunden|day|days|tag|tage|week|weeks|woche|wochen|month|months|monat|monate|monaten)",
        raw,
    )
    if not match:
        return ""
    count = int(match.group("count") or 1)
    if count < 1:
        return ""
    unit = match.group("unit")
    if unit.startswith("min"):
        normalized_unit = "minutes"
    elif unit in {"hour", "hours", "stunde", "stunden"}:
        normalized_unit = "hours"
    elif unit in {"day", "days", "tag", "tage"}:
        normalized_unit = "days"
    elif unit in {"month", "months", "monat", "monate", "monaten"}:
        normalized_unit = "months"
    else:
        normalized_unit = "weeks"
    return f"every {count} {normalized_unit}"


def _recurrence_uses_months(recurrence: str) -> bool:
    if recurrence == "monthly":
        return True
    return bool(re.fullmatch(r"every\s+\d{1,3}\s+months", str(recurrence or "")))


def _recurrence_timezone_name(value: datetime) -> str:
    configured = configured_timezone()
    name = str(getattr(configured, "key", "") or "").strip()
    if not name or value.tzinfo is None:
        return ""
    try:
        return name if value.utcoffset() == value.astimezone(configured).utcoffset() else ""
    except (OverflowError, ValueError):
        return ""


def _stored_recurrence_timezone(item: Mapping[str, Any]) -> ZoneInfo | None:
    name = str(item.get("recurrence_timezone") or "").strip()
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def _next_recurrence_due_at(item: Mapping[str, Any], sent_at: str) -> str:
    recurrence = _normalize_recurrence_rule(item.get("recurrence"))
    if not recurrence:
        return ""
    sent = _parse_proactive_datetime(sent_at)
    if sent is None:
        return ""
    base = _parse_proactive_datetime(str(item.get("due_at") or "")) or sent

    fixed_interval: timedelta | None = {
        "daily": timedelta(days=1),
        "weekly": timedelta(weeks=1),
    }.get(recurrence)
    match = re.fullmatch(r"every\s+(?P<count>\d{1,3})\s+(?P<unit>minutes|hours|days|weeks)", recurrence)
    if match:
        count = int(match.group("count"))
        fixed_interval = {
            "minutes": timedelta(minutes=count),
            "hours": timedelta(hours=count),
            "days": timedelta(days=count),
            "weeks": timedelta(weeks=count),
        }[match.group("unit")]
    month_match = re.fullmatch(r"every\s+\d{1,3}\s+months", recurrence)
    calendar_recurrence = recurrence in {"daily", "weekdays", "weekly", "monthly"} or bool(
        match and match.group("unit") in {"days", "weeks"}
    ) or month_match is not None
    recurrence_timezone = _stored_recurrence_timezone(item)
    if calendar_recurrence and recurrence_timezone is not None:
        base = base.astimezone(recurrence_timezone)
        sent = sent.astimezone(recurrence_timezone)
    if fixed_interval is not None:
        periods = max(1, int((sent - base) // fixed_interval) + 1)
        return (base + fixed_interval * periods).isoformat(timespec="seconds")

    anchor_day: int | None = None
    anchor_end_of_month: bool | None = None
    if _recurrence_uses_months(recurrence):
        candidate_day = _normalize_int(item.get("recurrence_anchor_day"), default=0)
        anchor_day = candidate_day if 1 <= candidate_day <= 31 else base.day
        anchor_end_of_month = _normalize_bool(
            item.get("recurrence_anchor_end_of_month"),
            default=base.day == calendar.monthrange(base.year, base.month)[1],
        )
    next_due = _advance_recurrence_due_at(
        base,
        recurrence,
        anchor_day=anchor_day,
        anchor_end_of_month=anchor_end_of_month,
    )
    while next_due is not None and next_due <= sent:
        following_due = _advance_recurrence_due_at(
            next_due,
            recurrence,
            anchor_day=anchor_day,
            anchor_end_of_month=anchor_end_of_month,
        )
        if following_due is None or following_due <= next_due:
            return ""
        next_due = following_due
    return next_due.isoformat(timespec="seconds") if next_due is not None else ""


def _advance_recurrence_due_at(
    base: datetime,
    recurrence: str,
    *,
    anchor_day: int | None = None,
    anchor_end_of_month: bool | None = None,
) -> datetime | None:
    if recurrence == "daily":
        return base + timedelta(days=1)
    if recurrence == "weekdays":
        next_due = base + timedelta(days=1)
        while next_due.weekday() >= 5:
            next_due += timedelta(days=1)
        return next_due
    if recurrence == "weekly":
        return base + timedelta(weeks=1)
    if recurrence == "monthly":
        return _add_month(base, anchor_day=anchor_day, anchor_end_of_month=anchor_end_of_month)
    match = re.fullmatch(r"every\s+(?P<count>\d{1,3})\s+(?P<unit>minutes|hours|days|weeks|months)", recurrence)
    if not match:
        return None
    count = int(match.group("count"))
    unit = match.group("unit")
    if unit == "minutes":
        return base + timedelta(minutes=count)
    if unit == "hours":
        return base + timedelta(hours=count)
    if unit == "days":
        return base + timedelta(days=count)
    if unit == "weeks":
        return base + timedelta(weeks=count)
    return _add_month(base, count, anchor_day=anchor_day, anchor_end_of_month=anchor_end_of_month)


def _add_month(
    value: datetime,
    count: int = 1,
    *,
    anchor_day: int | None = None,
    anchor_end_of_month: bool | None = None,
) -> datetime:
    month = value.month + count
    year = value.year + (month - 1) // 12
    month = ((month - 1) % 12) + 1
    last_day = calendar.monthrange(year, month)[1]
    target_day = anchor_day if anchor_day is not None and 1 <= anchor_day <= 31 else value.day
    preserve_end_of_month = (
        anchor_end_of_month
        if anchor_end_of_month is not None
        else value.day == calendar.monthrange(value.year, value.month)[1]
    )
    day = last_day if preserve_end_of_month else min(target_day, last_day)
    return value.replace(year=year, month=month, day=day)


async def _maybe_await(value: Any) -> Any:
    if isawaitable(value):
        return await value
    return value


def _item_route(item: Mapping[str, Any]) -> dict[str, Any]:
    route = item.get("route")
    return dict(route) if isinstance(route, Mapping) else {}


def _item_channel(item: Mapping[str, Any]) -> str:
    return str(_item_route(item).get("channel") or "").strip().casefold()


def _normalize_sent_ref(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        for item in value:
            normalized = _normalize_sent_ref(item)
            if normalized:
                return normalized
        return ""
    if value is None:
        return ""
    return str(value)


def _normalize_risk_gate(value: Any) -> str:
    text = str(value or "none").strip().casefold()
    return text or "none"


def _risk_memory_is_active(entry: Mapping[str, Any], now: datetime) -> bool:
    valid_from_raw = str(entry.get("valid_from") or "").strip()
    valid_from = _parse_proactive_datetime(valid_from_raw)
    if valid_from_raw and valid_from is None:
        return True
    valid_to_raw = str(entry.get("valid_to") or "").strip()
    valid_to = _parse_proactive_datetime(valid_to_raw)
    if valid_to_raw and valid_to is None:
        return True
    if valid_from is not None and valid_to is not None and valid_to < valid_from:
        return True
    if valid_from is not None and valid_from > now:
        return False
    if valid_to is not None:
        return valid_to >= now
    timestamp = _parse_proactive_datetime(str(entry.get("updated_at") or entry.get("created_at") or ""))
    if timestamp is None:
        return True
    age_seconds = max(0.0, (now - timestamp).total_seconds())
    return age_seconds <= PROACTIVE_RISK_LOOKBACK_DAYS * 24 * 60 * 60


def _record_proactive_sent_ref(
    message_tracker: MessageTracker | None,
    *,
    instance_name: str,
    account_id: str,
    channel: str,
    chat_id: str,
    message_ref: str,
) -> None:
    if message_tracker is None or not message_ref:
        return
    ref_kind = {
        "telegram": "telegram_message_id",
        "signal": "signal_timestamp",
        "matrix": "matrix_event_id",
    }.get(channel)
    if ref_kind is None:
        return
    message_tracker.record(
        SentMessageRef(
            channel=channel,
            instance_name=instance_name,
            account_id=account_id,
            chat_id=chat_id,
            message_ref=message_ref,
            ref_kind=ref_kind,  # type: ignore[arg-type]
        )
    )


def _route_seen_timestamp(route: Mapping[str, Any]) -> float:
    parsed = _parse_proactive_datetime(str(route.get("last_seen_at") or ""))
    if parsed is None:
        return 0.0
    return parsed.timestamp()


def _health_exception_name(exc: Exception) -> str:
    if isinstance(exc, AccountStoreError):
        return "AccountStoreError"
    return type(exc).__name__


def _normalized_agent_state(data: dict[str, Any]) -> dict[str, Any]:
    state = dict(data) if isinstance(data, dict) else {}
    state["schema_version"] = 1
    proactive = state.setdefault("proactive", {})
    if not isinstance(proactive, dict):
        proactive = {}
        state["proactive"] = proactive
    proactive.setdefault("enabled", False)
    proactive["enabled"] = _normalize_bool(proactive.get("enabled"), default=False)
    proactive["paused"] = _normalize_bool(proactive.get("paused", False), default=False)
    proactive.setdefault("updated_at", "")
    consent = state.setdefault("consent", {})
    if not isinstance(consent, dict):
        consent = {}
        state["consent"] = consent
    categories = consent.get("categories")
    if not isinstance(categories, list):
        categories = []
    consent["categories"] = [
        category
        for category in dict.fromkeys(str(value or "").strip().casefold() for value in categories)
        if category in PROACTIVE_ALLOWED_CATEGORIES
    ]
    consent.setdefault("updated_at", "")
    policy = state.setdefault("policy", {})
    if not isinstance(policy, dict):
        policy = {}
        state["policy"] = policy
    hours = policy.get("allowed_hours")
    if not isinstance(hours, list) or len(hours) != 2:
        hours = [9, 20]
    policy["allowed_hours"] = [_normalize_hour(hours[0], default=9), _normalize_hour(hours[1], default=20)]
    policy["max_messages_per_day"] = max(0, _normalize_int(policy.get("max_messages_per_day"), default=0))
    policy["min_minutes_between_messages"] = min(24 * 60, max(0, _normalize_int(policy.get("min_minutes_between_messages"), default=0)))
    policy["expire_queued_after_days"] = min(365, max(0, _normalize_int(policy.get("expire_queued_after_days"), default=14)))
    return state


def _normalize_hour(value: Any, *, default: int) -> int:
    try:
        hour = int(value)
    except (TypeError, ValueError):
        return default
    return max(0, min(23, hour))


def _normalize_int(value: Any, *, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _normalize_bool(value: Any, *, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().casefold()
    if text in {"1", "true", "yes", "on", "enabled", "ja", "an"}:
        return True
    if text in {"0", "false", "no", "off", "disabled", "nein", "aus"}:
        return False
    return default


def _is_int_text(value: Any) -> bool:
    try:
        int(str(value).strip())
    except (TypeError, ValueError):
        return False
    return True


def _parse_csv(value: str) -> set[str]:
    return {part.strip().casefold() for part in str(value or "").split(",") if part.strip()}


def _instance_env_token(instance_name: str) -> str:
    token = "".join(char if char.isalnum() else "_" for char in str(instance_name or "").strip().upper())
    return "_".join(part for part in token.split("_") if part)


def _resolve_proactive_now(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _hour_in_window(hour: int, start_hour: int, end_hour: int) -> bool:
    if start_hour == end_hour:
        return False
    if start_hour < end_hour:
        return start_hour <= hour < end_hour
    return hour >= start_hour or hour < end_hour


def _parse_proactive_datetime(value: str) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed
