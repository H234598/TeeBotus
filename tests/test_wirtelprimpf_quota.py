from __future__ import annotations

import multiprocessing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from TeeBotus.features.wirtelprimpf.quota import StoryQuotaService
from TeeBotus.features.wirtelprimpf.state import WirtelprimpfAccountStateStore
from TeeBotus.runtime.accounts import AccountStore, StaticSecretProvider, telegram_identity_key


NOW = datetime(2026, 8, 3, 12, 0, tzinfo=timezone.utc)
TEST_SECRET = b"q" * 32


def _account_store(root: Path) -> AccountStore:
    return AccountStore(root, "WirtelprimpfBot", StaticSecretProvider(TEST_SECRET))


def _quota(
    root: Path,
    *,
    max_count: int = 6,
    reservation_lease: timedelta = timedelta(minutes=5),
    active_idempotency_key: object = None,
) -> tuple[StoryQuotaService, str]:
    account_store = _account_store(root)
    account_id = account_store.resolve_or_create_account(telegram_identity_key(42))
    kwargs = {}
    if active_idempotency_key is not None:
        kwargs["active_idempotency_key"] = active_idempotency_key
    quota = StoryQuotaService(
        WirtelprimpfAccountStateStore(account_store),
        max_count=max_count,
        window=timedelta(hours=1),
        reservation_lease=reservation_lease,
        **kwargs,
    )
    return quota, account_id


def _reserve_in_process(root: str, account_id: str, key: str, start: object, results: object) -> None:
    quota = StoryQuotaService(
        WirtelprimpfAccountStateStore(_account_store(Path(root))),
        max_count=6,
        window=timedelta(hours=1),
        reservation_lease=timedelta(minutes=5),
    )
    start.wait()
    decision = quota.reserve(account_id, idempotency_key=key, now=NOW + timedelta(minutes=1))
    results.put(decision.allowed)


def test_seventh_story_request_within_rolling_hour_is_rejected(tmp_path: Path) -> None:
    quota, account_id = _quota(tmp_path / "accounts")
    for index in range(6):
        decision = quota.reserve(account_id, idempotency_key=f"e{index}", now=NOW)
        assert decision.allowed
        quota.finalize(
            account_id,
            decision.reservation_id,
            provider_request_started=True,
            now=NOW + timedelta(seconds=index),
        )

    denied = quota.reserve(account_id, idempotency_key="e6", now=NOW + timedelta(minutes=59))

    assert denied.allowed is False
    assert denied.next_allowed_at == NOW + timedelta(hours=1)


def test_quota_reopens_after_oldest_started_attempt_leaves_window(tmp_path: Path) -> None:
    quota, account_id = _quota(tmp_path / "accounts", max_count=1)
    first = quota.reserve(account_id, idempotency_key="old", now=NOW)
    quota.finalize(account_id, first.reservation_id, provider_request_started=True, now=NOW)

    reopened = quota.reserve(
        account_id,
        idempotency_key="new",
        now=NOW + timedelta(hours=1, microseconds=1),
    )

    assert reopened.allowed


def test_duplicate_event_returns_existing_reservation(tmp_path: Path) -> None:
    quota, account_id = _quota(tmp_path / "accounts")

    first = quota.reserve(account_id, idempotency_key="event-1", now=NOW)
    duplicate = quota.reserve(account_id, idempotency_key="event-1", now=NOW + timedelta(seconds=1))

    assert duplicate == first


@pytest.mark.parametrize("provider_started", [False, None])
def test_finalize_classifies_preflight_and_indeterminate_attempts(
    tmp_path: Path,
    provider_started: bool | None,
) -> None:
    quota, account_id = _quota(tmp_path / "accounts", max_count=1)
    reservation = quota.reserve(account_id, idempotency_key="event-1", now=NOW)

    quota.finalize(
        account_id,
        reservation.reservation_id,
        provider_request_started=provider_started,
        now=NOW,
    )
    follow_up = quota.reserve(account_id, idempotency_key="event-2", now=NOW)

    assert follow_up.allowed is (provider_started is False)


def test_stale_quota_finalize_does_not_recreate_deleted_account_state(
    tmp_path: Path,
) -> None:
    quota, account_id = _quota(tmp_path / "accounts", max_count=1)
    reservation = quota.reserve(account_id, idempotency_key="event-1", now=NOW)
    quota.store.delete(account_id)

    with pytest.raises(ValueError, match="unknown reservation"):
        quota.finalize(
            account_id,
            reservation.reservation_id,
            provider_request_started=True,
            now=NOW,
        )

    assert "wirtelprimpf" not in quota.store.account_store.read_agent_state(account_id)


def test_stale_reservation_check_does_not_recreate_deleted_account_state(
    tmp_path: Path,
) -> None:
    quota, account_id = _quota(tmp_path / "accounts", max_count=1)
    reservation = quota.reserve(account_id, idempotency_key="event-1", now=NOW)
    quota.store.delete(account_id)

    reserved = quota.is_reserved(
        account_id,
        reservation.reservation_id,
        idempotency_key="event-1",
        now=NOW,
    )

    assert reserved is False
    assert "wirtelprimpf" not in quota.store.account_store.read_agent_state(account_id)


def test_pending_reservations_prevent_overbooking(tmp_path: Path) -> None:
    quota, account_id = _quota(tmp_path / "accounts", max_count=1)
    assert quota.reserve(account_id, idempotency_key="pending", now=NOW).allowed

    denied = quota.reserve(account_id, idempotency_key="second", now=NOW)

    assert denied.allowed is False
    assert denied.next_allowed_at == NOW + timedelta(minutes=5)


def test_stale_never_started_reservation_expires_after_lease(tmp_path: Path) -> None:
    quota, account_id = _quota(
        tmp_path / "accounts",
        max_count=1,
        reservation_lease=timedelta(minutes=1),
    )
    assert quota.reserve(account_id, idempotency_key="orphan", now=NOW).allowed

    replacement = quota.reserve(
        account_id,
        idempotency_key="replacement",
        now=NOW + timedelta(minutes=1, microseconds=1),
    )

    assert replacement.allowed


def test_active_job_keeps_expired_pending_reservation(tmp_path: Path) -> None:
    quota, account_id = _quota(
        tmp_path / "accounts",
        max_count=1,
        reservation_lease=timedelta(minutes=1),
        active_idempotency_key=lambda key: key == "queued-event",
    )
    assert quota.reserve(account_id, idempotency_key="queued-event", now=NOW).allowed

    denied = quota.reserve(
        account_id,
        idempotency_key="new-event",
        now=NOW + timedelta(minutes=2),
    )

    assert denied.allowed is False
    assert denied.next_allowed_at is None


def test_two_processes_cannot_reserve_seventh_slot(tmp_path: Path) -> None:
    root = tmp_path / "accounts"
    quota, account_id = _quota(root)
    for index in range(5):
        decision = quota.reserve(account_id, idempotency_key=f"seed-{index}", now=NOW)
        quota.finalize(account_id, decision.reservation_id, provider_request_started=True, now=NOW)

    context = multiprocessing.get_context("fork")
    start = context.Event()
    results = context.Queue()
    processes = [
        context.Process(
            target=_reserve_in_process,
            args=(str(root), account_id, f"parallel-{index}", start, results),
        )
        for index in range(2)
    ]
    for process in processes:
        process.start()
    start.set()
    for process in processes:
        process.join(10)

    assert all(process.exitcode == 0 for process in processes)
    assert sorted(results.get(timeout=2) for _process in processes) == [False, True]


def test_finalize_is_idempotent_and_cannot_downgrade_started_attempt(tmp_path: Path) -> None:
    quota, account_id = _quota(tmp_path / "accounts", max_count=1)
    reservation = quota.reserve(account_id, idempotency_key="event-1", now=NOW)
    quota.finalize(account_id, reservation.reservation_id, provider_request_started=True, now=NOW)

    quota.finalize(account_id, reservation.reservation_id, provider_request_started=False, now=NOW)

    assert quota.reserve(account_id, idempotency_key="event-2", now=NOW).allowed is False


def test_released_duplicate_keeps_original_reservation_without_occupying_slot(tmp_path: Path) -> None:
    quota, account_id = _quota(tmp_path / "accounts", max_count=1)
    original = quota.reserve(account_id, idempotency_key="event-1", now=NOW)
    quota.finalize(account_id, original.reservation_id, provider_request_started=False, now=NOW)

    duplicate = quota.reserve(account_id, idempotency_key="event-1", now=NOW + timedelta(seconds=1))
    unrelated = quota.reserve(account_id, idempotency_key="event-2", now=NOW + timedelta(seconds=1))

    assert duplicate.reservation_id == original.reservation_id
    assert unrelated.allowed


def test_provider_start_gate_accepts_only_matching_reserved_entry(tmp_path: Path) -> None:
    quota, account_id = _quota(tmp_path / "accounts")
    reservation = quota.reserve(account_id, idempotency_key="event-1", now=NOW)

    assert quota.is_reserved(
        account_id,
        reservation.reservation_id,
        idempotency_key="event-1",
        now=NOW,
    )
    assert not quota.is_reserved(
        account_id,
        reservation.reservation_id,
        idempotency_key="other-event",
        now=NOW,
    )
    quota.finalize(account_id, reservation.reservation_id, provider_request_started=False, now=NOW)
    assert not quota.is_reserved(
        account_id,
        reservation.reservation_id,
        idempotency_key="event-1",
        now=NOW,
    )


def test_active_pending_reservation_has_no_promised_release_time(tmp_path: Path) -> None:
    quota, account_id = _quota(
        tmp_path / "accounts",
        max_count=1,
        active_idempotency_key=lambda key: key == "queued-event",
    )
    quota.reserve(account_id, idempotency_key="queued-event", now=NOW)

    denied = quota.reserve(account_id, idempotency_key="new-event", now=NOW + timedelta(seconds=1))

    assert denied.next_allowed_at is None


def test_old_counted_active_job_stays_idempotent_without_occupying_new_window(tmp_path: Path) -> None:
    quota, account_id = _quota(
        tmp_path / "accounts",
        max_count=1,
        active_idempotency_key=lambda key: key == "delivering-event",
    )
    old = quota.reserve(account_id, idempotency_key="delivering-event", now=NOW)
    quota.finalize(account_id, old.reservation_id, provider_request_started=True, now=NOW)

    replacement = quota.reserve(
        account_id,
        idempotency_key="new-event",
        now=NOW + timedelta(hours=1, seconds=1),
    )
    quota.finalize(
        account_id,
        old.reservation_id,
        provider_request_started=False,
        now=NOW + timedelta(hours=1, seconds=1),
    )

    assert replacement.allowed
    duplicate = quota.reserve(
        account_id,
        idempotency_key="delivering-event",
        now=NOW + timedelta(hours=1, seconds=2),
    )
    assert duplicate.reservation_id == old.reservation_id


def test_quota_rejects_naive_time_and_unknown_reservation(tmp_path: Path) -> None:
    quota, account_id = _quota(tmp_path / "accounts")

    with pytest.raises(ValueError, match="timezone-aware"):
        quota.reserve(account_id, idempotency_key="event-1", now=NOW.replace(tzinfo=None))
    with pytest.raises(ValueError, match="unknown reservation"):
        quota.finalize(
            account_id,
            "missing",
            provider_request_started=False,
            now=NOW,
        )
    with pytest.raises(ValueError, match="true, false, or null"):
        quota.finalize(
            account_id,
            quota.reserve(account_id, idempotency_key="event-2", now=NOW).reservation_id,
            provider_request_started=1,  # type: ignore[arg-type]
            now=NOW,
        )
