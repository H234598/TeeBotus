from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, cast
from uuid import uuid4

from TeeBotus.features.wirtelprimpf.models import WirtelprimpfAccountState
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

        def mutate(state: WirtelprimpfAccountState) -> tuple[WirtelprimpfAccountState, None]:
            reservations = self._current_reservations(state, checked_now, prune_reserved=False)
            for reservation in reservations:
                if reservation["reservation_id"] != checked_reservation_id:
                    continue
                current = cast(QuotaStatus, reservation["status"])
                target = _finalized_status(provider_request_started)
                if current in _COUNTED_STATUSES:
                    return state, None
                if current == "released" and target == "released":
                    return state, None
                reservation["status"] = target
                reservation["finalized_at_utc"] = checked_now.isoformat()
                return self._with_reservations(state, reservations), None
            raise ValueError(f"unknown reservation: {checked_reservation_id}")

        self.store.mutate(checked_account_id, mutate)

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

        return self.store.mutate(checked_account_id, mutate)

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
