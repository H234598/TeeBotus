from __future__ import annotations

import re
import secrets
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from math import isfinite
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any, Literal

from TeeBotus.features.wirtelprimpf.models import WirtelprimpfAccountState
from TeeBotus.features.wirtelprimpf.state import WirtelprimpfAccountStateStore


CALLBACK_TOKEN_PREFIX = "wp1:"
MAX_CALLBACK_TOKENS_PER_ACCOUNT = 64
_CALLBACK_TOKEN_RE = re.compile(r"wp1:[A-Za-z0-9_-]{22}\Z")

CallbackResolutionStatus = Literal["resolved", "not_found", "expired"]


@dataclass(frozen=True)
class CallbackResolution:
    status: CallbackResolutionStatus
    action: str | None = None
    payload: dict[str, Any] | None = None


@dataclass(frozen=True)
class _StoredCallback:
    chat_id: str
    action: str
    payload: dict[str, Any]
    expires_at: datetime
    consume_once: bool
    issued_at: datetime

    def to_mapping(self) -> dict[str, Any]:
        return {
            "chat_id": self.chat_id,
            "action": self.action,
            "payload": deepcopy(self.payload),
            "expires_at_utc": self.expires_at.isoformat(),
            "consume_once": self.consume_once,
            "issued_at_utc": self.issued_at.isoformat(),
        }


class CallbackTokenStore:
    def __init__(
        self,
        state_store: WirtelprimpfAccountStateStore,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.state_store = state_store
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def issue(
        self,
        account_id: str,
        *,
        chat_id: str,
        action: str,
        payload: Mapping[str, Any],
        expires_at: datetime,
        consume_once: bool,
    ) -> str:
        checked_chat_id = _required_string(chat_id, "callback chat_id")
        checked_action = _required_string(action, "callback action")
        checked_payload = _validated_payload(payload)
        checked_expiry = _aware_utc(expires_at, "callback expires_at")
        issued_at = _aware_utc(self._clock(), "callback clock")
        if checked_expiry <= issued_at:
            raise ValueError("callback expires_at must be after issue time")
        if not isinstance(consume_once, bool):
            raise ValueError("callback consume_once must be a boolean")

        def issue_token(state: WirtelprimpfAccountState) -> tuple[WirtelprimpfAccountState, str]:
            retained = _live_tokens(state.callback_tokens, issued_at)
            ordered = sorted(
                retained.items(),
                key=lambda item: (item[1].issued_at, item[0]),
            )
            retained = dict(ordered[-(MAX_CALLBACK_TOKENS_PER_ACCOUNT - 1) :])
            callback_data = _new_callback_data(retained)
            retained[callback_data] = _StoredCallback(
                chat_id=checked_chat_id,
                action=checked_action,
                payload=checked_payload,
                expires_at=checked_expiry,
                consume_once=consume_once,
                issued_at=issued_at,
            )
            return replace(
                state,
                callback_tokens={token: entry.to_mapping() for token, entry in retained.items()},
            ), callback_data

        return self.state_store.mutate(account_id, issue_token)

    def resolve_and_maybe_consume(
        self,
        account_id: str,
        *,
        chat_id: str,
        callback_data: str,
        now: datetime,
    ) -> CallbackResolution:
        checked_now = _aware_utc(now, "callback resolution time")
        if not isinstance(callback_data, str) or _CALLBACK_TOKEN_RE.fullmatch(callback_data) is None:
            return CallbackResolution("not_found")
        checked_chat_id = _required_string(chat_id, "callback chat_id")

        def resolve(state: WirtelprimpfAccountState) -> tuple[WirtelprimpfAccountState, CallbackResolution]:
            parsed = {
                token: entry
                for token, raw_entry in state.callback_tokens.items()
                if (entry := _stored_callback(raw_entry)) is not None
            }
            requested = parsed.get(callback_data)
            live = {
                token: entry
                for token, entry in parsed.items()
                if entry.expires_at > checked_now
            }
            if requested is None or requested.chat_id != checked_chat_id:
                resolution = CallbackResolution("not_found")
            elif requested.expires_at <= checked_now:
                resolution = CallbackResolution("expired")
            else:
                resolution = CallbackResolution(
                    "resolved",
                    action=requested.action,
                    payload=deepcopy(requested.payload),
                )
                if requested.consume_once:
                    live.pop(callback_data, None)
            return replace(
                state,
                callback_tokens={token: entry.to_mapping() for token, entry in live.items()},
            ), resolution

        return self.state_store.mutate_if_present(
            account_id,
            resolve,
            missing_result=CallbackResolution("not_found"),
        )


def _new_callback_data(existing: Mapping[str, object]) -> str:
    while True:
        callback_data = CALLBACK_TOKEN_PREFIX + secrets.token_urlsafe(16)
        if _CALLBACK_TOKEN_RE.fullmatch(callback_data) is not None and callback_data not in existing:
            return callback_data


def _live_tokens(raw_tokens: Mapping[str, Mapping[str, Any]], now: datetime) -> dict[str, _StoredCallback]:
    live: dict[str, _StoredCallback] = {}
    for token, raw_entry in raw_tokens.items():
        entry = _stored_callback(raw_entry)
        if _CALLBACK_TOKEN_RE.fullmatch(token) is not None and entry is not None and entry.expires_at > now:
            live[token] = entry
    return live


def _stored_callback(raw_entry: object) -> _StoredCallback | None:
    if not isinstance(raw_entry, Mapping):
        return None
    try:
        chat_id = _required_string(raw_entry.get("chat_id"), "stored callback chat_id")
        action = _required_string(raw_entry.get("action"), "stored callback action")
        payload = _validated_payload(raw_entry.get("payload"))
        expires_at = _stored_aware_utc(raw_entry.get("expires_at_utc"), "stored callback expires_at")
        issued_at = _stored_aware_utc(raw_entry.get("issued_at_utc"), "stored callback issued_at")
        consume_once = raw_entry.get("consume_once")
        if not isinstance(consume_once, bool):
            raise ValueError("stored callback consume_once must be a boolean")
    except (TypeError, ValueError):
        return None
    return _StoredCallback(
        chat_id=chat_id,
        action=action,
        payload=payload,
        expires_at=expires_at,
        consume_once=consume_once,
        issued_at=issued_at,
    )


def _validated_payload(payload: object) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise ValueError("callback payload must be a JSON-compatible object")
    return _validated_json_object(payload)


def _validated_json_object(value: Mapping[object, object]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise ValueError("callback payload must be JSON-compatible with string object keys")
        _reject_absolute_path(key)
        result[key] = _validated_json_value(item)
    return result


def _validated_json_value(value: object) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        if isinstance(value, str):
            _reject_absolute_path(value)
        return value
    if isinstance(value, float):
        if not isfinite(value):
            raise ValueError("callback payload must contain finite JSON-compatible numbers")
        return value
    if isinstance(value, list):
        return [_validated_json_value(item) for item in value]
    if isinstance(value, Mapping):
        return _validated_json_object(value)
    raise ValueError("callback payload must contain only JSON-compatible values")


def _reject_absolute_path(value: str) -> None:
    if PurePosixPath(value).is_absolute() or PureWindowsPath(value).is_absolute():
        raise ValueError("callback payload must not contain an absolute path")


def _required_string(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value


def _stored_aware_utc(value: object, label: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be an ISO-8601 string")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{label} must be an ISO-8601 string") from exc
    return _aware_utc(parsed, label)


def _aware_utc(value: object, label: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{label} must be timezone-aware")
    return value.astimezone(timezone.utc)
