from __future__ import annotations

import uuid
import os
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from inspect import isawaitable
from typing import Any, Literal

from TeeBotus.runtime.accounts import AccountStore, validate_sha512_token
from TeeBotus.runtime.actions import SendText
from TeeBotus.runtime.events import IncomingLocation
from TeeBotus.runtime.location import location_from_mapping

CrisisLocationSender = Callable[[dict[str, Any], SendText, dict[str, Any]], Awaitable[Any] | Any]
CRISIS_LOCATION_TTL = timedelta(minutes=15)
CRISIS_LOCATION_DISPATCH_LEASE = timedelta(minutes=2)
CRISIS_LOCATION_ENABLED_ENV = "TEEBOTUS_CRISIS_LOCATION_FORWARDING_ENABLED"
CRISIS_LOCATION_TARGET_CHANNEL_ENV = "TEEBOTUS_CRISIS_LOCATION_TARGET_CHANNEL"
CRISIS_LOCATION_TARGET_ADAPTER_SLOT_ENV = "TEEBOTUS_CRISIS_LOCATION_TARGET_ADAPTER_SLOT"
CRISIS_LOCATION_TARGET_CHAT_ID_ENV = "TEEBOTUS_CRISIS_LOCATION_TARGET_CHAT_ID"


@dataclass(frozen=True)
class CrisisLocationTarget:
    channel: Literal["telegram", "signal", "matrix"]
    adapter_slot: int
    chat_id: str

    def as_route(self) -> dict[str, Any]:
        channel = str(self.channel or "").strip().casefold()
        chat_id = str(self.chat_id or "").strip()
        adapter_slot = int(self.adapter_slot)
        if channel not in {"telegram", "signal", "matrix"}:
            raise ValueError("unsupported crisis-location target channel")
        if adapter_slot < 1 or not chat_id:
            raise ValueError("invalid crisis-location target route")
        return {"channel": channel, "adapter_slot": adapter_slot, "chat_id": chat_id, "chat_type": "private"}


@dataclass(frozen=True)
class CrisisLocationDispatchResult:
    item_id: str
    status: str
    reason: str = ""
    channel: str = ""
    message_ref: str = ""


def crisis_location_target_from_env(
    env: Mapping[str, str] | None = None,
    *,
    default_chat_id: str = "",
) -> CrisisLocationTarget | None:
    values = os.environ if env is None else env
    enabled = str(values.get(CRISIS_LOCATION_ENABLED_ENV, "true") or "").strip().casefold()
    if enabled in {"0", "false", "no", "off"}:
        return None
    channel = str(values.get(CRISIS_LOCATION_TARGET_CHANNEL_ENV, "telegram") or "").strip().casefold()
    chat_id = str(values.get(CRISIS_LOCATION_TARGET_CHAT_ID_ENV, default_chat_id) or "").strip()
    try:
        adapter_slot = int(values.get(CRISIS_LOCATION_TARGET_ADAPTER_SLOT_ENV, "1") or 0)
        target = CrisisLocationTarget(channel=channel, adapter_slot=adapter_slot, chat_id=chat_id)  # type: ignore[arg-type]
        target.as_route()
    except (TypeError, ValueError):
        return None
    return target


def queue_crisis_location_forward(
    account_store: AccountStore,
    account_id: str,
    *,
    location: IncomingLocation,
    target: CrisisLocationTarget,
    instance_name: str,
    now: datetime | None = None,
    request_id: str = "",
) -> str:
    clean_account_id = validate_sha512_token(account_id, field_name="account_id")
    validated = location_from_mapping(
        {
            "latitude": location.latitude,
            "longitude": location.longitude,
            "horizontal_accuracy": location.accuracy_meters,
        },
        source="consented_crisis_location",
    )
    if validated is None:
        raise ValueError("invalid crisis location")
    timestamp = _utc(now)
    clean_request_id = str(request_id or "").strip().casefold()
    if clean_request_id:
        try:
            clean_request_id = uuid.UUID(hex=clean_request_id).hex
        except ValueError as exc:
            raise ValueError("invalid crisis-location request id") from exc
    item_id = f"crisis_location_{clean_request_id or uuid.uuid4().hex}"
    row = {
        "id": item_id,
        "schema_version": 1,
        "status": "queued",
        "created_at": timestamp.isoformat(timespec="seconds"),
        "updated_at": timestamp.isoformat(timespec="seconds"),
        "expires_at": (timestamp + CRISIS_LOCATION_TTL).isoformat(timespec="seconds"),
        "instance_name": str(instance_name or "").strip(),
        "location": {
            "latitude": validated.latitude,
            "longitude": validated.longitude,
            "accuracy_meters": validated.accuracy_meters,
        },
        "target": target.as_route(),
        "dispatch_attempts": 0,
    }
    with account_store.account_memory_lock(clean_account_id):
        rows = account_store.read_crisis_location_outbox(clean_account_id)
        if any(isinstance(existing, dict) and str(existing.get("id") or "") == item_id for existing in rows):
            return item_id
        rows.append(row)
        account_store.write_crisis_location_outbox(clean_account_id, rows)
    return item_id


async def dispatch_due_crisis_location_items(
    account_store: AccountStore,
    account_id: str,
    *,
    senders: Mapping[str, CrisisLocationSender],
    now: datetime | None = None,
) -> tuple[CrisisLocationDispatchResult, ...]:
    clean_account_id = validate_sha512_token(account_id, field_name="account_id")
    timestamp = _utc(now)
    item_ids, expired_items = _claimable_items(account_store, clean_account_id, now=timestamp)
    results: list[CrisisLocationDispatchResult] = []
    for item_id, channel in expired_items:
        result = CrisisLocationDispatchResult(item_id, "expired", "ttl_expired", channel)
        _append_dispatch_result(account_store, clean_account_id, result, now=timestamp)
        results.append(result)
    for item_id in item_ids:
        item = _claim_item(account_store, clean_account_id, item_id, now=timestamp)
        if item is None:
            continue
        target = item.get("target")
        location = item.get("location")
        channel = str(target.get("channel") or "").strip().casefold() if isinstance(target, Mapping) else ""
        parsed_location = (
            location_from_mapping(
                {
                    "latitude": location.get("latitude"),
                    "longitude": location.get("longitude"),
                    "horizontal_accuracy": location.get("accuracy_meters"),
                },
                source="consented_crisis_location",
            )
            if isinstance(location, Mapping)
            else None
        )
        if not isinstance(target, Mapping) or parsed_location is None:
            _finish_item(account_store, clean_account_id, item_id, status="failed", reason="invalid_item", now=timestamp, scrub=True)
            result = CrisisLocationDispatchResult(item_id, "failed", "invalid_item", channel)
            _append_dispatch_result(account_store, clean_account_id, result, now=timestamp)
            results.append(result)
            continue
        try:
            route = CrisisLocationTarget(
                channel=channel,  # type: ignore[arg-type]
                adapter_slot=int(target.get("adapter_slot") or 0),
                chat_id=str(target.get("chat_id") or "").strip(),
            ).as_route()
        except (TypeError, ValueError):
            _finish_item(account_store, clean_account_id, item_id, status="failed", reason="invalid_target", now=timestamp, scrub=True)
            result = CrisisLocationDispatchResult(item_id, "failed", "invalid_target", channel)
            _append_dispatch_result(account_store, clean_account_id, result, now=timestamp)
            results.append(result)
            continue
        sender = senders.get(channel)
        if sender is None:
            _finish_item(account_store, clean_account_id, item_id, status="queued", reason="no_sender", now=timestamp, scrub=False)
            result = CrisisLocationDispatchResult(item_id, "failed", "no_sender", channel)
            _append_dispatch_result(account_store, clean_account_id, result, now=timestamp)
            results.append(result)
            continue
        action = SendText(route["chat_id"], _location_message(item_id, parsed_location), track=False)
        try:
            outcome = sender(route, action, {"source": "crisis_location_consent", "item_id": item_id})
            if isawaitable(outcome):
                outcome = await outcome
        except Exception as exc:  # noqa: BLE001 - queue keeps coordinates until retry or TTL.
            reason = f"send:{type(exc).__name__}"
            _finish_item(account_store, clean_account_id, item_id, status="queued", reason=reason, now=timestamp, scrub=False)
            result = CrisisLocationDispatchResult(item_id, "failed", reason, channel)
            _append_dispatch_result(account_store, clean_account_id, result, now=timestamp)
            results.append(result)
            continue
        message_ref = str(outcome or "").strip()
        _finish_item(
            account_store,
            clean_account_id,
            item_id,
            status="sent",
            reason="",
            now=timestamp,
            scrub=True,
            message_ref=message_ref,
        )
        result = CrisisLocationDispatchResult(item_id, "sent", channel=channel, message_ref=message_ref)
        _append_dispatch_result(account_store, clean_account_id, result, now=timestamp)
        results.append(result)
    return tuple(results)


def _claimable_items(
    account_store: AccountStore,
    account_id: str,
    *,
    now: datetime,
) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]]:
    item_ids: list[str] = []
    expired_items: list[tuple[str, str]] = []
    with account_store.account_memory_lock(account_id):
        rows = account_store.read_crisis_location_outbox(account_id)
        changed = False
        for item in rows:
            if not isinstance(item, dict):
                continue
            status = str(item.get("status") or "").strip().casefold()
            if status == "dispatching" and _lease_expired(item.get("claimed_at"), now=now):
                item["status"] = "queued"
                item.pop("claimed_at", None)
                changed = True
                status = "queued"
            if status != "queued":
                continue
            expires_at = _parse_time(item.get("expires_at"))
            if expires_at is None or expires_at <= now:
                item_id = str(item.get("id") or "").strip()
                target = item.get("target")
                channel = str(target.get("channel") or "").strip().casefold() if isinstance(target, Mapping) else ""
                item["status"] = "expired"
                item["updated_at"] = now.isoformat(timespec="seconds")
                item.pop("location", None)
                changed = True
                if item_id:
                    expired_items.append((item_id, channel))
                continue
            item_id = str(item.get("id") or "").strip()
            if item_id:
                item_ids.append(item_id)
        if changed:
            account_store.write_crisis_location_outbox(account_id, rows)
    return tuple(item_ids), tuple(expired_items)


def _claim_item(account_store: AccountStore, account_id: str, item_id: str, *, now: datetime) -> dict[str, Any] | None:
    with account_store.account_memory_lock(account_id):
        rows = account_store.read_crisis_location_outbox(account_id)
        for item in rows:
            if not isinstance(item, dict) or str(item.get("id") or "") != item_id:
                continue
            if str(item.get("status") or "").strip().casefold() != "queued":
                return None
            item["status"] = "dispatching"
            item["claimed_at"] = now.isoformat(timespec="seconds")
            item["updated_at"] = now.isoformat(timespec="seconds")
            item["dispatch_attempts"] = int(item.get("dispatch_attempts") or 0) + 1
            claimed = dict(item)
            account_store.write_crisis_location_outbox(account_id, rows)
            return claimed
    return None


def _finish_item(
    account_store: AccountStore,
    account_id: str,
    item_id: str,
    *,
    status: str,
    reason: str,
    now: datetime,
    scrub: bool,
    message_ref: str = "",
) -> None:
    with account_store.account_memory_lock(account_id):
        rows = account_store.read_crisis_location_outbox(account_id)
        for item in rows:
            if not isinstance(item, dict) or str(item.get("id") or "") != item_id:
                continue
            item["status"] = status
            item["updated_at"] = now.isoformat(timespec="seconds")
            item.pop("claimed_at", None)
            if reason:
                item["last_reason"] = reason
            else:
                item.pop("last_reason", None)
            if message_ref:
                item["message_ref"] = message_ref
            if status == "sent":
                item["sent_at"] = now.isoformat(timespec="seconds")
            if scrub:
                item.pop("location", None)
            account_store.write_crisis_location_outbox(account_id, rows)
            return


def _append_dispatch_result(
    account_store: AccountStore,
    account_id: str,
    result: CrisisLocationDispatchResult,
    *,
    now: datetime,
) -> None:
    row = {
        "id": f"crisis_location_dispatch_{uuid.uuid4().hex}",
        "schema_version": 1,
        "outbox_item_id": result.item_id,
        "status": result.status,
        "reason": result.reason,
        "channel": result.channel,
        "message_ref": result.message_ref,
        "created_at": now.isoformat(timespec="seconds"),
    }
    with account_store.account_memory_lock(account_id):
        rows = account_store.read_crisis_location_dispatch_results(account_id)
        rows.append(row)
        account_store.write_crisis_location_dispatch_results(account_id, rows)


def _location_message(item_id: str, location: IncomingLocation) -> str:
    lines = [
        "Freigegebener Krisenstandort",
        f"Vorgang: {item_id}",
        f"Koordinaten: {location.latitude:.6f}, {location.longitude:.6f}",
    ]
    if location.accuracy_meters is not None:
        lines.append(f"Genauigkeit: ca. {location.accuracy_meters:g} m")
    return "\n".join(lines)


def _lease_expired(value: Any, *, now: datetime) -> bool:
    claimed_at = _parse_time(value)
    return claimed_at is None or claimed_at + CRISIS_LOCATION_DISPATCH_LEASE <= now


def _parse_time(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _utc(value: datetime | None) -> datetime:
    resolved = value or datetime.now(timezone.utc)
    if resolved.tzinfo is None:
        resolved = resolved.replace(tzinfo=timezone.utc)
    return resolved.astimezone(timezone.utc)


__all__ = [
    "CRISIS_LOCATION_DISPATCH_LEASE",
    "CRISIS_LOCATION_TTL",
    "CrisisLocationDispatchResult",
    "CrisisLocationTarget",
    "crisis_location_target_from_env",
    "dispatch_due_crisis_location_items",
    "queue_crisis_location_forward",
]
