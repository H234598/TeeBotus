from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class WirtelprimpfStateError(ValueError):
    """Raised when encrypted Wirtelprimpf account state is not safe to migrate."""


def _default_subscription() -> dict[str, Any]:
    return {
        "enabled": False,
        "local_time": "08:00",
        "last_completed_local_date": None,
        "paused_reason": None,
        "version": 1,
    }


def _default_story_quota() -> dict[str, Any]:
    return {"reservations": []}


def _default_secret_agent() -> dict[str, Any]:
    return {
        "active_reservation": None,
        "last_provider_started_local_date": None,
    }


def _default_petting() -> dict[str, Any]:
    return {"last_asked_at_utc": None}


@dataclass(frozen=True)
class WirtelprimpfAccountState:
    schema_version: int = 1
    timezone: str = "Europe/Berlin"
    subscription: dict[str, Any] = field(default_factory=_default_subscription)
    story_quota: dict[str, Any] = field(default_factory=_default_story_quota)
    secret_agent: dict[str, Any] = field(default_factory=_default_secret_agent)
    petting: dict[str, Any] = field(default_factory=_default_petting)
    pending_dialog: dict[str, Any] | None = None
    callback_tokens: dict[str, dict[str, Any]] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None = None) -> WirtelprimpfAccountState:
        if data is None:
            source: dict[str, Any] = {}
        elif isinstance(data, Mapping):
            source = deepcopy(dict(data))
        else:
            raise WirtelprimpfStateError("wirtelprimpf state must be an object")

        raw_schema = source.get("schema_version", 0)
        if isinstance(raw_schema, bool) or not isinstance(raw_schema, int) or raw_schema < 0:
            raise WirtelprimpfStateError("wirtelprimpf schema_version must be a non-negative integer")
        if raw_schema > 1:
            raise WirtelprimpfStateError(f"unsupported schema_version: {raw_schema}")

        timezone = source.get("timezone", "Europe/Berlin")
        if not isinstance(timezone, str) or not timezone.strip():
            raise WirtelprimpfStateError("wirtelprimpf timezone must be a non-empty string")
        try:
            ZoneInfo(timezone)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise WirtelprimpfStateError("wirtelprimpf timezone is unknown") from exc

        subscription = _merged_mapping(source, "subscription", _default_subscription())
        _validate_subscription(subscription)
        story_quota = _merged_mapping(source, "story_quota", _default_story_quota())
        reservations = story_quota.get("reservations")
        if not isinstance(reservations, list) or any(not isinstance(item, Mapping) for item in reservations):
            raise WirtelprimpfStateError("wirtelprimpf story_quota.reservations must be a list of objects")
        secret_agent = _merged_mapping(source, "secret_agent", _default_secret_agent())
        _validate_optional_mapping(secret_agent.get("active_reservation"), "secret_agent.active_reservation")
        _validate_optional_string(
            secret_agent.get("last_provider_started_local_date"),
            "secret_agent.last_provider_started_local_date",
        )
        petting = _merged_mapping(source, "petting", _default_petting())
        _validate_optional_string(petting.get("last_asked_at_utc"), "petting.last_asked_at_utc")

        pending_dialog = source.get("pending_dialog")
        _validate_optional_mapping(pending_dialog, "pending_dialog")
        callback_tokens_raw = source.get("callback_tokens", {})
        if not isinstance(callback_tokens_raw, Mapping):
            raise WirtelprimpfStateError("wirtelprimpf callback_tokens must be an object")
        callback_tokens: dict[str, dict[str, Any]] = {}
        for token, token_state in callback_tokens_raw.items():
            if not isinstance(token, str) or not isinstance(token_state, Mapping):
                raise WirtelprimpfStateError("wirtelprimpf callback_tokens entries must be named objects")
            callback_tokens[token] = deepcopy(dict(token_state))

        known = {
            "schema_version",
            "timezone",
            "subscription",
            "story_quota",
            "secret_agent",
            "petting",
            "pending_dialog",
            "callback_tokens",
        }
        return cls(
            schema_version=1,
            timezone=timezone,
            subscription=subscription,
            story_quota=story_quota,
            secret_agent=secret_agent,
            petting=petting,
            pending_dialog=None if pending_dialog is None else deepcopy(dict(pending_dialog)),
            callback_tokens=callback_tokens,
            extra={key: deepcopy(value) for key, value in source.items() if key not in known},
        )

    def to_mapping(self) -> dict[str, Any]:
        result = deepcopy(self.extra)
        result.update(
            {
                "schema_version": 1,
                "timezone": self.timezone,
                "subscription": deepcopy(self.subscription),
                "story_quota": deepcopy(self.story_quota),
                "secret_agent": deepcopy(self.secret_agent),
                "petting": deepcopy(self.petting),
                "pending_dialog": deepcopy(self.pending_dialog),
                "callback_tokens": deepcopy(self.callback_tokens),
            }
        )
        return result


def _merged_mapping(source: Mapping[str, Any], name: str, defaults: dict[str, Any]) -> dict[str, Any]:
    raw = source.get(name)
    if raw is None:
        return deepcopy(defaults)
    if not isinstance(raw, Mapping):
        raise WirtelprimpfStateError(f"wirtelprimpf {name} must be an object")
    result = deepcopy(defaults)
    result.update(deepcopy(dict(raw)))
    return result


def _validate_subscription(subscription: Mapping[str, Any]) -> None:
    if not isinstance(subscription.get("enabled"), bool):
        raise WirtelprimpfStateError("wirtelprimpf subscription.enabled must be a boolean")
    local_time = subscription.get("local_time")
    if not isinstance(local_time, str) or not _valid_local_time(local_time):
        raise WirtelprimpfStateError("wirtelprimpf subscription.local_time must be HH:MM")
    _validate_optional_string(
        subscription.get("last_completed_local_date"),
        "subscription.last_completed_local_date",
    )
    _validate_optional_string(subscription.get("paused_reason"), "subscription.paused_reason")
    version = subscription.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise WirtelprimpfStateError("wirtelprimpf subscription.version must be a positive integer")


def _valid_local_time(value: str) -> bool:
    parts = value.split(":")
    if len(parts) != 2 or any(len(part) != 2 or not part.isdigit() for part in parts):
        return False
    hours, minutes = (int(part) for part in parts)
    return 0 <= hours <= 23 and 0 <= minutes <= 59


def _validate_optional_string(value: object, name: str) -> None:
    if value is not None and not isinstance(value, str):
        raise WirtelprimpfStateError(f"wirtelprimpf {name} must be a string or null")


def _validate_optional_mapping(value: object, name: str) -> None:
    if value is not None and not isinstance(value, Mapping):
        raise WirtelprimpfStateError(f"wirtelprimpf {name} must be an object or null")
