from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

import TeeBotus.features.wirtelprimpf.worker as worker_module
from TeeBotus.adapters.telegram_runtime import TelegramAPIError, TelegramNetworkError
from TeeBotus.features.wirtelprimpf.config import WirtelprimpfConfig
from TeeBotus.features.wirtelprimpf.media import build_digest_markdown
from TeeBotus.features.wirtelprimpf.models import (
    CatalogRecord,
    DigestCheckpoint,
    DigestJobKey,
)
from TeeBotus.features.wirtelprimpf.state import (
    WirtelprimpfAccountStateStore,
    WirtelprimpfJobStore,
)
from TeeBotus.features.wirtelprimpf.worker import WirtelprimpfJobRunner
from TeeBotus.runtime.accounts import (
    AccountStore,
    AccountStoreError,
    StaticSecretProvider,
    telegram_identity_key,
)


NOW = datetime(2026, 8, 3, 10, 0, tzinfo=timezone.utc)
LOCAL_DAY = date(2026, 8, 2)


@pytest.fixture(autouse=True)
def _deterministic_monotonic(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker_module, "monotonic", lambda: 0.0)


class _IdleGenerator:
    def recover(self, request: object, job_dir: Path) -> None:
        del request, job_dir
        return None

    def run(self, request: object, job_dir: Path) -> None:
        raise AssertionError("digest must not invoke generator")


class _Catalog:
    def __init__(self, records: list[CatalogRecord]) -> None:
        self.records = records

    def rebuild(self) -> object:
        return object()

    def upsert_metadata(self, metadata_path: Path) -> object:
        del metadata_path
        return object()

    def story_artifacts_for_utc_interval(
        self,
        start_utc: datetime,
        end_utc: datetime,
    ) -> tuple[CatalogRecord, ...]:
        del start_utc, end_utc
        return tuple(self.records)

    def read_verified_image(self, record: CatalogRecord, *, max_bytes: int) -> bytes:
        assert record.image_path is not None
        data = record.image_path.read_bytes()
        if len(data) > max_bytes:
            raise ValueError("image too large")
        return data


class _Telegram:
    def __init__(self, failures: list[Exception | None] | None = None) -> None:
        self.failures = list(failures or [])
        self.methods: list[str] = []
        self.filenames: list[str] = []
        self._message_id = 100

    def _result(self, method: str, filename: str) -> int:
        self.methods.append(method)
        self.filenames.append(filename)
        failure = self.failures.pop(0) if self.failures else None
        if failure is not None:
            raise failure
        self._message_id += 1
        return self._message_id

    def send_photo(
        self,
        chat_id: str,
        data: bytes,
        filename: str,
        content_type: str,
        **kwargs: Any,
    ) -> int:
        del chat_id, data, content_type, kwargs
        return self._result("sendPhoto", filename)

    def send_document(
        self,
        chat_id: str,
        data: bytes,
        filename: str,
        content_type: str,
        **kwargs: Any,
    ) -> int:
        del chat_id, data, content_type, kwargs
        return self._result("sendDocument", filename)


def _record(
    root: Path,
    index: int,
    *,
    operation: str = "story",
    created_at: datetime | None = None,
    generation_id: str | None = None,
    story_text: str | None = None,
) -> CatalogRecord:
    image = root / f"image-{index}.png"
    story = root / f"story-{index}.md"
    image.write_bytes(f"image-{index}".encode())
    story.write_text(story_text or f"## Teil {index}\n\nAbschnitt {index}.\n", encoding="utf-8")
    return CatalogRecord(
        generation_id=generation_id or f"generation-{index}",
        request_id=f"request-{index}",
        created_at_utc=created_at or datetime(2026, 8, 2, index, tzinfo=timezone.utc),
        operation=operation,  # type: ignore[arg-type]
        cat_identity=None,
        story_volume=1 if operation == "story" else None,
        metadata_path=root / f"metadata-{index}.json",
        image_path=image,
        story_part_path=story,
        full_story_path=None,
        image_sha256="0" * 64,
        image_bytes=image.stat().st_size,
        manifest_confirmed=True,
        source="sidecar",
        valid=True,
    )


def _runner(
    tmp_path: Path,
    records: list[CatalogRecord],
    telegram: _Telegram,
    *,
    max_export_bytes: int = 45_000_000,
) -> tuple[WirtelprimpfJobRunner, WirtelprimpfAccountStateStore, WirtelprimpfJobStore, str, str]:
    account_store = AccountStore(
        tmp_path / "accounts",
        "WirtelprimpfBot",
        StaticSecretProvider(b"d" * 32),
    )
    identity_key = telegram_identity_key(42)
    account_id = account_store.resolve_or_create_account(identity_key)
    account_store.update_identity_route(
        identity_key,
        channel="telegram",
        chat_id="123",
        chat_type="private",
        adapter_slot=1,
    )
    account_state = WirtelprimpfAccountStateStore(account_store)
    account_state.mutate(
        account_id,
        lambda state: (
            replace(
                state,
                subscription={
                    **state.subscription,
                    "enabled": True,
                    "local_time": "08:00",
                    "version": 4,
                },
            ),
            None,
        ),
    )
    job_store = WirtelprimpfJobStore(
        tmp_path / "runtime",
        instance_name="WirtelprimpfBot",
        secret_provider=account_store.secret_provider,
        retry_base_seconds=60,
    )
    runner = WirtelprimpfJobRunner(
        job_store=job_store,
        generator_client=_IdleGenerator(),
        slot=1,
        catalog=_Catalog(records),
        telegram_api=telegram,
        account_state=account_state,
        config=WirtelprimpfConfig(
            enabled=True,
            digest_catchup_hours=36,
            max_export_bytes=max_export_bytes,
        ),
    )
    return runner, account_state, job_store, account_id, identity_key


def test_digest_job_key_is_deterministic_and_versioned() -> None:
    first = DigestJobKey("a" * 128, LOCAL_DAY, 4)
    same = DigestJobKey("a" * 128, LOCAL_DAY, 4)
    changed = DigestJobKey("a" * 128, LOCAL_DAY, 5)

    assert first.job_id == same.job_id
    assert first.job_id != changed.job_id
    assert "a" * 16 not in first.job_id


def test_digest_markdown_contains_ordered_parts_once(tmp_path: Path) -> None:
    records = [
        _record(tmp_path, 1, story_text="## Eins\n\nAlpha\n"),
        _record(tmp_path, 2, story_text="## Zwei\n\nBeta\n"),
    ]

    data = build_digest_markdown(records, LOCAL_DAY)
    text = data.decode("utf-8")

    assert text.startswith("# Wirtelprimpf-Story 2026-08-02")
    assert text.count("## Eins") == 1
    assert text.count("Alpha") == 1
    assert text.index("Alpha") < text.index("Beta")


def test_digest_sends_each_story_image_then_one_markdown_file(tmp_path: Path) -> None:
    records = [_record(tmp_path, index) for index in (3, 1, 2)]
    telegram = _Telegram()
    runner, account_state, job_store, account_id, _identity = _runner(
        tmp_path,
        records,
        telegram,
    )

    result = runner.run_once(NOW)

    assert result.status == "completed"
    assert telegram.methods == ["sendPhoto", "sendPhoto", "sendPhoto", "sendDocument"]
    assert telegram.filenames[-1] == "Wirtelprimpf-Story-2026-08-02.md"
    assert account_state.read(account_id).subscription["last_completed_local_date"] == "2026-08-02"
    assert [job.status for job in job_store.list_jobs()] == ["completed"]


def test_digest_excludes_secret_agent_and_duplicate_generation(tmp_path: Path) -> None:
    first = _record(tmp_path, 1)
    duplicate = _record(tmp_path, 2, generation_id=first.generation_id)
    secret = _record(tmp_path, 3, operation="secret_agent")
    telegram = _Telegram()
    runner, _state, _jobs, _account, _identity = _runner(
        tmp_path,
        [secret, duplicate, first],
        telegram,
    )

    runner.run_once(NOW)

    assert telegram.methods == ["sendPhoto", "sendDocument"]


def test_no_image_day_marks_complete_without_telegram_send(tmp_path: Path) -> None:
    telegram = _Telegram()
    runner, account_state, _jobs, account_id, _identity = _runner(tmp_path, [], telegram)

    result = runner.run_once(NOW)

    assert result.status == "completed"
    assert telegram.methods == []
    assert account_state.read(account_id).subscription["last_completed_local_date"] == "2026-08-02"


def test_empty_day_does_not_complete_after_subscription_changes_during_catalog_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner, account_state, job_store, account_id, _identity = _runner(
        tmp_path,
        [],
        _Telegram(),
    )
    runner._schedule_due_digest_jobs(NOW)
    claimed = job_store.claim_next(worker_id="test", now=NOW, lease_seconds=120)
    assert claimed is not None
    prepared = job_store.prepare_digest_attempt(claimed.job_id)
    catalog = runner.catalog
    assert catalog is not None

    def disable_during_read(
        _start_utc: datetime,
        _end_utc: datetime,
    ) -> tuple[CatalogRecord, ...]:
        account_state.mutate(
            account_id,
            lambda state: (
                replace(
                    state,
                    subscription={
                        **state.subscription,
                        "enabled": False,
                        "version": 5,
                    },
                ),
                None,
            ),
        )
        return ()

    monkeypatch.setattr(catalog, "story_artifacts_for_utc_interval", disable_during_read)

    result = runner._run_digest_job(prepared, NOW)

    assert result.status == "failed"
    assert job_store.get(prepared.job_id).status == "cancelled"
    assert account_state.read(account_id).subscription["last_completed_local_date"] is None


def test_same_local_date_and_subscription_version_is_idempotent(tmp_path: Path) -> None:
    runner, _state, job_store, _account, _identity = _runner(
        tmp_path,
        [_record(tmp_path, 1)],
        _Telegram(),
    )

    runner._schedule_due_digest_jobs(NOW)
    runner._schedule_due_digest_jobs(NOW)

    assert len(job_store.list_jobs()) == 1


def test_expired_digest_admission_is_recreated_after_restart(tmp_path: Path) -> None:
    runner, _state, job_store, account_id, _identity = _runner(
        tmp_path,
        [_record(tmp_path, 1)],
        _Telegram(),
    )
    key = DigestJobKey(account_id, LOCAL_DAY, 4)
    job_store.try_admit(
        job_id=key.job_id,
        idempotency_key=key.job_id,
        capacity=10,
        kind="digest",
        now=NOW - timedelta(seconds=301),
    )

    runner._schedule_due_digest_jobs(NOW)

    jobs = job_store.list_jobs()
    assert len(jobs) == 1
    assert jobs[0].status == "queued"


def test_checkpoint_resumes_after_last_successful_image(tmp_path: Path) -> None:
    telegram = _Telegram([None, TelegramNetworkError("offline"), None, None])
    runner, account_state, job_store, account_id, _identity = _runner(
        tmp_path,
        [_record(tmp_path, 1), _record(tmp_path, 2)],
        telegram,
    )

    first = runner.run_once(NOW)
    second = runner.run_once(NOW + timedelta(seconds=60))

    assert first.status == "retry_wait"
    assert second.status == "completed"
    assert telegram.filenames.count("image-1.png") == 1
    assert telegram.filenames.count("image-2.png") == 2
    assert account_state.read(account_id).subscription["last_completed_local_date"] == "2026-08-02"
    assert job_store.list_jobs()[0].checkpoint is not None


def test_429_uses_exact_retry_after_and_partial_digest_stays_incomplete(tmp_path: Path) -> None:
    telegram = _Telegram([TelegramAPIError("rate limited", status_code=429, retry_after=17)])
    runner, account_state, job_store, account_id, _identity = _runner(
        tmp_path,
        [_record(tmp_path, 1)],
        telegram,
    )

    result = runner.run_once(NOW)

    job = job_store.list_jobs()[0]
    assert result.status == "retry_wait"
    assert job.available_at_utc == (NOW + timedelta(seconds=17)).isoformat()
    assert account_state.read(account_id).subscription["last_completed_local_date"] is None


def test_500_retries_after_sixty_seconds(tmp_path: Path) -> None:
    telegram = _Telegram([TelegramAPIError("server", status_code=500)])
    runner, _state, job_store, _account, _identity = _runner(
        tmp_path,
        [_record(tmp_path, 1)],
        telegram,
    )

    result = runner.run_once(NOW)

    assert result.status == "retry_wait"
    assert job_store.list_jobs()[0].available_at_utc == (NOW + timedelta(seconds=60)).isoformat()


def test_retry_delay_starts_when_slow_telegram_call_returns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticks = iter((100.0, 175.0))
    monkeypatch.setattr(worker_module, "monotonic", lambda: next(ticks))
    runner, _state, job_store, _account, _identity = _runner(
        tmp_path,
        [_record(tmp_path, 1)],
        _Telegram([TelegramAPIError("server", status_code=500)]),
    )

    result = runner.run_once(NOW)

    assert result.status == "retry_wait"
    assert job_store.list_jobs()[0].available_at_utc == (
        NOW + timedelta(seconds=135)
    ).isoformat()


def test_retry_delay_preserves_fractional_elapsed_time(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticks = iter((100.0, 175.25))
    monkeypatch.setattr(worker_module, "monotonic", lambda: next(ticks))
    runner, _state, job_store, _account, _identity = _runner(
        tmp_path,
        [_record(tmp_path, 1)],
        _Telegram([TelegramAPIError("server", status_code=500)]),
    )

    runner.run_once(NOW)

    assert job_store.list_jobs()[0].available_at_utc == (
        NOW + timedelta(seconds=135.25)
    ).isoformat()


def test_500_retry_delays_are_bounded_per_element(tmp_path: Path) -> None:
    telegram = _Telegram(
        [TelegramAPIError("server", status_code=500) for _index in range(4)]
    )
    runner, _state, job_store, _account, _identity = _runner(
        tmp_path,
        [_record(tmp_path, 1)],
        telegram,
    )

    results = [runner.run_once(NOW)]
    for elapsed in (60, 180, 420):
        results.append(runner.run_once(NOW + timedelta(seconds=elapsed)))

    assert [result.status for result in results] == [
        "retry_wait",
        "retry_wait",
        "retry_wait",
        "failed",
    ]
    assert job_store.list_jobs()[0].status == "failed"


def test_403_pauses_subscription_and_fails_job(tmp_path: Path) -> None:
    telegram = _Telegram([TelegramAPIError("bot was blocked", status_code=403)])
    runner, account_state, job_store, account_id, _identity = _runner(
        tmp_path,
        [_record(tmp_path, 1)],
        telegram,
    )

    result = runner.run_once(NOW)

    assert result.status == "failed"
    subscription = account_state.read(account_id).subscription
    assert subscription["paused_reason"] == "blocked"
    assert job_store.list_jobs()[0].status == "failed"


def test_stale_private_route_cancels_without_sending_to_new_chat(tmp_path: Path) -> None:
    telegram = _Telegram()
    runner, account_state, job_store, account_id, identity_key = _runner(
        tmp_path,
        [_record(tmp_path, 1)],
        telegram,
    )
    runner._schedule_due_digest_jobs(NOW)
    account_state.account_store.update_identity_route(
        identity_key,
        channel="telegram",
        chat_id="999",
        chat_type="private",
        adapter_slot=1,
    )

    result = runner.run_once(NOW)

    assert result.status == "failed"
    assert telegram.methods == []
    assert job_store.list_jobs()[0].status == "cancelled"
    assert account_state.read(account_id).subscription["last_completed_local_date"] is None


def test_subscription_version_is_rechecked_immediately_before_first_send(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    telegram = _Telegram()
    runner, account_state, job_store, account_id, _identity = _runner(
        tmp_path,
        [_record(tmp_path, 1)],
        telegram,
    )
    runner._schedule_due_digest_jobs(NOW)
    claimed = job_store.claim_next(worker_id="test", now=NOW, lease_seconds=120)
    assert claimed is not None
    prepared = job_store.prepare_digest_attempt(claimed.job_id)
    catalog = runner.catalog
    assert catalog is not None
    read_interval = catalog.story_artifacts_for_utc_interval

    def disable_during_catalog_read(
        start_utc: datetime,
        end_utc: datetime,
    ) -> tuple[CatalogRecord, ...]:
        account_state.mutate(
            account_id,
            lambda state: (
                replace(
                    state,
                    subscription={
                        **state.subscription,
                        "enabled": False,
                        "version": 5,
                    },
                ),
                None,
            ),
        )
        return read_interval(start_utc, end_utc)

    monkeypatch.setattr(catalog, "story_artifacts_for_utc_interval", disable_during_catalog_read)

    result = runner._run_digest_job(prepared, NOW)

    assert result.status == "failed"
    assert telegram.methods == []
    assert job_store.get(prepared.job_id).status == "cancelled"


def test_subscription_change_during_image_read_stops_first_send(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    telegram = _Telegram()
    runner, account_state, job_store, account_id, _identity = _runner(
        tmp_path,
        [_record(tmp_path, 1)],
        telegram,
    )
    runner._schedule_due_digest_jobs(NOW)
    claimed = job_store.claim_next(worker_id="test", now=NOW, lease_seconds=120)
    assert claimed is not None
    prepared = job_store.prepare_digest_attempt(claimed.job_id)
    catalog = runner.catalog
    assert catalog is not None
    read_image = catalog.read_verified_image

    def disable_during_image_read(record: CatalogRecord, *, max_bytes: int) -> bytes:
        account_state.mutate(
            account_id,
            lambda state: (
                replace(
                    state,
                    subscription={
                        **state.subscription,
                        "enabled": False,
                        "version": 5,
                    },
                ),
                None,
            ),
        )
        return read_image(record, max_bytes=max_bytes)

    monkeypatch.setattr(catalog, "read_verified_image", disable_during_image_read)

    result = runner._run_digest_job(prepared, NOW)

    assert result.status == "failed"
    assert telegram.methods == []
    assert job_store.get(prepared.job_id).status == "cancelled"


def test_worker_does_not_claim_digest_for_another_adapter_slot(tmp_path: Path) -> None:
    telegram = _Telegram()
    runner, account_state, job_store, _account, _identity = _runner(
        tmp_path,
        [_record(tmp_path, 1)],
        telegram,
    )
    runner._schedule_due_digest_jobs(NOW)
    other_slot = WirtelprimpfJobRunner(
        job_store=job_store,
        generator_client=_IdleGenerator(),
        slot=2,
        catalog=runner.catalog,
        telegram_api=telegram,
        account_state=account_state,
        config=runner.config,
    )

    result = other_slot.run_once(NOW)

    assert result.status == "idle"
    assert job_store.list_jobs()[0].status == "queued"


def test_stale_403_does_not_cancel_new_subscription_job(tmp_path: Path) -> None:
    runner, account_state, job_store, account_id, _identity = _runner(
        tmp_path,
        [_record(tmp_path, 1)],
        _Telegram(),
    )
    runner._schedule_due_digest_jobs(NOW)
    old = job_store.claim_next(worker_id="old", now=NOW, lease_seconds=120)
    assert old is not None
    old = job_store.prepare_digest_attempt(old.job_id)
    account_state.mutate(
        account_id,
        lambda state: (
            replace(
                state,
                subscription={**state.subscription, "version": 5},
            ),
            None,
        ),
    )
    runner._schedule_due_digest_jobs(NOW + timedelta(seconds=1))

    result = runner._handle_digest_telegram_error(
        old,
        DigestCheckpoint(),
        TelegramAPIError("bot was blocked", status_code=403),
        NOW + timedelta(seconds=1),
        (),
    )

    jobs = {job.payload["subscription_version"]: job for job in job_store.list_jobs()}
    assert result.status == "failed"
    assert jobs[4].status == "failed"
    assert jobs[5].status == "queued"
    assert account_state.read(account_id).subscription["paused_reason"] is None


def test_new_version_job_is_cancelled_after_old_partial_digest_completes(
    tmp_path: Path,
) -> None:
    telegram = _Telegram([None, TelegramNetworkError("offline"), None, None])
    runner, account_state, job_store, account_id, _identity = _runner(
        tmp_path,
        [_record(tmp_path, 1), _record(tmp_path, 2)],
        telegram,
    )
    assert runner.run_once(NOW).status == "retry_wait"
    account_state.mutate(
        account_id,
        lambda state: (
            replace(
                state,
                subscription={**state.subscription, "version": 5},
            ),
            None,
        ),
    )
    runner._schedule_due_digest_jobs(NOW + timedelta(seconds=1))

    assert runner.run_once(NOW + timedelta(seconds=60)).status == "completed"
    sent_before_new_job = list(telegram.filenames)
    result = runner.run_once(NOW + timedelta(seconds=61))

    assert result.status == "failed"
    assert telegram.filenames == sent_before_new_job
    jobs = {job.payload["subscription_version"]: job for job in job_store.list_jobs()}
    assert jobs[4].status == "completed"
    assert jobs[5].status == "cancelled"


def test_markdown_over_configured_limit_fails_before_send(tmp_path: Path) -> None:
    telegram = _Telegram()
    record = _record(tmp_path, 1, story_text="## Groß\n\n" + "x" * 512)
    runner, _state, job_store, _account, _identity = _runner(
        tmp_path,
        [record],
        telegram,
        max_export_bytes=100,
    )

    result = runner.run_once(NOW)

    assert result.status == "failed"
    assert telegram.methods == []
    assert job_store.list_jobs()[0].last_error is not None


def test_completed_file_checkpoint_recovers_without_resend(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    telegram = _Telegram()
    runner, account_state, job_store, _account, identity = _runner(
        tmp_path,
        [_record(tmp_path, 1)],
        telegram,
    )
    complete = account_state.complete_digest_day
    failed_once = False

    def flaky_complete(account_id: str, local_date: date) -> None:
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            raise AccountStoreError("temporary write failure")
        complete(account_id, local_date)

    monkeypatch.setattr(account_state, "complete_digest_day", flaky_complete)

    with pytest.raises(AccountStoreError, match="temporary write failure"):
        runner.run_once(NOW)
    first_job = job_store.list_jobs()[0]
    assert first_job.status == "delivering"
    assert first_job.checkpoint is not None
    account_state.account_store.update_identity_route(
        identity,
        channel="telegram",
        chat_id="999",
        chat_type="private",
        adapter_slot=1,
    )
    catalog = runner.catalog
    assert catalog is not None
    monkeypatch.setattr(
        catalog,
        "story_artifacts_for_utc_interval",
        lambda _start, _end: (_ for _ in ()).throw(AssertionError("must not reread")),
    )
    recovery_time = NOW + timedelta(seconds=121)
    job_store.recover_expired_leases(recovery_time)
    claimed = job_store.claim_next(
        worker_id="recovery",
        now=recovery_time,
        lease_seconds=120,
    )
    assert claimed is not None
    prepared = job_store.prepare_digest_attempt(claimed.job_id)
    result = runner._run_digest_job(prepared, recovery_time)

    assert result.status == "completed"
    assert telegram.methods == ["sendPhoto", "sendDocument"]
    assert job_store.list_jobs()[0].status == "completed"
