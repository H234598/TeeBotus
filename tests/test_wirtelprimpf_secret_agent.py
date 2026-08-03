from __future__ import annotations

import multiprocessing
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from TeeBotus.features.wirtelprimpf.models import DeleteMessageJob
from TeeBotus.features.wirtelprimpf.quota import SecretAgentQuotaService
from TeeBotus.features.wirtelprimpf.state import WirtelprimpfAccountStateStore
from TeeBotus.runtime.accounts import (
    AccountStore,
    StaticSecretProvider,
    telegram_identity_key,
)
from tests.test_wirtelprimpf_feature import _event, _harness, _texts


NOW = datetime(2026, 7, 30, 8, tzinfo=timezone.utc)


class FixedCatRng:
    def choice(self, values: tuple[str, ...]) -> str:
        assert values == ("morticia", "gomez")
        return "gomez"


def _store(root: Path) -> tuple[WirtelprimpfAccountStateStore, str]:
    accounts = AccountStore(
        root,
        "WirtelprimpfBot",
        StaticSecretProvider(b"s" * 32),
    )
    account_id = accounts.resolve_or_create_account(telegram_identity_key(42))
    return WirtelprimpfAccountStateStore(accounts), account_id


def _quota(root: Path) -> tuple[SecretAgentQuotaService, str]:
    store, account_id = _store(root)
    return SecretAgentQuotaService(store, max_per_day=1), account_id


def test_secret_agent_quota_rejects_more_than_one_per_day(tmp_path: Path) -> None:
    store, _account_id = _store(tmp_path / "accounts")

    with pytest.raises(ValueError, match="exactly one"):
        SecretAgentQuotaService(store, max_per_day=2)


def _reserve_and_finalize(
    quota: SecretAgentQuotaService,
    account_id: str,
    *,
    key: str,
    now: datetime,
    timezone_name: str = "Europe/Berlin",
    provider_started: bool | None = True,
) -> None:
    decision = quota.reserve(
        account_id,
        idempotency_key=key,
        timezone_name=timezone_name,
        now=now,
    )
    assert decision.allowed
    quota.finalize(
        account_id,
        decision.reservation_id,
        provider_request_started=provider_started,
        timezone_name=timezone_name,
        now=now + timedelta(minutes=1),
    )


def test_second_secret_agent_same_local_day_is_rejected(tmp_path: Path) -> None:
    quota, account_id = _quota(tmp_path / "accounts")
    _reserve_and_finalize(quota, account_id, key="first", now=NOW)

    second = quota.reserve(
        account_id,
        idempotency_key="second",
        timezone_name="Europe/Berlin",
        now=NOW + timedelta(hours=12),
    )

    assert second.allowed is False


def test_next_local_calendar_day_is_allowed(tmp_path: Path) -> None:
    quota, account_id = _quota(tmp_path / "accounts")
    _reserve_and_finalize(quota, account_id, key="first", now=NOW)

    next_day = quota.reserve(
        account_id,
        idempotency_key="next-day",
        timezone_name="Europe/Berlin",
        now=datetime(2026, 7, 31, 0, tzinfo=timezone.utc),
    )

    assert next_day.allowed


def test_timezone_switch_cannot_create_second_start_in_either_local_day(
    tmp_path: Path,
) -> None:
    quota, account_id = _quota(tmp_path / "accounts")
    _reserve_and_finalize(quota, account_id, key="berlin", now=NOW)

    still_new_york_day = quota.reserve(
        account_id,
        idempotency_key="new-york-too-early",
        timezone_name="America/New_York",
        now=datetime(2026, 7, 31, 1, tzinfo=timezone.utc),
    )
    new_york_next_day = quota.reserve(
        account_id,
        idempotency_key="new-york-next-day",
        timezone_name="America/New_York",
        now=datetime(2026, 7, 31, 5, tzinfo=timezone.utc),
    )

    assert still_new_york_day.allowed is False
    assert new_york_next_day.allowed


@pytest.mark.parametrize(
    ("provider_started", "allowed"),
    [(False, True), (None, False)],
)
def test_preflight_releases_but_unknown_timeout_counts_conservatively(
    tmp_path: Path,
    provider_started: bool | None,
    allowed: bool,
) -> None:
    quota, account_id = _quota(tmp_path / "accounts")
    _reserve_and_finalize(
        quota,
        account_id,
        key="first",
        now=NOW,
        provider_started=provider_started,
    )

    follow_up = quota.reserve(
        account_id,
        idempotency_key="follow-up",
        timezone_name="Europe/Berlin",
        now=NOW + timedelta(hours=1),
    )

    assert follow_up.allowed is allowed


def test_active_provider_job_past_lease_has_no_false_retry_timestamp(
    tmp_path: Path,
) -> None:
    store, account_id = _store(tmp_path / "accounts")
    quota = SecretAgentQuotaService(
        store,
        max_per_day=1,
        reservation_lease=timedelta(minutes=5),
        active_idempotency_key=lambda _key: True,
    )
    quota.reserve(
        account_id,
        idempotency_key="still-running",
        timezone_name="Europe/Berlin",
        now=NOW,
    )

    blocked = quota.reserve(
        account_id,
        idempotency_key="retry",
        timezone_name="Europe/Berlin",
        now=NOW + timedelta(minutes=6),
    )

    assert blocked.allowed is False
    assert blocked.next_allowed_at is None


def test_finalize_rejects_integer_provider_start_flag(tmp_path: Path) -> None:
    quota, account_id = _quota(tmp_path / "accounts")
    decision = quota.reserve(
        account_id,
        idempotency_key="invalid-result",
        timezone_name="Europe/Berlin",
        now=NOW,
    )

    with pytest.raises(ValueError, match="provider_request_started"):
        quota.finalize(
            account_id,
            decision.reservation_id,
            provider_request_started=1,  # type: ignore[arg-type]
            timezone_name="Europe/Berlin",
            now=NOW,
        )


def _parallel_reserve(
    root: str,
    account_id: str,
    key: str,
    start: object,
    results: object,
) -> None:
    store = WirtelprimpfAccountStateStore(
        AccountStore(
            Path(root),
            "WirtelprimpfBot",
            StaticSecretProvider(b"s" * 32),
        )
    )
    quota = SecretAgentQuotaService(store, max_per_day=1)
    start.wait()
    decision = quota.reserve(
        account_id,
        idempotency_key=key,
        timezone_name="Europe/Berlin",
        now=NOW,
    )
    results.put(decision.allowed)


def test_parallel_secret_requests_get_at_most_one_reservation(tmp_path: Path) -> None:
    root = tmp_path / "accounts"
    _quota_service, account_id = _quota(root)
    context = multiprocessing.get_context("fork")
    start = context.Event()
    results = context.Queue()
    processes = [
        context.Process(
            target=_parallel_reserve,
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


def _button_token(result: object, label: str) -> str:
    return next(
        button.text
        for action in _texts(result)
        for button in action.buttons
        if button.label == label
    )


def test_secret_agent_menu_admits_private_generation_with_server_side_cat(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path, secret_agent_rng=FixedCatRng())
    menu = harness.feature.process(_event("/geheimagent"), harness.account_id)
    assert menu is not None
    assert tuple(button.label for button in _texts(menu)[0].buttons) == (
        "⏱ Nach 60 Sekunden löschen",
        "👁 Bestmöglicher Sichtschutz",
    )

    selected = harness.feature.process(
        _event(
            _button_token(menu, "👁 Bestmöglicher Sichtschutz"),
            callback_query_id="secret-callback",
            event_id="telegram:secret-1",
        ),
        harness.account_id,
    )

    assert selected is not None
    jobs = [job for job in harness.job_store.list_jobs() if job.kind == "generation"]
    assert len(jobs) == 1
    job = jobs[0]
    assert job.request is not None
    assert job.request.operation == "secret_agent"
    assert job.request.secret_agent_cat == "gomez"
    assert job.request.publish is False
    assert job.payload["protection_mode"] == "best_effort"
    assert job.payload["timezone_name"] == harness.account_state.read(
        harness.account_id
    ).timezone
    assert not ({"account_id", "chat_id", "identity_key"} & job.request.to_mapping().keys())
    assert harness.lifecycle[-1] == "runner:wake"


def test_full_queue_rejects_before_secret_agent_quota_reservation(tmp_path: Path) -> None:
    harness = _harness(tmp_path, secret_agent_rng=FixedCatRng())
    harness.feature.config = replace(harness.feature.config, queue_capacity=1)
    occupied = harness.job_store.try_admit(
        job_id="occupied",
        idempotency_key="occupied",
        capacity=1,
        now=harness.clock.current,
    )
    assert occupied.status == "admitted"
    before = harness.account_state.read(harness.account_id).secret_agent
    menu = harness.feature.process(_event("/geheimagent"), harness.account_id)
    assert menu is not None

    rejected = harness.feature.process(
        _event(
            _button_token(menu, "⏱ Nach 60 Sekunden löschen"),
            callback_query_id="queue-full-callback",
            event_id="telegram:queue-full-secret",
        ),
        harness.account_id,
    )

    assert rejected is not None
    assert harness.account_state.read(harness.account_id).secret_agent == before


def test_delete_message_job_round_trip_contains_only_control_data() -> None:
    job = DeleteMessageJob(
        job_id="delete-secret-101",
        account_id="account-1",
        route={
            "channel": "telegram",
            "chat_id": "123",
            "chat_type": "private",
            "adapter_slot": 1,
        },
        message_id="101",
        due_at_utc=(NOW + timedelta(seconds=60)).isoformat(),
        attempts=0,
        last_error_class=None,
    )

    persisted = job.to_mapping()

    assert DeleteMessageJob.from_mapping(persisted) == job
    serialized = json.dumps(persisted, sort_keys=True)
    assert "image" not in serialized.casefold()
    assert "prompt" not in serialized.casefold()
