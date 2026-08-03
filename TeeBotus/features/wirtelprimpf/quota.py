from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal, cast
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from TeeBotus.features.wirtelprimpf.models import WirtelprimpfAccountState
from TeeBotus.features.wirtelprimpf.scheduling import local_day_interval
from TeeBotus.features.wirtelprimpf.state import WirtelprimpfAccountStateStore


QuotaStatus = Literal["reserved", "provider_started", "released", "indeterminate_started"]
_COUNTED_STATUSES = frozenset({"provider_started", "indeterminate_started"})


@dataclass(frozen=True)
class QuotaDecision:
    allowed: bool
    reservation_id: str = ""
    next_allowed_at: datetime | None = None


class StoryQuotaService:
    def __init__(
        self,
        store: WirtelprimpfAccountStateStore,
        *,
        max_count: int,
        window: timedelta,
        reservation_lease: timedelta = timedelta(minutes=5),
        active_idempotency_key: Callable[[str], bool] | None = None,
    ) -> None:
        if isinstance(max_count, bool) or not isinstance(max_count, int) or max_count < 1:
            raise ValueError("story quota max_count must be a positive integer")
        if not isinstance(window, timedelta) or window <= timedelta(0):
            raise ValueError("story quota window must be positive")
        if not isinstance(reservation_lease, timedelta) or reservation_lease <= timedelta(0):
            raise ValueError("story quota reservation lease must be positive")
        self.store = store
        self.max_count = max_count
        self.window = window
        self.reservation_lease = reservation_lease
        self._active_idempotency_key = active_idempotency_key or (lambda _key: False)

    def reserve(
        self,
        account_id: str,
        *,
        idempotency_key: str,
        now: datetime,
    ) -> QuotaDecision:
        checked_account_id = _required_text(account_id, "account_id")
        checked_key = _required_text(idempotency_key, "idempotency_key")
        checked_now = _aware_utc(now)

        def mutate(state: WirtelprimpfAccountState) -> tuple[WirtelprimpfAccountState, QuotaDecision]:
            reservations = self._current_reservations(state, checked_now)
            for reservation in reservations:
                if reservation["idempotency_key"] == checked_key:
                    return self._with_reservations(state, reservations), QuotaDecision(
                        True,
                        cast(str, reservation["reservation_id"]),
                    )

            occupied = [
                reservation
                for reservation in reservations
                if reservation["status"] == "reserved"
                or (
                    reservation["status"] in _COUNTED_STATUSES
                    and _parsed_utc(cast(str, reservation["finalized_at_utc"])) + self.window
                    > checked_now
                )
            ]
            if len(occupied) >= self.max_count:
                return self._with_reservations(state, reservations), QuotaDecision(
                    False,
                    next_allowed_at=self._next_allowed_at(occupied, checked_now),
                )

            reservation_id = uuid4().hex
            reservations.append(
                {
                    "reservation_id": reservation_id,
                    "idempotency_key": checked_key,
                    "status": "reserved",
                    "reserved_at_utc": checked_now.isoformat(),
                    "expires_at_utc": (checked_now + self.reservation_lease).isoformat(),
                    "finalized_at_utc": None,
                }
            )
            return self._with_reservations(state, reservations), QuotaDecision(True, reservation_id)

        return self.store.mutate(checked_account_id, mutate)

    def finalize(
        self,
        account_id: str,
        reservation_id: str,
        *,
        provider_request_started: bool | None,
        now: datetime,
    ) -> None:
        checked_account_id = _required_text(account_id, "account_id")
        checked_reservation_id = _required_text(reservation_id, "reservation_id")
        if provider_request_started is not True and provider_request_started is not False and provider_request_started is not None:
            raise ValueError("provider_request_started must be true, false, or null")
        checked_now = _aware_utc(now)

        def mutate(state: WirtelprimpfAccountState) -> tuple[WirtelprimpfAccountState, bool]:
            reservations = self._current_reservations(state, checked_now, prune_reserved=False)
            for reservation in reservations:
                if reservation["reservation_id"] != checked_reservation_id:
                    continue
                current = cast(QuotaStatus, reservation["status"])
                target = _finalized_status(provider_request_started)
                if current in _COUNTED_STATUSES:
                    return state, True
                if current == "released" and target == "released":
                    return state, True
                reservation["status"] = target
                reservation["finalized_at_utc"] = checked_now.isoformat()
                return self._with_reservations(state, reservations), True
            raise ValueError(f"unknown reservation: {checked_reservation_id}")

        finalized = self.store.mutate_if_present(
            checked_account_id,
            mutate,
            missing_result=False,
        )
        if finalized is False:
            raise ValueError(f"unknown reservation: {checked_reservation_id}")

    def is_reserved(
        self,
        account_id: str,
        reservation_id: str,
        *,
        idempotency_key: str,
        now: datetime,
    ) -> bool:
        checked_account_id = _required_text(account_id, "account_id")
        checked_reservation_id = _required_text(reservation_id, "reservation_id")
        checked_key = _required_text(idempotency_key, "idempotency_key")
        checked_now = _aware_utc(now)

        def mutate(state: WirtelprimpfAccountState) -> tuple[WirtelprimpfAccountState, bool]:
            reservations = self._current_reservations(state, checked_now)
            reserved = any(
                reservation["reservation_id"] == checked_reservation_id
                and reservation["idempotency_key"] == checked_key
                and reservation["status"] == "reserved"
                for reservation in reservations
            )
            return self._with_reservations(state, reservations), reserved

        return self.store.mutate_if_present(
            checked_account_id,
            mutate,
            missing_result=False,
        )

    def _current_reservations(
        self,
        state: WirtelprimpfAccountState,
        now: datetime,
        *,
        prune_reserved: bool = True,
    ) -> list[dict[str, Any]]:
        raw_reservations = state.story_quota.get("reservations")
        if not isinstance(raw_reservations, list):
            raise ValueError("story quota reservations must be a list")
        current: list[dict[str, Any]] = []
        for raw in raw_reservations:
            reservation = _validated_reservation(raw)
            status = reservation["status"]
            if status in _COUNTED_STATUSES:
                finalized_at = _parsed_utc(cast(str, reservation["finalized_at_utc"]))
                if finalized_at + self.window <= now and not self._reservation_is_active(
                    cast(str, reservation["idempotency_key"])
                ):
                    continue
            elif status == "released":
                finalized_at = _parsed_utc(cast(str, reservation["finalized_at_utc"]))
                if finalized_at + self.window <= now and not self._reservation_is_active(
                    cast(str, reservation["idempotency_key"])
                ):
                    continue
            elif prune_reserved:
                expires_at = _parsed_utc(cast(str, reservation["expires_at_utc"]))
                if expires_at <= now and not self._reservation_is_active(
                    cast(str, reservation["idempotency_key"])
                ):
                    continue
            current.append(reservation)
        return current

    def _reservation_is_active(self, idempotency_key: str) -> bool:
        try:
            return bool(self._active_idempotency_key(idempotency_key))
        except Exception:
            return True

    def _next_allowed_at(
        self,
        reservations: list[dict[str, Any]],
        now: datetime,
    ) -> datetime | None:
        candidates: list[datetime] = []
        for reservation in reservations:
            if reservation["status"] == "reserved":
                if self._reservation_is_active(cast(str, reservation["idempotency_key"])):
                    continue
                expires_at = _parsed_utc(cast(str, reservation["expires_at_utc"]))
                if expires_at > now:
                    candidates.append(expires_at)
            else:
                finalized_at = _parsed_utc(cast(str, reservation["finalized_at_utc"]))
                candidates.append(finalized_at + self.window)
        return min(candidates) if candidates else None

    @staticmethod
    def _with_reservations(
        state: WirtelprimpfAccountState,
        reservations: list[dict[str, Any]],
    ) -> WirtelprimpfAccountState:
        quota = deepcopy(state.story_quota)
        quota["reservations"] = deepcopy(reservations)
        return replace(state, story_quota=quota)


class SecretAgentQuotaService:
    def __init__(
        self,
        store: WirtelprimpfAccountStateStore,
        *,
        max_per_day: int,
        reservation_lease: timedelta = timedelta(minutes=5),
        active_idempotency_key: Callable[[str], bool] | None = None,
    ) -> None:
        if isinstance(max_per_day, bool) or max_per_day != 1:
            raise ValueError("secret-agent quota max_per_day must be exactly one")
        if not isinstance(reservation_lease, timedelta) or reservation_lease <= timedelta(0):
            raise ValueError("secret-agent quota reservation lease must be positive")
        self.store = store
        self.max_per_day = max_per_day
        self.reservation_lease = reservation_lease
        self._active_idempotency_key = active_idempotency_key or (lambda _key: False)

    def reserve(
        self,
        account_id: str,
        *,
        idempotency_key: str,
        timezone_name: str,
        now: datetime,
    ) -> QuotaDecision:
        checked_account_id = _required_text(account_id, "account_id")
        checked_key = _required_text(idempotency_key, "idempotency_key")
        checked_zone = _timezone_name(timezone_name)
        checked_now = _aware_utc(now)

        def mutate(
            state: WirtelprimpfAccountState,
        ) -> tuple[WirtelprimpfAccountState, QuotaDecision]:
            secret = deepcopy(state.secret_agent)
            starts = _secret_starts(secret.get("provider_starts"))
            active = _secret_reservation(secret.get("active_reservation"))
            if active is not None and active["idempotency_key"] == checked_key:
                return state, QuotaDecision(True, cast(str, active["reservation_id"]))
            for started in starts:
                if started["idempotency_key"] == checked_key:
                    return state, QuotaDecision(
                        True,
                        cast(str, started["reservation_id"]),
                    )

            if active is not None:
                expires_at = _parsed_utc(active["expires_at_utc"])
                if expires_at > checked_now:
                    return state, QuotaDecision(False, next_allowed_at=expires_at)
                if self._reservation_is_active(cast(str, active["idempotency_key"])):
                    return state, QuotaDecision(False)
                starts.append(_secret_start_from_reservation(active, expires_at))
                active = None

            blocking_ends = sorted(
                end
                for started in starts
                if (end := _secret_block_end(started, checked_zone)) > checked_now
            )
            if blocking_ends:
                secret["active_reservation"] = deepcopy(active)
                secret["provider_starts"] = deepcopy(starts[-64:])
                return replace(state, secret_agent=secret), QuotaDecision(
                    False,
                    next_allowed_at=blocking_ends[-1],
                )

            reservation_id = uuid4().hex
            local_date = checked_now.astimezone(ZoneInfo(checked_zone)).date().isoformat()
            active = {
                "reservation_id": reservation_id,
                "idempotency_key": checked_key,
                "timezone_name": checked_zone,
                "local_date": local_date,
                "reserved_at_utc": checked_now.isoformat(),
                "expires_at_utc": (checked_now + self.reservation_lease).isoformat(),
            }
            secret["active_reservation"] = active
            secret["provider_starts"] = deepcopy(starts[-64:])
            return replace(state, secret_agent=secret), QuotaDecision(True, reservation_id)

        return self.store.mutate(checked_account_id, mutate)

    def finalize(
        self,
        account_id: str,
        reservation_id: str,
        *,
        provider_request_started: bool | None,
        timezone_name: str,
        now: datetime,
    ) -> None:
        checked_account_id = _required_text(account_id, "account_id")
        checked_id = _required_text(reservation_id, "reservation_id")
        if not (
            provider_request_started is True
            or provider_request_started is False
            or provider_request_started is None
        ):
            raise ValueError("provider_request_started must be true, false, or null")
        checked_zone = _timezone_name(timezone_name)
        checked_now = _aware_utc(now)

        def mutate(
            state: WirtelprimpfAccountState,
        ) -> tuple[WirtelprimpfAccountState, bool]:
            secret = deepcopy(state.secret_agent)
            starts = _secret_starts(secret.get("provider_starts"))
            if any(started["reservation_id"] == checked_id for started in starts):
                return state, True
            active = _secret_reservation(secret.get("active_reservation"))
            if active is None or active["reservation_id"] != checked_id:
                raise ValueError(f"unknown secret-agent reservation: {checked_id}")
            if active["timezone_name"] != checked_zone:
                raise ValueError("secret-agent reservation timezone changed during attempt")
            secret["active_reservation"] = None
            if provider_request_started is not False:
                started = _secret_start_from_reservation(active, checked_now)
                starts.append(started)
                secret["provider_starts"] = deepcopy(starts[-64:])
                secret["last_provider_started_local_date"] = started["local_date"]
                secret["last_provider_started_timezone"] = started["timezone_name"]
                secret["last_provider_started_at_utc"] = started["started_at_utc"]
                secret["last_provider_started_reservation_id"] = started[
                    "reservation_id"
                ]
            else:
                secret["provider_starts"] = deepcopy(starts[-64:])
            return replace(state, secret_agent=secret), True

        finalized = self.store.mutate_if_present(
            checked_account_id,
            mutate,
            missing_result=False,
        )
        if finalized is False:
            raise ValueError(f"unknown secret-agent reservation: {checked_id}")

    def is_reserved(
        self,
        account_id: str,
        reservation_id: str,
        *,
        idempotency_key: str,
        now: datetime,
    ) -> bool:
        checked_now = _aware_utc(now)
        state = self.store.read(_required_text(account_id, "account_id"))
        active = _secret_reservation(state.secret_agent.get("active_reservation"))
        return bool(
            active is not None
            and active["reservation_id"] == _required_text(
                reservation_id,
                "reservation_id",
            )
            and active["idempotency_key"] == _required_text(
                idempotency_key,
                "idempotency_key",
            )
            and (
                _parsed_utc(active["expires_at_utc"]) > checked_now
                or self._reservation_is_active(
                    cast(str, active["idempotency_key"])
                )
            )
        )

    def _reservation_is_active(self, idempotency_key: str) -> bool:
        try:
            return bool(self._active_idempotency_key(idempotency_key))
        except Exception:
            return True


def _secret_reservation(value: object) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping) or set(value) != {
        "reservation_id",
        "idempotency_key",
        "timezone_name",
        "local_date",
        "reserved_at_utc",
        "expires_at_utc",
    }:
        raise ValueError("secret-agent active reservation is invalid")
    reservation = deepcopy(dict(value))
    _required_text(reservation["reservation_id"], "reservation_id")
    _required_text(reservation["idempotency_key"], "idempotency_key")
    _timezone_name(reservation["timezone_name"])
    local_date = date.fromisoformat(
        _required_text(reservation["local_date"], "local_date")
    )
    reserved_at = _parsed_utc(reservation["reserved_at_utc"])
    expires_at = _parsed_utc(reservation["expires_at_utc"])
    if expires_at <= reserved_at:
        raise ValueError("secret-agent reservation expiry must follow reservation")
    if reserved_at.astimezone(ZoneInfo(cast(str, reservation["timezone_name"]))).date() != local_date:
        raise ValueError("secret-agent reservation local date is inconsistent")
    return reservation


def _secret_starts(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ValueError("secret-agent provider starts must be a list")
    starts: list[dict[str, Any]] = []
    for raw in value:
        if not isinstance(raw, Mapping) or set(raw) != {
            "reservation_id",
            "idempotency_key",
            "timezone_name",
            "local_date",
            "started_at_utc",
        }:
            raise ValueError("secret-agent provider start is invalid")
        started = deepcopy(dict(raw))
        _required_text(started["reservation_id"], "reservation_id")
        _required_text(started["idempotency_key"], "idempotency_key")
        timezone_name = _timezone_name(started["timezone_name"])
        local_date = date.fromisoformat(
            _required_text(started["local_date"], "local_date")
        )
        started_at = _parsed_utc(started["started_at_utc"])
        if started_at.astimezone(ZoneInfo(timezone_name)).date() != local_date:
            raise ValueError("secret-agent provider start local date is inconsistent")
        starts.append(started)
    return starts


def _secret_start_from_reservation(
    reservation: Mapping[str, Any],
    started_at: datetime,
) -> dict[str, Any]:
    timezone_name = cast(str, reservation["timezone_name"])
    checked_started = _aware_utc(started_at)
    return {
        "reservation_id": reservation["reservation_id"],
        "idempotency_key": reservation["idempotency_key"],
        "timezone_name": timezone_name,
        "local_date": checked_started.astimezone(ZoneInfo(timezone_name)).date().isoformat(),
        "started_at_utc": checked_started.isoformat(),
    }


def _secret_block_end(started: Mapping[str, Any], requested_timezone: str) -> datetime:
    started_at = _parsed_utc(started["started_at_utc"])
    original_end = local_day_interval(
        date.fromisoformat(cast(str, started["local_date"])),
        cast(str, started["timezone_name"]),
    ).end_utc
    requested_date = started_at.astimezone(ZoneInfo(requested_timezone)).date()
    requested_end = local_day_interval(requested_date, requested_timezone).end_utc
    return max(original_end, requested_end)


def _timezone_name(value: object) -> str:
    checked = _required_text(value, "timezone_name")
    try:
        ZoneInfo(checked)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ValueError("secret-agent quota timezone is unknown") from exc
    return checked


def _validated_reservation(value: object) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("story quota reservation must be an object")
    expected = {
        "reservation_id",
        "idempotency_key",
        "status",
        "reserved_at_utc",
        "expires_at_utc",
        "finalized_at_utc",
    }
    if set(value) != expected:
        raise ValueError("story quota reservation fields are invalid")
    reservation = deepcopy(dict(value))
    _required_text(reservation["reservation_id"], "reservation_id")
    _required_text(reservation["idempotency_key"], "idempotency_key")
    status = reservation["status"]
    if status not in {"reserved", "provider_started", "released", "indeterminate_started"}:
        raise ValueError("story quota reservation status is invalid")
    reserved_at = _parsed_utc(reservation["reserved_at_utc"])
    expires_at = _parsed_utc(reservation["expires_at_utc"])
    if expires_at <= reserved_at:
        raise ValueError("story quota reservation expiry must follow reservation time")
    finalized_raw = reservation["finalized_at_utc"]
    if status == "reserved":
        if finalized_raw is not None:
            raise ValueError("reserved story quota entry cannot be finalized")
    else:
        finalized_at = _parsed_utc(finalized_raw)
        if finalized_at < reserved_at:
            raise ValueError("story quota finalization cannot precede reservation")
    return reservation


def _finalized_status(provider_request_started: bool | None) -> QuotaStatus:
    if provider_request_started is True:
        return "provider_started"
    if provider_request_started is False:
        return "released"
    return "indeterminate_started"


def _required_text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"story quota {name} must be a non-empty string")
    return value.strip()


def _aware_utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("story quota time must be timezone-aware")
    return value.astimezone(timezone.utc)


def _parsed_utc(value: object) -> datetime:
    if not isinstance(value, str) or not value:
        raise ValueError("story quota timestamp must be an ISO datetime")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("story quota timestamp must be an ISO datetime") from exc
    return _aware_utc(parsed)
