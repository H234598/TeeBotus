from __future__ import annotations

import multiprocessing
import json
import hashlib
import threading
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from TeeBotus.adapters.telegram_runtime import TelegramAPIError, TelegramNetworkError
from TeeBotus.features.wirtelprimpf import worker as worker_module
from TeeBotus.features.wirtelprimpf.copy import SECRET_BUSY_TEXT
from TeeBotus.features.wirtelprimpf.models import (
    DeleteMessageJob,
    GeneratorArtifact,
    GeneratorPublication,
    GeneratorRequest,
    GeneratorResult,
    JobCheckpoint,
    WirtelprimpfJob,
)
from TeeBotus.features.wirtelprimpf.quota import SecretAgentQuotaService
from TeeBotus.features.wirtelprimpf.state import WirtelprimpfAccountStateStore
from TeeBotus.features.wirtelprimpf.worker import WirtelprimpfJobRunner
from TeeBotus.runtime.accounts import (
    AccountStore,
    StaticSecretProvider,
    telegram_identity_key,
)
from tests.test_wirtelprimpf_feature import FeatureHarness, _event, _harness, _texts
from tests.test_wirtelprimpf_worker import (
    _NoProviderClient,
    _job,
    _request,
    _result,
    _write_png,
)


NOW = datetime(2026, 7, 30, 8, tzinfo=timezone.utc)


class FixedCatRng:
    def choice(self, values: tuple[str, ...]) -> str:
        assert values == ("morticia", "gomez")
        return "gomez"


class SecretTelegramAPI:
    def __init__(self) -> None:
        self.photos: list[dict[str, object]] = []
        self.deleted: list[tuple[int, int]] = []

    def send_photo(
        self,
        chat_id: str,
        _data: bytes,
        _filename: str,
        _content_type: str,
        **kwargs: object,
    ) -> int:
        self.photos.append({"chat_id": chat_id, **kwargs})
        return 101

    def delete_message(self, chat_id: int, message_id: int) -> None:
        self.deleted.append((chat_id, message_id))


class DeleteOutcomeAPI(SecretTelegramAPI):
    def __init__(self, outcomes: list[Exception | None]) -> None:
        super().__init__()
        self.outcomes = outcomes

    def delete_message(self, chat_id: int, message_id: int) -> None:
        super().delete_message(chat_id, message_id)
        outcome = self.outcomes.pop(0) if self.outcomes else None
        if outcome is not None:
            raise outcome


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


def test_stale_secret_agent_finalize_does_not_recreate_deleted_account_state(
    tmp_path: Path,
) -> None:
    quota, account_id = _quota(tmp_path / "accounts")
    reservation = quota.reserve(
        account_id,
        idempotency_key="stale-secret-agent",
        timezone_name="Europe/Berlin",
        now=NOW,
    )
    quota.store.delete(account_id)

    with pytest.raises(ValueError, match="unknown secret-agent reservation"):
        quota.finalize(
            account_id,
            reservation.reservation_id,
            provider_request_started=True,
            timezone_name="Europe/Berlin",
            now=NOW + timedelta(minutes=1),
        )

    assert "wirtelprimpf" not in quota.store.account_store.read_agent_state(account_id)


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
    reservation = quota.reserve(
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
    assert quota.is_reserved(
        account_id,
        reservation.reservation_id,
        idempotency_key="still-running",
        now=NOW + timedelta(minutes=6),
    )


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


def test_second_secret_agent_selection_uses_exact_busy_copy(tmp_path: Path) -> None:
    harness = _harness(tmp_path, secret_agent_rng=FixedCatRng())
    first_menu = harness.feature.process(_event("/geheimagent"), harness.account_id)
    assert first_menu is not None
    harness.feature.process(
        _event(
            _button_token(first_menu, "⏱ Nach 60 Sekunden löschen"),
            callback_query_id="first-secret-callback",
            event_id="telegram:first-secret",
        ),
        harness.account_id,
    )
    second_menu = harness.feature.process(
        _event("/geheimagent", event_id="telegram:second-menu"),
        harness.account_id,
    )
    assert second_menu is not None

    denied = harness.feature.process(
        _event(
            _button_token(second_menu, "👁 Bestmöglicher Sichtschutz"),
            callback_query_id="second-secret-callback",
            event_id="telegram:second-secret",
        ),
        harness.account_id,
    )

    assert denied is not None
    assert [action.text for action in _texts(denied)] == [SECRET_BUSY_TEXT]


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


def test_generation_completion_and_delete_enqueue_are_one_store_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _harness(tmp_path, secret_agent_rng=FixedCatRng())
    menu = harness.feature.process(_event("/geheimagent"), harness.account_id)
    assert menu is not None
    harness.feature.process(
        _event(
            _button_token(menu, "⏱ Nach 60 Sekunden löschen"),
            callback_query_id="atomic-delete-callback",
            event_id="telegram:atomic-delete",
        ),
        harness.account_id,
    )
    generation = harness.job_store.claim_next(
        worker_id="atomic-worker",
        now=harness.clock.current,
        lease_seconds=120,
        digest_adapter_slot=1,
    )
    assert generation is not None
    due_at = harness.clock.current + timedelta(seconds=60)
    delete = DeleteMessageJob(
        job_id="delete-atomic-101",
        account_id=harness.account_id,
        route={
            "channel": "telegram",
            "chat_id": "123",
            "chat_type": "private",
            "adapter_slot": 1,
        },
        message_id="101",
        due_at_utc=due_at.isoformat(),
        attempts=0,
        last_error_class=None,
    )
    followup = WirtelprimpfJob(
        job_id=delete.job_id,
        idempotency_key=f"secret-agent-delete:{generation.job_id}",
        kind="delete",
        created_at_utc=harness.clock.current.isoformat(),
        due_at_utc=delete.due_at_utc,
        max_attempts=100,
        payload=delete.to_mapping(),
    )
    writes = 0
    original_write = harness.job_store._write_payload

    def recording_write(payload: dict[str, object]) -> None:
        nonlocal writes
        writes += 1
        original_write(payload)

    monkeypatch.setattr(harness.job_store, "_write_payload", recording_write)

    harness.job_store.complete_with_followup(
        generation.job_id,
        followup,
        checkpoint=JobCheckpoint(
            stage="secret_agent_delete_scheduled",
            data={"delete_job_id": delete.job_id},
            updated_at_utc=harness.clock.current.isoformat(),
        ),
    )

    assert writes == 1
    assert harness.job_store.get(generation.job_id).status == "completed"
    queued_delete = harness.job_store.get(delete.job_id)
    assert queued_delete.status == "queued"
    assert [event.status for event in queued_delete.history] == ["admitting", "queued"]
    admitted = harness.job_store.try_admit(
        job_id="generation-after-delete",
        idempotency_key="generation-after-delete",
        capacity=1,
        now=harness.clock.current,
    )
    assert admitted.status == "admitted"
    claimed_delete = harness.job_store.claim_next(
        worker_id="delete-worker",
        now=due_at,
        lease_seconds=60,
        digest_adapter_slot=1,
    )
    assert claimed_delete is not None
    assert claimed_delete.job_id == delete.job_id


def _secret_result(request: GeneratorRequest, image_path: Path) -> GeneratorResult:
    image_bytes = image_path.read_bytes()
    return GeneratorResult(
        schema_version=1,
        request_id=request.request_id,
        generator_version="test-generator",
        status="succeeded",
        provider_request_started=True,
        generation_id="secret-generation-1",
        operation="secret_agent",
        cat_identity=request.secret_agent_cat,
        created_at_utc=NOW.isoformat(),
        story_volume=None,
        story_title="",
        artifacts=(
            GeneratorArtifact(
                kind="image",
                local_path=str(image_path),
                repo_path=None,
                sha256=hashlib.sha256(image_bytes).hexdigest(),
                bytes=len(image_bytes),
            ),
        ),
        publication=GeneratorPublication(
            repository_updated=False,
            commit_sha="",
            push_status="not_requested",
        ),
        warnings=(),
    )


@pytest.mark.parametrize(
    ("mode_label", "has_spoiler"),
    [
        ("⏱ Nach 60 Sekunden löschen", False),
        ("👁 Bestmöglicher Sichtschutz", True),
    ],
)
def test_secret_agent_delivery_is_protected_and_restart_deletes_after_60_seconds(
    tmp_path: Path,
    mode_label: str,
    has_spoiler: bool,
) -> None:
    harness = _harness(tmp_path, secret_agent_rng=FixedCatRng())
    identity_key = telegram_identity_key(42)
    harness.context.account_store.update_identity_route(
        identity_key,
        channel="telegram",
        chat_id="123",
        chat_type="private",
        adapter_slot=1,
    )
    menu = harness.feature.process(_event("/geheimagent"), harness.account_id)
    assert menu is not None
    selected = harness.feature.process(
        _event(
            _button_token(menu, mode_label),
            callback_query_id="secret-delivery-callback",
            event_id="telegram:secret-delivery",
        ),
        harness.account_id,
    )
    assert selected is not None
    generation = next(
        job for job in harness.job_store.list_jobs() if job.kind == "generation"
    )
    assert generation.request is not None
    secret_dir = tmp_path / "secret-agents"
    secret_dir.mkdir()
    image_path = secret_dir / "agent.png"
    _write_png(image_path)
    api = SecretTelegramAPI()
    runner = WirtelprimpfJobRunner(
        job_store=harness.job_store,
        generator_client=_NoProviderClient(_secret_result(generation.request, image_path)),
        slot=1,
        worker_id="secret-worker-1",
        quota=harness.quota,
        secret_agent_quota=harness.secret_agent_quota,
        account_state=harness.account_state,
        telegram_api=api,
        config=harness.feature.config,
    )

    delivered = runner.run_once(now=harness.clock.current)

    assert delivered.status == "completed"
    assert api.photos == [
        {
            "chat_id": "123",
            "caption": "",
            "protect_content": True,
            "has_spoiler": has_spoiler,
            "disable_notification": False,
        }
    ]
    delete_job = next(job for job in harness.job_store.list_jobs() if job.kind == "delete")
    assert delete_job.status == "queued"
    assert delete_job.max_attempts > harness.feature.config.delete_max_age_seconds
    delete_created_at = datetime.fromisoformat(delete_job.created_at_utc)
    assert all(
        datetime.fromisoformat(event.at_utc) >= delete_created_at
        for event in delete_job.history
    )
    assert delete_job.due_at_utc is not None
    due_at = datetime.fromisoformat(delete_job.due_at_utc)
    assert harness.clock.current + timedelta(seconds=60) <= due_at
    assert due_at < harness.clock.current + timedelta(seconds=61)
    persisted_delete = DeleteMessageJob.from_mapping(delete_job.payload)
    assert persisted_delete.message_id == "101"
    assert persisted_delete.route["adapter_slot"] == 1
    assert runner.run_once(now=due_at - timedelta(seconds=1)).status == "idle"

    restarted = WirtelprimpfJobRunner(
        job_store=harness.job_store,
        generator_client=_NoProviderClient(_secret_result(generation.request, image_path)),
        slot=1,
        worker_id="secret-worker-2",
        quota=harness.quota,
        secret_agent_quota=harness.secret_agent_quota,
        account_state=harness.account_state,
        telegram_api=api,
        config=harness.feature.config,
    )
    deleted = restarted.run_once(now=due_at)

    assert deleted.status == "completed"
    assert api.deleted == [(123, 101)]
    assert all(job.job_id != delete_job.job_id for job in harness.job_store.list_jobs())


def test_restart_after_sent_checkpoint_recovers_by_delete_deadline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _harness(tmp_path, secret_agent_rng=FixedCatRng())
    identity_key = telegram_identity_key(42)
    harness.context.account_store.update_identity_route(
        identity_key,
        channel="telegram",
        chat_id="123",
        chat_type="private",
        adapter_slot=1,
    )
    menu = harness.feature.process(_event("/geheimagent"), harness.account_id)
    assert menu is not None
    harness.feature.process(
        _event(
            _button_token(menu, "⏱ Nach 60 Sekunden löschen"),
            callback_query_id="restart-after-send-callback",
            event_id="telegram:restart-after-send",
        ),
        harness.account_id,
    )
    generation = next(
        job for job in harness.job_store.list_jobs() if job.kind == "generation"
    )
    assert generation.request is not None
    secret_dir = tmp_path / "secret-agents"
    secret_dir.mkdir()
    image_path = secret_dir / "agent.png"
    _write_png(image_path)
    result = _secret_result(generation.request, image_path)
    api = SecretTelegramAPI()
    runner = WirtelprimpfJobRunner(
        job_store=harness.job_store,
        generator_client=_NoProviderClient(result),
        slot=1,
        worker_id="crashing-secret-worker",
        quota=harness.quota,
        secret_agent_quota=harness.secret_agent_quota,
        account_state=harness.account_state,
        telegram_api=api,
        config=harness.feature.config,
    )
    original_complete = harness.job_store.complete_with_followup

    def crash_before_atomic_completion(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt("simulated process loss")

    monkeypatch.setattr(
        harness.job_store,
        "complete_with_followup",
        crash_before_atomic_completion,
    )
    with pytest.raises(KeyboardInterrupt, match="process loss"):
        runner.run_once(now=harness.clock.current)

    persisted = harness.job_store.get(generation.job_id)
    assert persisted.status == "delivering"
    assert persisted.checkpoint is not None
    delivery = persisted.checkpoint.data["secret_agent_delivery"]
    assert isinstance(delivery, dict)
    sent_at = datetime.fromisoformat(str(delivery["sent_at_utc"]))
    lease_expires = datetime.fromisoformat(str(persisted.lease_expires_at_utc))
    assert lease_expires <= sent_at + timedelta(seconds=60)
    monkeypatch.setattr(
        harness.job_store,
        "complete_with_followup",
        original_complete,
    )
    restarted = WirtelprimpfJobRunner(
        job_store=harness.job_store,
        generator_client=_NoProviderClient(result),
        slot=1,
        worker_id="restarted-secret-worker",
        quota=harness.quota,
        secret_agent_quota=harness.secret_agent_quota,
        account_state=harness.account_state,
        telegram_api=api,
        config=harness.feature.config,
    )

    recovered = restarted.run_once(now=lease_expires)
    deleted = restarted.run_once(now=sent_at + timedelta(seconds=60))

    assert recovered.status == "completed"
    assert deleted.status == "completed"
    assert len(api.photos) == 1
    assert api.deleted == [(123, 101)]


def _queue_delete_job(
    harness: FeatureHarness,
    *,
    created_at: datetime,
    due_at: datetime,
    job_id: str = "delete-test-101",
    adapter_slot: int = 1,
) -> WirtelprimpfJob:
    delete = DeleteMessageJob(
        job_id=job_id,
        account_id=harness.account_id,
        route={
            "channel": "telegram",
            "chat_id": "123",
            "chat_type": "private",
            "adapter_slot": adapter_slot,
        },
        message_id="101",
        due_at_utc=due_at.isoformat(),
        attempts=0,
        last_error_class=None,
    )
    job = WirtelprimpfJob(
        job_id=delete.job_id,
        idempotency_key=f"delete-key:{delete.job_id}",
        kind="delete",
        created_at_utc=created_at.isoformat(),
        due_at_utc=delete.due_at_utc,
        max_attempts=64,
        payload=delete.to_mapping(),
    )
    admission = harness.job_store.try_admit(
        job_id=job.job_id,
        idempotency_key=job.idempotency_key,
        capacity=1,
        kind="delete",
        payload=job.payload,
        now=created_at,
    )
    assert admission.status == "admitted"
    harness.job_store.finalize_admission(job)
    return job


def _delete_runner(
    harness: FeatureHarness,
    api: object,
    *,
    worker_id: str = "delete-worker",
    slot: int = 1,
) -> WirtelprimpfJobRunner:
    return WirtelprimpfJobRunner(
        job_store=harness.job_store,
        generator_client=object(),  # type: ignore[arg-type]
        slot=slot,
        worker_id=worker_id,
        quota=harness.quota,
        secret_agent_quota=harness.secret_agent_quota,
        account_state=harness.account_state,
        telegram_api=api,
        config=harness.feature.config,
    )


def test_delete_message_not_found_is_success_without_retaining_route_data(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path)
    now = harness.clock.current
    job = _queue_delete_job(harness, created_at=now, due_at=now)
    api = DeleteOutcomeAPI(
        [TelegramAPIError("message to delete not found", status_code=400)]
    )

    cycle = _delete_runner(harness, api).run_once(now=now)

    assert cycle.status == "completed"
    assert all(current.job_id != job.job_id for current in harness.job_store.list_jobs())


def test_delete_drain_processes_only_jobs_already_due(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    now = harness.clock.current
    due = _queue_delete_job(
        harness,
        created_at=now,
        due_at=now,
        job_id="delete-due",
    )
    future = _queue_delete_job(
        harness,
        created_at=now,
        due_at=now + timedelta(minutes=1),
        job_id="delete-future",
    )
    generation = replace(
        _job(
            tmp_path,
            job_id="generation-due",
            idempotency_key="generation-due",
            request=replace(_request(), requested_at_utc=now.isoformat()),
        ),
        created_at_utc=now.isoformat(),
    )
    admission = harness.job_store.try_admit(
        job_id=generation.job_id,
        idempotency_key=generation.idempotency_key,
        capacity=1,
        kind=generation.kind,
        payload=generation.payload,
        now=now,
    )
    assert admission.status == "admitted"
    harness.job_store.finalize_admission(generation)
    api = SecretTelegramAPI()

    results = _delete_runner(harness, api).drain_due_deletes(now=now)

    remaining = {job.job_id: job for job in harness.job_store.list_jobs()}
    assert [(result.status, result.job_id) for result in results] == [
        ("completed", due.job_id)
    ]
    assert future.job_id in remaining
    assert generation.job_id in remaining
    assert api.deleted == [(123, 101)]


def test_delete_payload_must_match_job_envelope(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    now = harness.clock.current
    inner = DeleteMessageJob(
        job_id="inner-delete-101",
        account_id=harness.account_id,
        route={
            "channel": "telegram",
            "chat_id": "123",
            "chat_type": "private",
            "adapter_slot": 1,
        },
        message_id="101",
        due_at_utc=now.isoformat(),
        attempts=0,
        last_error_class=None,
    )
    outer = WirtelprimpfJob(
        job_id="outer-delete-101",
        idempotency_key="mismatched-delete-envelope",
        kind="delete",
        created_at_utc=now.isoformat(),
        due_at_utc=inner.due_at_utc,
        max_attempts=100,
        payload=inner.to_mapping(),
    )
    admission = harness.job_store.try_admit(
        job_id=outer.job_id,
        idempotency_key=outer.idempotency_key,
        capacity=1,
        kind="delete",
        payload=outer.payload,
        now=now,
    )
    assert admission.status == "admitted"
    harness.job_store.finalize_admission(outer)
    api = SecretTelegramAPI()

    cycle = _delete_runner(harness, api).run_once(now=now)

    assert cycle.status == "failed"
    assert harness.job_store.get(outer.job_id).status == "failed"
    assert api.deleted == []


def test_delete_429_uses_exact_retry_after_from_call_return(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _harness(tmp_path)
    now = harness.clock.current
    job = _queue_delete_job(harness, created_at=now, due_at=now)
    api = DeleteOutcomeAPI(
        [TelegramAPIError("rate limited", status_code=429, retry_after=17)]
    )
    ticks = iter((10.0, 10.0))
    monkeypatch.setattr(worker_module, "monotonic", lambda: next(ticks))

    cycle = _delete_runner(harness, api).run_once(now=now)

    retried = harness.job_store.get(job.job_id)
    assert cycle.status == "retry_wait"
    assert retried.available_at_utc == (now + timedelta(seconds=17)).isoformat()
    persisted = DeleteMessageJob.from_mapping(retried.payload)
    assert persisted.attempts == 1
    assert persisted.last_error_class == "TelegramAPIError"


@pytest.mark.parametrize(
    "error",
    [
        TelegramNetworkError("network unavailable"),
        TelegramAPIError("server unavailable", status_code=500),
    ],
)
def test_delete_network_and_5xx_use_bounded_exponential_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: TelegramAPIError,
) -> None:
    harness = _harness(tmp_path)
    now = harness.clock.current
    job = _queue_delete_job(harness, created_at=now, due_at=now)
    api = DeleteOutcomeAPI([error])
    ticks = iter((20.0, 20.0))
    monkeypatch.setattr(worker_module, "monotonic", lambda: next(ticks))

    first = _delete_runner(harness, api).run_once(now=now)

    retried = harness.job_store.get(job.job_id)
    assert first.status == "retry_wait"
    assert retried.available_at_utc == (now + timedelta(seconds=60)).isoformat()


def test_delete_5xx_backoff_doubles_on_second_attempt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _harness(tmp_path)
    now = harness.clock.current
    job = _queue_delete_job(harness, created_at=now, due_at=now)
    api = DeleteOutcomeAPI(
        [
            TelegramAPIError("server unavailable", status_code=500),
            TelegramAPIError("server unavailable", status_code=500),
        ]
    )
    ticks = iter((30.0, 30.0, 40.0, 40.0))
    monkeypatch.setattr(worker_module, "monotonic", lambda: next(ticks))
    runner = _delete_runner(harness, api)

    runner.run_once(now=now)
    second_now = now + timedelta(seconds=60)
    second = runner.run_once(now=second_now)

    retried = harness.job_store.get(job.job_id)
    assert second.status == "retry_wait"
    assert retried.available_at_utc == (second_now + timedelta(seconds=120)).isoformat()


@pytest.mark.parametrize("status_code", [400, 403])
def test_other_400_and_403_are_terminal_without_subscription_change(
    tmp_path: Path,
    status_code: int,
) -> None:
    harness = _harness(tmp_path)
    now = harness.clock.current
    job = _queue_delete_job(harness, created_at=now, due_at=now)
    before = harness.account_state.read(harness.account_id).subscription
    api = DeleteOutcomeAPI(
        [TelegramAPIError("terminal delete rejection", status_code=status_code)]
    )

    cycle = _delete_runner(harness, api).run_once(now=now)

    assert cycle.status == "failed"
    failed = harness.job_store.get(job.job_id)
    assert failed.status == "failed"
    assert failed.payload == {
        "attempts": 1,
        "last_error_class": "TelegramAPIError",
    }
    assert harness.account_state.read(harness.account_id).subscription == before


def test_delete_is_terminal_at_48_hour_health_deadline(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    now = harness.clock.current
    created_at = now - timedelta(hours=48)
    job = _queue_delete_job(harness, created_at=created_at, due_at=created_at)
    api = SecretTelegramAPI()

    cycle = _delete_runner(harness, api).run_once(now=now)

    failed = harness.job_store.get(job.job_id)
    assert cycle.status == "failed"
    assert failed.status == "failed"
    assert failed.last_error is not None
    assert failed.last_error.kind == "DeleteExpired"
    assert api.deleted == []


def test_delete_wrong_slot_waits_for_owner_slot(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    now = harness.clock.current
    job = _queue_delete_job(
        harness,
        created_at=now,
        due_at=now,
        adapter_slot=2,
    )
    api = SecretTelegramAPI()

    wrong = _delete_runner(harness, api, slot=1).run_once(now=now)
    owner = _delete_runner(harness, api, worker_id="slot-2", slot=2).run_once(now=now)

    assert wrong.status == "idle"
    assert owner.status == "completed"
    assert all(current.job_id != job.job_id for current in harness.job_store.list_jobs())
    assert api.deleted == [(123, 101)]


def test_future_delete_does_not_block_ordinary_work(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    now = harness.clock.current
    _queue_delete_job(
        harness,
        created_at=now,
        due_at=now + timedelta(hours=1),
    )
    request = replace(
        _request(),
        requested_at_utc=now.isoformat(),
    )
    ordinary = replace(
        _job(
            tmp_path,
            job_id="ordinary-after-delete",
            idempotency_key="ordinary-after-delete",
            request=request,
        ),
        created_at_utc=now.isoformat(),
    )
    admission = harness.job_store.try_admit(
        job_id=ordinary.job_id,
        idempotency_key=ordinary.idempotency_key,
        capacity=1,
        kind=ordinary.kind,
        payload=ordinary.payload,
        now=now,
    )
    assert admission.status == "admitted"
    harness.job_store.finalize_admission(ordinary)
    image_path = tmp_path / "ordinary.png"
    image_path.write_bytes(b"ordinary-image")
    delivered: list[str] = []
    runner = WirtelprimpfJobRunner(
        job_store=harness.job_store,
        generator_client=_NoProviderClient(_result(request, image_path)),
        slot=1,
        worker_id="ordinary-worker",
        quota=harness.quota,
        secret_agent_quota=harness.secret_agent_quota,
        account_state=harness.account_state,
        telegram_api=SecretTelegramAPI(),
        delivery_handler=lambda job, _result: delivered.append(job.job_id),
        config=harness.feature.config,
    )

    cycle = runner.run_once(now=now)

    assert cycle.status == "completed"
    assert delivered == [ordinary.job_id]


def test_two_workers_do_not_delete_same_message_twice(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    now = harness.clock.current
    _queue_delete_job(harness, created_at=now, due_at=now)
    api = SecretTelegramAPI()
    start = threading.Barrier(2)
    statuses: list[str] = []

    def run(worker_id: str) -> None:
        start.wait()
        statuses.append(
            _delete_runner(harness, api, worker_id=worker_id).run_once(now=now).status
        )

    workers = [threading.Thread(target=run, args=(f"worker-{index}",)) for index in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(10)

    assert sorted(statuses) == ["completed", "idle"]
    assert api.deleted == [(123, 101)]


@pytest.mark.parametrize("failure_point", ["send_checkpoint", "atomic_followup"])
def test_post_send_persistence_failure_synchronously_deletes_and_fails_critical(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_point: str,
) -> None:
    harness = _harness(tmp_path, secret_agent_rng=FixedCatRng())
    identity_key = telegram_identity_key(42)
    harness.context.account_store.update_identity_route(
        identity_key,
        channel="telegram",
        chat_id="123",
        chat_type="private",
        adapter_slot=1,
    )
    menu = harness.feature.process(_event("/geheimagent"), harness.account_id)
    assert menu is not None
    harness.feature.process(
        _event(
            _button_token(menu, "⏱ Nach 60 Sekunden löschen"),
            callback_query_id="persistence-failure-callback",
            event_id=f"telegram:persistence-failure:{failure_point}",
        ),
        harness.account_id,
    )
    generation = next(
        job for job in harness.job_store.list_jobs() if job.kind == "generation"
    )
    assert generation.request is not None
    secret_dir = tmp_path / "secret-agents"
    secret_dir.mkdir()
    image_path = secret_dir / "agent.png"
    _write_png(image_path)
    api = SecretTelegramAPI()
    runner = WirtelprimpfJobRunner(
        job_store=harness.job_store,
        generator_client=_NoProviderClient(_secret_result(generation.request, image_path)),
        slot=1,
        worker_id="persistence-failure-worker",
        quota=harness.quota,
        secret_agent_quota=harness.secret_agent_quota,
        account_state=harness.account_state,
        telegram_api=api,
        config=harness.feature.config,
    )

    def fail_persistence(*_args: object, **_kwargs: object) -> None:
        raise OSError("simulated encrypted state write failure")

    if failure_point == "send_checkpoint":
        original_checkpoint = runner._checkpoint

        def fail_send_checkpoint(
            job_id: str,
            stage: str,
            data: dict[str, object],
            now: datetime,
        ) -> None:
            if stage == "secret_agent_sent_pending_delete":
                fail_persistence()
            original_checkpoint(job_id, stage, data, now)

        monkeypatch.setattr(runner, "_checkpoint", fail_send_checkpoint)
    else:
        monkeypatch.setattr(
            harness.job_store,
            "complete_with_followup",
            fail_persistence,
        )

    cycle = runner.run_once(now=harness.clock.current)

    assert cycle.status == "failed"
    assert api.photos
    assert api.deleted == [(123, 101)]
    assert harness.job_store.get(generation.job_id).status == "failed"
    assert not any(job.kind == "delete" for job in harness.job_store.list_jobs())
