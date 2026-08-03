from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

import pytest

from TeeBotus.features.wirtelprimpf.scheduling import (
    DigestSubscription,
    SchedulingError,
    due_digest_local_date,
    next_subscription_run,
    parse_local_time,
    previous_completed_local_day_interval,
    resolve_local_wall_time,
)


def _subscription(
    *,
    local_time: time = time(8),
    last_completed: date | None = None,
    enabled: bool = True,
    paused_reason: str | None = None,
) -> DigestSubscription:
    return DigestSubscription(
        enabled=enabled,
        local_time=local_time,
        timezone_name="Europe/Berlin",
        last_completed_local_date=last_completed,
        paused_reason=paused_reason,
        version=1,
    )


@pytest.mark.parametrize(
    ("value", "expected"), [("00:00", time(0)), ("23:59", time(23, 59))]
)
def test_parse_local_time_accepts_strict_hhmm(value: str, expected: time) -> None:
    assert parse_local_time(value) == expected


@pytest.mark.parametrize("value", ["24:00", "8:7", "08:60", "morgen", " 08:00 "])
def test_parse_local_time_rejects_noncanonical_values(value: str) -> None:
    with pytest.raises(SchedulingError):
        parse_local_time(value)


def test_previous_day_interval_handles_spring_dst() -> None:
    interval = previous_completed_local_day_interval(
        datetime(2026, 3, 30, 6, tzinfo=timezone.utc),
        "Europe/Berlin",
    )

    assert interval.local_date == date(2026, 3, 29)
    assert interval.end_utc - interval.start_utc == timedelta(hours=23)


def test_previous_day_interval_handles_autumn_dst() -> None:
    interval = previous_completed_local_day_interval(
        datetime(2026, 10, 26, 6, tzinfo=timezone.utc),
        "Europe/Berlin",
    )

    assert interval.local_date == date(2026, 10, 25)
    assert interval.end_utc - interval.start_utc == timedelta(hours=25)


def test_nonexistent_spring_wall_time_moves_to_first_valid_minute() -> None:
    resolved = resolve_local_wall_time(date(2026, 3, 29), time(2, 30), "Europe/Berlin")

    assert resolved == datetime(2026, 3, 29, 1, 0, tzinfo=timezone.utc)


def test_ambiguous_autumn_wall_time_uses_earlier_utc_occurrence() -> None:
    resolved = resolve_local_wall_time(date(2026, 10, 25), time(2, 30), "Europe/Berlin")

    assert resolved == datetime(2026, 10, 25, 0, 30, tzinfo=timezone.utc)


def test_due_selection_respects_exact_schedule_and_completion() -> None:
    subscription = _subscription(last_completed=date(2026, 8, 1))
    due_at = datetime(2026, 8, 3, 6, 0, tzinfo=timezone.utc)

    assert (
        due_digest_local_date(
            subscription, due_at - timedelta(microseconds=1), timedelta(hours=36)
        )
        is None
    )
    assert due_digest_local_date(subscription, due_at, timedelta(hours=36)) == date(
        2026, 8, 2
    )
    assert (
        due_digest_local_date(
            _subscription(last_completed=date(2026, 8, 2)),
            due_at + timedelta(hours=1),
            timedelta(hours=36),
        )
        is None
    )


def test_restart_within_catchup_chooses_latest_day_once() -> None:
    subscription = _subscription()
    now = datetime(2026, 8, 4, 7, 0, tzinfo=timezone.utc)

    assert due_digest_local_date(subscription, now, timedelta(hours=36)) == date(
        2026, 8, 3
    )
    assert (
        due_digest_local_date(
            _subscription(last_completed=date(2026, 8, 3)),
            now,
            timedelta(hours=36),
        )
        is None
    )


def test_outage_beyond_catchup_skips_old_days_and_uses_latest_schedule() -> None:
    subscription = _subscription(last_completed=date(2026, 7, 1))
    now = datetime(2026, 8, 10, 10, 0, tzinfo=timezone.utc)

    assert due_digest_local_date(subscription, now, timedelta(hours=36)) == date(
        2026, 8, 9
    )


def test_paused_or_disabled_subscription_is_never_due() -> None:
    now = datetime(2026, 8, 3, 10, 0, tzinfo=timezone.utc)

    assert (
        due_digest_local_date(_subscription(enabled=False), now, timedelta(hours=36))
        is None
    )
    assert (
        due_digest_local_date(
            _subscription(paused_reason="blocked"),
            now,
            timedelta(hours=36),
        )
        is None
    )


def test_subscription_rejects_datetime_as_completed_local_date() -> None:
    with pytest.raises(SchedulingError, match="last completed local date"):
        _subscription(last_completed=datetime(2026, 8, 2, 12))  # type: ignore[arg-type]


def test_next_subscription_run_is_strictly_after_now() -> None:
    subscription = _subscription()
    at_schedule = datetime(2026, 8, 3, 6, 0, tzinfo=timezone.utc)

    assert next_subscription_run(subscription, at_schedule) == datetime(
        2026,
        8,
        4,
        6,
        0,
        tzinfo=timezone.utc,
    )
