from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


_LOCAL_TIME_RE = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")


class SchedulingError(ValueError):
    """Raised when a local scheduling value cannot be resolved safely."""


@dataclass(frozen=True, slots=True)
class LocalDayInterval:
    local_date: date
    start_utc: datetime
    end_utc: datetime


@dataclass(frozen=True, slots=True)
class DigestSubscription:
    enabled: bool
    local_time: time
    timezone_name: str
    last_completed_local_date: date | None
    paused_reason: str | None
    version: int

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise SchedulingError("subscription enabled must be boolean")
        if not isinstance(self.local_time, time) or self.local_time.tzinfo is not None:
            raise SchedulingError("subscription local time must be a naive time")
        _zone(self.timezone_name)
        if self.last_completed_local_date is not None and (
            not isinstance(self.last_completed_local_date, date)
            or isinstance(self.last_completed_local_date, datetime)
        ):
            raise SchedulingError("last completed local date is invalid")
        if self.paused_reason is not None and (
            not isinstance(self.paused_reason, str) or not self.paused_reason
        ):
            raise SchedulingError("paused reason must be null or non-empty")
        if (
            isinstance(self.version, bool)
            or not isinstance(self.version, int)
            or self.version < 1
        ):
            raise SchedulingError("subscription version must be positive")


def parse_local_time(value: str) -> time:
    if not isinstance(value, str):
        raise SchedulingError("local time must use HH:MM")
    match = _LOCAL_TIME_RE.fullmatch(value)
    if match is None:
        raise SchedulingError("local time must use HH:MM")
    return time(int(match.group(1)), int(match.group(2)))


def resolve_local_wall_time(day: date, wall_time: time, timezone_name: str) -> datetime:
    if not isinstance(day, date) or isinstance(day, datetime):
        raise SchedulingError("local day is invalid")
    if not isinstance(wall_time, time) or wall_time.tzinfo is not None:
        raise SchedulingError("local wall time must be naive")
    zone = _zone(timezone_name)
    initial = datetime.combine(day, wall_time)
    for offset in range(181):
        candidate = initial + timedelta(minutes=offset)
        valid: set[datetime] = set()
        for fold in (0, 1):
            aware = candidate.replace(tzinfo=zone, fold=fold)
            as_utc = aware.astimezone(timezone.utc)
            roundtrip = as_utc.astimezone(zone)
            if roundtrip.replace(tzinfo=None) == candidate:
                valid.add(as_utc)
        if valid:
            return min(valid)
    raise SchedulingError("local wall time has no valid instant within 180 minutes")


def previous_completed_local_day_interval(
    now_utc: datetime,
    timezone_name: str,
) -> LocalDayInterval:
    checked_now = _aware_utc(now_utc)
    zone = _zone(timezone_name)
    local_date = checked_now.astimezone(zone).date() - timedelta(days=1)
    return local_day_interval(local_date, timezone_name)


def local_day_interval(local_date: date, timezone_name: str) -> LocalDayInterval:
    if not isinstance(local_date, date) or isinstance(local_date, datetime):
        raise SchedulingError("local day is invalid")
    start = resolve_local_wall_time(local_date, time(0), timezone_name)
    end = resolve_local_wall_time(
        local_date + timedelta(days=1), time(0), timezone_name
    )
    return LocalDayInterval(local_date=local_date, start_utc=start, end_utc=end)


def due_digest_local_date(
    subscription: DigestSubscription,
    now_utc: datetime,
    catchup: timedelta,
) -> date | None:
    if not isinstance(subscription, DigestSubscription):
        raise SchedulingError("subscription is invalid")
    if not isinstance(catchup, timedelta) or catchup <= timedelta(0):
        raise SchedulingError("digest catchup must be positive")
    if not subscription.enabled or subscription.paused_reason is not None:
        return None
    checked_now = _aware_utc(now_utc)
    local_today = checked_now.astimezone(_zone(subscription.timezone_name)).date()
    for delivery_day in (local_today, local_today - timedelta(days=1)):
        scheduled = resolve_local_wall_time(
            delivery_day,
            subscription.local_time,
            subscription.timezone_name,
        )
        if scheduled > checked_now:
            continue
        if checked_now - scheduled > catchup:
            return None
        digest_day = delivery_day - timedelta(days=1)
        if (
            subscription.last_completed_local_date is not None
            and subscription.last_completed_local_date >= digest_day
        ):
            return None
        return digest_day
    return None


def next_subscription_run(
    subscription: DigestSubscription, now_utc: datetime
) -> datetime:
    checked_now = _aware_utc(now_utc)
    local_today = checked_now.astimezone(_zone(subscription.timezone_name)).date()
    for offset in range(3):
        candidate = resolve_local_wall_time(
            local_today + timedelta(days=offset),
            subscription.local_time,
            subscription.timezone_name,
        )
        if candidate > checked_now:
            return candidate
    raise SchedulingError("could not resolve next subscription run")


def _zone(name: str) -> ZoneInfo:
    if not isinstance(name, str) or not name:
        raise SchedulingError("timezone name must be non-empty")
    try:
        return ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise SchedulingError("timezone name is unknown") from exc


def _aware_utc(value: datetime) -> datetime:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise SchedulingError("scheduling time must be timezone-aware")
    return value.astimezone(timezone.utc)
