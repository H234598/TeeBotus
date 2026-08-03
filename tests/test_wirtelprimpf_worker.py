from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import stat
import threading
from io import BytesIO
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from TeeBotus.features.wirtelprimpf.generator_client import GeneratorClientError, GeneratorContractError
from TeeBotus.features.wirtelprimpf.models import (
    GeneratorArtifact,
    GeneratorPublication,
    GeneratorRequest,
    GeneratorResult,
    JobCheckpoint,
    JobError,
    WirtelprimpfJob,
    WirtelprimpfJobModelError,
    WirtelprimpfJobStateError,
)
from TeeBotus.features.wirtelprimpf.config import WirtelprimpfConfig
from TeeBotus.features.wirtelprimpf.media import prepare_photo_delivery, story_delivery_actions
from TeeBotus.features.wirtelprimpf.quota import StoryQuotaService
from TeeBotus.features.wirtelprimpf.state import WirtelprimpfJobStore
from TeeBotus.features.wirtelprimpf.worker import (
    WirtelprimpfJobRunner,
    WirtelprimpfWorkerLockError,
)
from TeeBotus.features.wirtelprimpf.state import WirtelprimpfAccountStateStore
from TeeBotus.runtime.accounts import (
    AccountStore,
    AccountStoreError,
    StaticSecretProvider,
    telegram_identity_key,
)
from TeeBotus.runtime.actions import SendAttachment, SendPhoto, SendText
from TeeBotus.runtime.telegram_runner import TelegramRuntimeBridge


UTC_NOW = datetime(2026, 8, 3, 12, 0, tzinfo=timezone.utc)
INSTANCE_NAME = "WirtelprimpfBot"
VAULT_SECRET = b"w" * 32


def _request(request_id: str | None = None) -> GeneratorRequest:
    return GeneratorRequest(
        schema_version=1,
        request_id=request_id or str(uuid4()),
        operation="story",
        secret_agent_cat=None,
        requested_at_utc=UTC_NOW.isoformat(),
        publish=True,
    )


def _job(
    tmp_path: Path,
    *,
    job_id: str = "j1",
    idempotency_key: str = "event-1",
    request: GeneratorRequest | None = None,
    max_attempts: int = 3,
    kind: str = "generation",
    due_at_utc: str | None = None,
    payload: dict[str, Any] | None = None,
) -> WirtelprimpfJob:
    return WirtelprimpfJob(
        job_id=job_id,
        idempotency_key=idempotency_key,
        kind=kind,
        request=request or _request(),
        job_dir=str(tmp_path / "requests" / job_id),
        created_at_utc=UTC_NOW.isoformat(),
        due_at_utc=due_at_utc,
        max_attempts=max_attempts,
        payload=payload or {},
    )


def _queue(store: WirtelprimpfJobStore, job: WirtelprimpfJob, *, capacity: int = 8) -> None:
    admission = store.try_admit(
        job_id=job.job_id,
        idempotency_key=job.idempotency_key,
        capacity=capacity,
    )
    assert admission.status == "admitted"
    store.finalize_admission(job)


@pytest.fixture
def job_store(tmp_path: Path) -> WirtelprimpfJobStore:
    return WirtelprimpfJobStore(
        tmp_path / "instances" / INSTANCE_NAME / "data" / "runtime" / "wirtelprimpf",
        instance_name=INSTANCE_NAME,
        secret_provider=StaticSecretProvider(VAULT_SECRET),
        retry_base_seconds=5,
    )


def test_try_admit_is_idempotent_and_capacity_safe(job_store: WirtelprimpfJobStore) -> None:
    first = job_store.try_admit(job_id="j1", idempotency_key="event-1", capacity=1)
    duplicate = job_store.try_admit(job_id="j2", idempotency_key="event-1", capacity=1)
    full = job_store.try_admit(job_id="j3", idempotency_key="event-3", capacity=1)

    assert first.status == "admitted"
    assert duplicate.status == "duplicate"
    assert duplicate.existing_job_id == "j1"
    assert full.status == "full"
    assert job_store.get("j1").status == "admitting"


def test_try_admit_reclaims_only_expired_admission_capacity(job_store: WirtelprimpfJobStore) -> None:
    first = job_store.try_admit(
        job_id="j1",
        idempotency_key="event-1",
        capacity=1,
        now=UTC_NOW,
        admission_lease_seconds=60,
    )
    still_full = job_store.try_admit(
        job_id="j2",
        idempotency_key="event-2",
        capacity=1,
        now=UTC_NOW + timedelta(seconds=59),
        admission_lease_seconds=60,
    )
    reclaimed = job_store.try_admit(
        job_id="j3",
        idempotency_key="event-3",
        capacity=1,
        now=UTC_NOW + timedelta(seconds=61),
        admission_lease_seconds=60,
    )

    assert first.status == "admitted"
    assert still_full.status == "full"
    assert reclaimed.status == "admitted"
    assert job_store.get("j1").status == "cancelled"
    assert job_store.get("j3").status == "admitting"


def test_finalize_admission_is_idempotent_only_for_same_immutable_job(
    tmp_path: Path,
    job_store: WirtelprimpfJobStore,
) -> None:
    job = _job(tmp_path)
    _queue(job_store, job)

    job_store.finalize_admission(job)

    assert job_store.get(job.job_id).status == "queued"
    with pytest.raises(WirtelprimpfJobStateError, match="definition"):
        job_store.finalize_admission(_job(tmp_path, payload={"different": True}))


def test_two_store_instances_finalize_same_admission_without_cancelling_winner(tmp_path: Path) -> None:
    runtime_dir = tmp_path / "instances" / INSTANCE_NAME / "data" / "runtime" / "wirtelprimpf"
    stores = [
        WirtelprimpfJobStore(
            runtime_dir,
            instance_name=INSTANCE_NAME,
            secret_provider=StaticSecretProvider(VAULT_SECRET),
        )
        for _index in range(2)
    ]
    job = _job(tmp_path)
    admission = stores[0].try_admit(
        job_id=job.job_id,
        idempotency_key=job.idempotency_key,
        capacity=1,
    )
    assert admission.status == "admitted"
    barrier = threading.Barrier(2)
    failures: list[Exception] = []

    def finalize(store: WirtelprimpfJobStore) -> None:
        barrier.wait()
        try:
            store.finalize_admission(job)
        except Exception as exc:  # pragma: no cover - asserted empty below.
            failures.append(exc)

    threads = [threading.Thread(target=finalize, args=(store,)) for store in stores]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)

    assert failures == []
    assert stores[0].get(job.job_id).status == "queued"


class _RecordingSecretProvider:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def get_secret(self, instance_name: str, purpose: str) -> bytes:
        self.calls.append((instance_name, purpose))
        return hashlib.sha256(f"{instance_name}:{purpose}".encode()).digest()


def test_jobs_are_encrypted_at_rest(tmp_path: Path) -> None:
    provider = _RecordingSecretProvider()
    runtime_dir = tmp_path / "instances" / INSTANCE_NAME / "data" / "runtime" / "wirtelprimpf"
    store = WirtelprimpfJobStore(
        runtime_dir,
        instance_name=INSTANCE_NAME,
        secret_provider=provider,
    )
    secret_job = _job(tmp_path, job_id="job-secret", idempotency_key="event-secret")
    _queue(store, secret_job)

    raw = store.jobs_path.read_bytes()
    assert b"job-secret" not in raw
    assert b"event-secret" not in raw
    assert b'"jobs"' not in raw
    assert stat.S_IMODE(store.jobs_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(runtime_dir.stat().st_mode) == 0o700
    assert provider.calls
    assert set(provider.calls) == {(INSTANCE_NAME, "wirtelprimpf-job-store-v1")}

    wrong_instance = WirtelprimpfJobStore(
        runtime_dir,
        instance_name="OtherBot",
        secret_provider=provider,
    )
    with pytest.raises(AccountStoreError):
        wrong_instance.get("job-secret")


def test_schema_one_job_store_migrates_on_next_mutation(
    job_store: WirtelprimpfJobStore,
) -> None:
    legacy_payload = {
        "schema_version": 1,
        "jobs": {},
        "idempotency_index": {},
        "next_sequence": 1,
        "maintenance_claim_streak": 0,
    }
    job_store._vault.write_json(job_store.jobs_path, legacy_payload)

    assert job_store.read_snapshot() == ()
    assert job_store._vault.read_json(job_store.jobs_path, {})["schema_version"] == 1

    admission = job_store.try_admit(
        job_id="schema-two-job",
        idempotency_key="schema-two-key",
        capacity=1,
    )

    persisted = job_store._vault.read_json(job_store.jobs_path, {})
    assert admission.status == "admitted"
    assert persisted["schema_version"] == 2
    assert persisted["pending_data_deletes"] == {}


def _claim_in_process(
    runtime_dir: str,
    barrier: multiprocessing.synchronize.Barrier,
    results: multiprocessing.queues.Queue,
) -> None:
    store = WirtelprimpfJobStore(
        Path(runtime_dir),
        instance_name=INSTANCE_NAME,
        secret_provider=StaticSecretProvider(VAULT_SECRET),
    )
    barrier.wait(timeout=10)
    claimed = store.claim_next(
        worker_id=f"worker-{os.getpid()}",
        now=UTC_NOW,
        lease_seconds=60,
    )
    results.put(None if claimed is None else claimed.job_id)


def test_claim_next_is_atomic_across_two_processes(
    tmp_path: Path,
    job_store: WirtelprimpfJobStore,
) -> None:
    _queue(job_store, _job(tmp_path))
    context = multiprocessing.get_context("fork")
    barrier = context.Barrier(2)
    results = context.Queue()
    processes = [
        context.Process(target=_claim_in_process, args=(str(job_store.runtime_dir), barrier, results))
        for _ in range(2)
    ]

    for process in processes:
        process.start()
    for process in processes:
        process.join(timeout=15)

    assert [process.exitcode for process in processes] == [0, 0]
    assert sorted((results.get(timeout=2), results.get(timeout=2)), key=lambda value: value or "") == [None, "j1"]


def test_expired_running_lease_returns_to_queue(
    tmp_path: Path,
    job_store: WirtelprimpfJobStore,
) -> None:
    _queue(job_store, _job(tmp_path))
    claimed = job_store.claim_next(worker_id="worker-1", now=UTC_NOW, lease_seconds=30)
    assert claimed is not None

    recovered = job_store.recover_expired_leases(UTC_NOW + timedelta(seconds=31))

    assert recovered == ("j1",)
    queued = job_store.get("j1")
    assert queued.status == "queued"
    assert queued.lease_owner is None
    assert queued.lease_expires_at_utc is None
    assert [entry.status for entry in queued.history] == ["admitting", "queued", "running", "queued"]


def test_unexpired_lease_is_not_stolen(
    tmp_path: Path,
    job_store: WirtelprimpfJobStore,
) -> None:
    _queue(job_store, _job(tmp_path))
    claimed = job_store.claim_next(worker_id="worker-1", now=UTC_NOW, lease_seconds=30)
    assert claimed is not None

    assert job_store.recover_expired_leases(UTC_NOW + timedelta(seconds=29)) == ()
    assert (
        job_store.claim_next(
            worker_id="worker-2",
            now=UTC_NOW + timedelta(seconds=29),
            lease_seconds=30,
        )
        is None
    )
    assert job_store.get("j1").lease_owner == "worker-1"


def test_checkpoint_renews_owned_worker_lease(
    tmp_path: Path,
    job_store: WirtelprimpfJobStore,
) -> None:
    _queue(job_store, _job(tmp_path))
    assert job_store.claim_next(
        worker_id="worker-1",
        now=UTC_NOW,
        lease_seconds=30,
    ) is not None

    job_store.checkpoint(
        "j1",
        JobCheckpoint(
            stage="result_validated",
            data={"result": {}},
            updated_at_utc=(UTC_NOW + timedelta(seconds=20)).isoformat(),
        ),
        worker_id="worker-1",
        lease_seconds=30,
    )

    assert job_store.get("j1").lease_expires_at_utc == (
        UTC_NOW + timedelta(seconds=50)
    ).isoformat()
    assert job_store.recover_expired_leases(UTC_NOW + timedelta(seconds=31)) == ()


def _result(request: GeneratorRequest, image_path: Path) -> GeneratorResult:
    image_bytes = image_path.read_bytes()
    return GeneratorResult(
        schema_version=1,
        request_id=request.request_id,
        generator_version="test-generator",
        status="succeeded",
        provider_request_started=True,
        generation_id="generation-1",
        operation="story",
        cat_identity=None,
        created_at_utc=UTC_NOW.isoformat(),
        story_volume=1,
        story_title="Testgeschichte",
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


def _write_png(path: Path, *, size: tuple[int, int] = (32, 24), metadata: bool = False) -> bytes:
    image_module = pytest.importorskip("PIL.Image")
    png_module = pytest.importorskip("PIL.PngImagePlugin")
    image = image_module.new("RGB", size, (47, 91, 133))
    info = None
    if metadata:
        info = png_module.PngInfo()
        info.add_text("secret", "strip-me")
    image.save(path, format="PNG", pnginfo=info)
    return path.read_bytes()


def _story_result(request: GeneratorRequest, image_path: Path, story_path: Path) -> GeneratorResult:
    image_bytes = image_path.read_bytes()
    story_bytes = story_path.read_bytes()
    return GeneratorResult(
        schema_version=1,
        request_id=request.request_id,
        generator_version="test-generator",
        status="succeeded",
        provider_request_started=True,
        generation_id="generation-story",
        operation="story",
        cat_identity=None,
        created_at_utc=UTC_NOW.isoformat(),
        story_volume=7,
        story_title="Emoji-Nacht",
        artifacts=(
            GeneratorArtifact(
                kind="image",
                local_path=str(image_path),
                repo_path=None,
                sha256=hashlib.sha256(image_bytes).hexdigest(),
                bytes=len(image_bytes),
            ),
            GeneratorArtifact(
                kind="story",
                local_path=str(story_path),
                repo_path=None,
                sha256=hashlib.sha256(story_bytes).hexdigest(),
                bytes=len(story_bytes),
            ),
        ),
        publication=GeneratorPublication(
            repository_updated=False,
            commit_sha="",
            push_status="not_requested",
        ),
        warnings=(),
    )


def test_photo_delivery_strips_metadata_in_private_copy_without_touching_original(tmp_path: Path) -> None:
    source = tmp_path / "source.png"
    original = _write_png(source, metadata=True)

    prepared = prepare_photo_delivery(source, max_bytes=9_500_000)

    image_module = pytest.importorskip("PIL.Image")
    with image_module.open(BytesIO(prepared.data)) as delivered:
        assert "secret" not in delivered.info
    assert source.read_bytes() == original
    assert prepared.as_document is False
    assert prepared.content_type == "image/png"
    assert prepared.cleanup_path is not None
    assert stat.S_IMODE(prepared.cleanup_path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(prepared.cleanup_path.stat().st_mode) == 0o600
    prepared.cleanup()
    assert not prepared.cleanup_path.parent.exists()


def test_photo_delivery_uses_document_when_quality_floor_cannot_hit_limit(tmp_path: Path) -> None:
    image_module = pytest.importorskip("PIL.Image")
    source = tmp_path / "large.png"
    image = image_module.effect_noise((900, 900), 100).convert("RGB")
    image.save(source, format="PNG")

    prepared = prepare_photo_delivery(source, max_bytes=1_000)

    assert prepared.as_document is True
    assert prepared.data
    assert "Dokument" in prepared.caption
    prepared.cleanup()


def test_photo_delivery_rejects_extension_format_mismatch(tmp_path: Path) -> None:
    source = tmp_path / "wrong.jpg"
    _write_png(source)

    with pytest.raises(ValueError, match="extension"):
        prepare_photo_delivery(source, max_bytes=9_500_000)


def test_photo_delivery_rejects_bytes_that_no_longer_match_artifact(
    tmp_path: Path,
) -> None:
    source = tmp_path / "changed.png"
    original = _write_png(source)
    changed = bytearray(original)
    changed[-1] ^= 1
    source.write_bytes(changed)

    with pytest.raises(ValueError, match="hash changed"):
        prepare_photo_delivery(
            source,
            max_bytes=9_500_000,
            expected_bytes=len(original),
            expected_sha256=hashlib.sha256(original).hexdigest(),
        )


def test_photo_delivery_rejects_symlinks_animation_and_unsafe_aspect_ratio(tmp_path: Path) -> None:
    image_module = pytest.importorskip("PIL.Image")
    source = tmp_path / "source.png"
    _write_png(source)
    symlink = tmp_path / "link.png"
    symlink.symlink_to(source)
    with pytest.raises(ValueError, match="symlink"):
        prepare_photo_delivery(symlink, max_bytes=9_500_000)

    animated = tmp_path / "animated.webp"
    frames = [image_module.new("RGB", (10, 10), color) for color in ("black", "white")]
    frames[0].save(animated, format="WEBP", save_all=True, append_images=frames[1:], duration=20)
    with pytest.raises(ValueError, match="animated"):
        prepare_photo_delivery(animated, max_bytes=9_500_000)

    panoramic = tmp_path / "panoramic.png"
    image_module.new("RGB", (100, 1), "black").save(panoramic, format="PNG")
    with pytest.raises(ValueError, match="aspect ratio"):
        prepare_photo_delivery(panoramic, max_bytes=9_500_000)


def test_story_delivery_actions_are_utf16_safe_and_attach_long_markdown(tmp_path: Path) -> None:
    image_path = tmp_path / "image.png"
    _write_png(image_path)
    story_path = tmp_path / "story.md"
    story_text = ("🦇 Nacht über Telacore. " * 900).strip()
    story_path.write_text(story_text, encoding="utf-8")
    result = _story_result(_request(), image_path, story_path)

    actions = story_delivery_actions(
        "123",
        result,
        WirtelprimpfConfig(max_photo_bytes=9_500_000, max_export_bytes=45_000_000),
    )

    assert isinstance(actions[0], SendPhoto)
    chunks = [action.text for action in actions if isinstance(action, SendText)]
    assert len(chunks) > 2
    assert all(len(chunk.encode("utf-16-le")) // 2 <= 3900 for chunk in chunks)
    markdown = [action for action in actions if isinstance(action, SendAttachment)]
    assert len(markdown) == 1
    assert markdown[0].filename.endswith(".md")
    assert markdown[0].data.decode("utf-8") == story_text


def test_publish_pending_story_adds_one_short_warning(tmp_path: Path) -> None:
    image_path = tmp_path / "image.png"
    _write_png(image_path)
    story_path = tmp_path / "story.md"
    story_path.write_text("Kurze Geschichte", encoding="utf-8")
    result = _story_result(_request(), image_path, story_path)
    result = GeneratorResult.from_mapping({**result.to_mapping(), "status": "succeeded_publish_pending"})

    actions = story_delivery_actions("123", result, WirtelprimpfConfig())

    warnings = [
        action.text
        for action in actions
        if isinstance(action, SendText) and "Veröffentlichung" in action.text
    ]
    assert warnings == [
        "Miau. Das Bild ist da; die Veröffentlichung im Repository wird später erneut versucht."
    ]


class _RecordingTelegramAPI:
    def __init__(self, *, fail_first_message: bool = False) -> None:
        self.calls: list[str] = []
        self.fail_first_message = fail_first_message

    def send_photo(self, *_args: object, **_kwargs: object) -> int:
        self.calls.append("photo")
        return 101

    def send_message(self, *_args: object, **_kwargs: object) -> int:
        self.calls.append("text")
        if self.fail_first_message:
            self.fail_first_message = False
            raise RuntimeError("telegram unavailable")
        return 102

    def send_document(self, *_args: object, **_kwargs: object) -> int:
        self.calls.append("document")
        return 103


class _RecordingCatalog:
    def __init__(self) -> None:
        self.results: list[GeneratorResult] = []

    def confirm_result(self, result: GeneratorResult) -> object:
        self.results.append(result)
        return object()


class _RecordingMessageTracker:
    def __init__(self) -> None:
        self.refs: list[object] = []

    def record(self, ref: object) -> None:
        self.refs.append(ref)

    def rebuild(self) -> object:
        return object()


def _quota_job(
    tmp_path: Path,
    job_store: WirtelprimpfJobStore,
    *,
    max_attempts: int = 3,
) -> tuple[WirtelprimpfJob, StoryQuotaService, WirtelprimpfAccountStateStore, str, str]:
    account_store = AccountStore(
        tmp_path / "accounts",
        INSTANCE_NAME,
        StaticSecretProvider(b"a" * 32),
    )
    account_id = account_store.resolve_or_create_account(telegram_identity_key(42))
    account_state = WirtelprimpfAccountStateStore(account_store)
    quota = StoryQuotaService(
        account_state,
        max_count=6,
        window=timedelta(hours=1),
        active_idempotency_key=job_store.is_active_idempotency_key,
    )
    reservation = quota.reserve(account_id, idempotency_key="event-1", now=UTC_NOW)
    job = _job(
        tmp_path,
        max_attempts=max_attempts,
        payload={
            "account_id": account_id,
            "chat_id": "123",
            "quota_reservation_id": reservation.reservation_id,
        },
    )
    _queue(job_store, job)
    return job, quota, account_state, account_id, reservation.reservation_id


def _quota_status(account_state: WirtelprimpfAccountStateStore, account_id: str, reservation_id: str) -> str:
    entries = account_state.read(account_id).story_quota["reservations"]
    return next(entry["status"] for entry in entries if entry["reservation_id"] == reservation_id)


def test_worker_delivers_and_checkpoints_each_telegram_action_after_quota_finalization(
    tmp_path: Path,
    job_store: WirtelprimpfJobStore,
) -> None:
    job, quota, account_state, account_id, reservation_id = _quota_job(tmp_path, job_store)
    image_path = tmp_path / "image.png"
    _write_png(image_path)
    story_path = tmp_path / "story.md"
    story_path.write_text("Kurze Geschichte", encoding="utf-8")
    result = _story_result(job.request or _request(), image_path, story_path)
    api = _RecordingTelegramAPI()
    catalog = _RecordingCatalog()
    tracker = _RecordingMessageTracker()
    runner = WirtelprimpfJobRunner(
        job_store=job_store,
        generator_client=_NoProviderClient(result),
        slot=1,
        worker_id="worker-1",
        quota=quota,
        config=WirtelprimpfConfig(),
        catalog=catalog,
        telegram_api=api,
        message_tracker=tracker,
    )

    cycle = runner.run_once(now=UTC_NOW)

    completed = job_store.get(job.job_id)
    assert cycle.status == "completed"
    assert completed.status == "completed"
    assert _quota_status(account_state, account_id, reservation_id) == "provider_started"
    assert api.calls == ["photo", "text"]
    assert completed.checkpoint is not None
    assert completed.checkpoint.data["delivery"]["sent_indices"] == [0, 1]
    assert completed.checkpoint.data["delivery"]["message_ids"] == {"0": "101", "1": "102"}
    assert catalog.results == [result]
    assert [getattr(ref, "message_ref") for ref in tracker.refs] == ["101", "102"]


def test_worker_restart_skips_checkpointed_photo(
    tmp_path: Path,
    job_store: WirtelprimpfJobStore,
) -> None:
    job, quota, _state, _account_id, _reservation_id = _quota_job(tmp_path, job_store)
    image_path = tmp_path / "image.png"
    _write_png(image_path)
    story_path = tmp_path / "story.md"
    story_path.write_text("Kurze Geschichte", encoding="utf-8")
    result = _story_result(job.request or _request(), image_path, story_path)
    api = _RecordingTelegramAPI(fail_first_message=True)
    runner = WirtelprimpfJobRunner(
        job_store=job_store,
        generator_client=_NoProviderClient(result),
        slot=1,
        worker_id="worker-1",
        quota=quota,
        config=WirtelprimpfConfig(),
        telegram_api=api,
    )

    first = runner.run_once(now=UTC_NOW)
    second = runner.run_once(now=UTC_NOW + timedelta(seconds=5))

    assert first.status == "retry_wait"
    assert second.status == "completed"
    assert api.calls == ["photo", "text", "text"]


def test_failed_preflight_releases_quota_without_catalog_or_telegram(
    tmp_path: Path,
    job_store: WirtelprimpfJobStore,
) -> None:
    job, quota, account_state, account_id, reservation_id = _quota_job(tmp_path, job_store)
    unused_image = tmp_path / "unused.png"
    _write_png(unused_image)
    result = GeneratorResult.from_mapping(
        {
            **_result(job.request or _request(), unused_image).to_mapping(),
            "status": "failed_preflight",
            "provider_request_started": False,
            "artifacts": [],
        }
    )
    api = _RecordingTelegramAPI()
    catalog = _RecordingCatalog()
    runner = WirtelprimpfJobRunner(
        job_store=job_store,
        generator_client=_NoProviderClient(result),
        slot=1,
        worker_id="worker-1",
        quota=quota,
        config=WirtelprimpfConfig(),
        catalog=catalog,
        telegram_api=api,
    )

    cycle = runner.run_once(now=UTC_NOW)

    assert cycle.status == "failed"
    assert _quota_status(account_state, account_id, reservation_id) == "released"
    assert api.calls == []
    assert catalog.results == []


class _UnknownProviderFailureClient:
    def recover(self, request: GeneratorRequest, job_dir: Path) -> GeneratorResult | None:
        del request, job_dir
        return None

    def run(self, request: GeneratorRequest, job_dir: Path) -> GeneratorResult:
        del request, job_dir
        raise GeneratorClientError("subprocess disappeared")


class _ProviderMustNotStartClient:
    def recover(self, request: GeneratorRequest, job_dir: Path) -> GeneratorResult | None:
        del request, job_dir
        return None

    def run(self, request: GeneratorRequest, job_dir: Path) -> GeneratorResult:
        raise AssertionError((request, job_dir))


def test_worker_does_not_start_provider_after_reservation_was_released(
    tmp_path: Path,
    job_store: WirtelprimpfJobStore,
) -> None:
    job, quota, _state, account_id, reservation_id = _quota_job(tmp_path, job_store)
    quota.finalize(
        account_id,
        reservation_id,
        provider_request_started=False,
        now=UTC_NOW,
    )
    runner = WirtelprimpfJobRunner(
        job_store=job_store,
        generator_client=_ProviderMustNotStartClient(),
        slot=1,
        worker_id="worker-1",
        quota=quota,
        config=WirtelprimpfConfig(),
    )

    cycle = runner.run_once(now=UTC_NOW)

    assert cycle.status == "failed"
    assert job_store.get(job.job_id).last_error is not None
    assert job_store.get(job.job_id).last_error.kind == "QuotaReservationMissing"


def test_unknown_generator_failure_counts_quota_conservatively(
    tmp_path: Path,
    job_store: WirtelprimpfJobStore,
) -> None:
    _job_value, quota, account_state, account_id, reservation_id = _quota_job(
        tmp_path,
        job_store,
        max_attempts=1,
    )
    runner = WirtelprimpfJobRunner(
        job_store=job_store,
        generator_client=_UnknownProviderFailureClient(),
        slot=1,
        worker_id="worker-1",
        quota=quota,
        config=WirtelprimpfConfig(),
    )

    cycle = runner.run_once(now=UTC_NOW)

    assert cycle.status == "failed"
    assert _quota_status(account_state, account_id, reservation_id) == "indeterminate_started"


class _NoProviderClient:
    def __init__(self, result: GeneratorResult) -> None:
        self.result = result
        self.recover_calls = 0
        self.run_calls = 0
        self.cancel_calls = 0

    def recover(self, request: GeneratorRequest, job_dir: Path) -> GeneratorResult | None:
        del request, job_dir
        self.recover_calls += 1
        return self.result

    def run(self, request: GeneratorRequest, job_dir: Path) -> GeneratorResult:
        del request, job_dir
        self.run_calls += 1
        raise AssertionError("provider must not be called when a valid result exists")

    def cancel(self) -> None:
        self.cancel_calls += 1


def test_result_file_allows_recovery_without_new_provider_request(
    tmp_path: Path,
    job_store: WirtelprimpfJobStore,
) -> None:
    request = _request()
    job = _job(tmp_path, request=request)
    _queue(job_store, job)
    job_dir = Path(job.job_dir)
    job_dir.mkdir(parents=True, mode=0o700)
    image_path = job_dir / "image.png"
    image_path.write_bytes(b"not-real-png-but-hashed")
    result_path = job_dir / "result.json"
    expected_result = _result(request, image_path)
    result_path.write_text(json.dumps(expected_result.to_mapping()), encoding="utf-8")
    result_path.chmod(0o600)
    client = _NoProviderClient(expected_result)
    runner = WirtelprimpfJobRunner(
        job_store=job_store,
        generator_client=client,
        slot=1,
        worker_id="worker-1",
    )

    cycle = runner.run_once(now=UTC_NOW)

    assert cycle.status == "delivering"
    assert cycle.job_id == "j1"
    assert client.recover_calls == 1
    assert client.run_calls == 0
    recovered = job_store.get("j1")
    assert recovered.status == "delivering"
    assert recovered.checkpoint is not None
    assert recovered.checkpoint.stage == "result_validated"
    assert recovered.checkpoint.data["result"]["request_id"] == request.request_id


class _BlockingClient:
    def __init__(self, result: GeneratorResult) -> None:
        self.result = result
        self.entered = threading.Event()
        self.cancelled = threading.Event()

    def recover(self, request: GeneratorRequest, job_dir: Path) -> GeneratorResult | None:
        del request, job_dir
        return None

    def run(self, request: GeneratorRequest, job_dir: Path) -> GeneratorResult:
        del request, job_dir
        self.entered.set()
        self.cancelled.wait(timeout=10)
        return self.result

    def cancel(self) -> None:
        self.cancelled.set()


def test_stop_does_not_kill_polling_thread(
    tmp_path: Path,
    job_store: WirtelprimpfJobStore,
) -> None:
    request = _request()
    job = _job(tmp_path, request=request)
    _queue(job_store, job)
    job_dir = Path(job.job_dir)
    job_dir.mkdir(parents=True, mode=0o700)
    image_path = job_dir / "image.png"
    image_path.write_bytes(b"image")
    client = _BlockingClient(_result(request, image_path))
    runner = WirtelprimpfJobRunner(
        job_store=job_store,
        generator_client=client,
        slot=1,
        worker_id="worker-1",
    )
    runner.start()
    assert client.entered.wait(timeout=2)
    polling_continued = threading.Event()

    def stop_from_polling_thread() -> None:
        runner.stop(timeout_seconds=0.5)
        polling_continued.set()

    polling_thread = threading.Thread(target=stop_from_polling_thread, name="test-polling")
    polling_thread.start()
    polling_thread.join(timeout=2)

    assert polling_continued.is_set()
    assert not polling_thread.is_alive()
    assert client.cancelled.is_set()


class _IdleClient:
    def recover(self, request: GeneratorRequest, job_dir: Path) -> GeneratorResult | None:
        del request, job_dir
        return None

    def run(self, request: GeneratorRequest, job_dir: Path) -> GeneratorResult:
        raise AssertionError((request, job_dir))


def test_worker_process_lock_allows_only_one_runner_per_instance_slot(
    job_store: WirtelprimpfJobStore,
) -> None:
    first = WirtelprimpfJobRunner(job_store=job_store, generator_client=_IdleClient(), slot=1)
    duplicate = WirtelprimpfJobRunner(job_store=job_store, generator_client=_IdleClient(), slot=1)
    other_slot = WirtelprimpfJobRunner(job_store=job_store, generator_client=_IdleClient(), slot=2)
    first.start()
    other_slot.start()
    try:
        with pytest.raises(WirtelprimpfWorkerLockError):
            duplicate.start()
        assert first.is_running
        assert other_slot.is_running
        assert first.worker_thread is not None and first.worker_thread.daemon
        assert stat.S_IMODE(first.worker_lock_path.stat().st_mode) == 0o600
    finally:
        first.stop()
        other_slot.stop()

    duplicate.start()
    duplicate.stop()


def test_retryable_errors_schedule_backoff(
    tmp_path: Path,
    job_store: WirtelprimpfJobStore,
) -> None:
    _queue(job_store, _job(tmp_path, max_attempts=3))
    assert job_store.claim_next(worker_id="worker-1", now=UTC_NOW, lease_seconds=30) is not None

    job_store.fail_or_retry(
        "j1",
        JobError(kind="GeneratorProcessError", message="generator failed", retryable=True),
        UTC_NOW,
    )

    retrying = job_store.get("j1")
    assert retrying.status == "retry_wait"
    assert retrying.available_at_utc == (UTC_NOW + timedelta(seconds=5)).isoformat()
    assert job_store.claim_next(
        worker_id="worker-2",
        now=UTC_NOW + timedelta(seconds=4),
        lease_seconds=30,
    ) is None
    retried = job_store.claim_next(
        worker_id="worker-2",
        now=UTC_NOW + timedelta(seconds=5),
        lease_seconds=30,
    )
    assert retried is not None
    assert retried.attempts == 2


class _ContractFailureClient:
    def recover(self, request: GeneratorRequest, job_dir: Path) -> GeneratorResult | None:
        del request, job_dir
        raise GeneratorContractError("recovered result is not deliverable")

    def run(self, request: GeneratorRequest, job_dir: Path) -> GeneratorResult:
        raise AssertionError((request, job_dir))


def test_nonretryable_contract_error_fails_job(
    tmp_path: Path,
    job_store: WirtelprimpfJobStore,
) -> None:
    _queue(job_store, _job(tmp_path))
    runner = WirtelprimpfJobRunner(
        job_store=job_store,
        generator_client=_ContractFailureClient(),
        slot=1,
        worker_id="worker-1",
    )

    cycle = runner.run_once(now=UTC_NOW)

    assert cycle.status == "failed"
    failed = job_store.get("j1")
    assert failed.status == "failed"
    assert "delivering" not in [event.status for event in failed.history]
    assert failed.last_error is not None
    assert failed.last_error.kind == "GeneratorContractError"
    assert "not deliverable" not in failed.last_error.message


def test_queue_admission_precedes_quota_reservation(
    tmp_path: Path,
    job_store: WirtelprimpfJobStore,
) -> None:
    job = _job(tmp_path)
    order: list[str] = []

    admission = job_store.try_admit(
        job_id=job.job_id,
        idempotency_key=job.idempotency_key,
        capacity=1,
    )
    order.append(f"admission:{admission.status}")

    # Task 15 owns quota policy. Task 12 must expose a durable admission before that call.
    order.append(f"quota:{job_store.get(job.job_id).status}")
    job_store.finalize_admission(job)

    assert order == ["admission:admitted", "quota:admitting"]
    assert job_store.get(job.job_id).status == "queued"


def test_status_history_is_validated_and_terminal_state_is_final(
    tmp_path: Path,
    job_store: WirtelprimpfJobStore,
) -> None:
    _queue(job_store, _job(tmp_path))
    assert job_store.claim_next(worker_id="worker-1", now=UTC_NOW, lease_seconds=30) is not None
    job_store.checkpoint(
        "j1",
        JobCheckpoint(stage="result_validated", data={"result": {}}, updated_at_utc=UTC_NOW.isoformat()),
    )
    job_store.complete("j1")

    completed = job_store.get("j1")
    assert [event.status for event in completed.history] == [
        "admitting",
        "queued",
        "running",
        "delivering",
        "completed",
    ]
    with pytest.raises(WirtelprimpfJobStateError):
        job_store.fail_or_retry(
            "j1",
            JobError(kind="late", message="late", retryable=True),
            UTC_NOW,
        )


def test_store_rejects_image_bytes(
    tmp_path: Path,
    job_store: WirtelprimpfJobStore,
) -> None:
    admission = job_store.try_admit(job_id="j1", idempotency_key="event-1", capacity=1)
    assert admission.status == "admitted"
    with pytest.raises(WirtelprimpfJobModelError):
        job_store.finalize_admission(_job(tmp_path, payload={"image_bytes": b"secret image"}))


def test_due_deletes_have_absolute_priority_without_digest_starving_generation(
    tmp_path: Path,
    job_store: WirtelprimpfJobStore,
) -> None:
    _queue(job_store, _job(tmp_path, job_id="g1", idempotency_key="g1"))
    for index, kind in enumerate(("delete", "digest", "delete"), start=1):
        _queue(
            job_store,
            _job(
                tmp_path,
                job_id=f"m{index}",
                idempotency_key=f"m{index}",
                kind=kind,
                due_at_utc=(UTC_NOW - timedelta(minutes=index)).isoformat(),
            ),
        )

    claimed_ids: list[str] = []
    for index in range(3):
        claimed = job_store.claim_next(
            worker_id=f"worker-{index}",
            now=UTC_NOW,
            lease_seconds=1,
        )
        assert claimed is not None
        claimed_ids.append(claimed.job_id)

    assert claimed_ids == ["m3", "m1", "g1"]


class _LifecycleWorker:
    def __init__(self, lifecycle: list[str]) -> None:
        self.lifecycle = lifecycle

    def start(self) -> None:
        self.lifecycle.append("worker:start")

    def stop(self, timeout_seconds: float = 10.0) -> None:
        self.lifecycle.append(f"worker:stop:{timeout_seconds}")


def test_bridge_owns_worker_lifecycle_without_product_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lifecycle: list[str] = []
    worker = _LifecycleWorker(lifecycle)
    bridge = object.__new__(TelegramRuntimeBridge)
    bridge.wirtelprimpf_job_runner = worker
    bridge.runtime_features = ()
    bridge.api = object()
    bridge.instruction_store = object()
    bridge.run_config = type(
        "RunConfig",
        (),
        {"instance_name": INSTANCE_NAME, "slot": 1, "openai_api_key": ""},
    )()
    bridge.bot_identity = object()
    bridge.context = object()
    bridge.chat_state = object()
    bridge.instances_dir = Path("/unused")
    monkeypatch.setattr(bridge, "refresh_bot_identity_if_missing", lambda: None)

    def fake_polling(*args: Any, **kwargs: Any) -> None:
        del args, kwargs
        lifecycle.append("poll")

    monkeypatch.setattr("TeeBotus.runtime.telegram_runner.telegram_runtime.run_polling", fake_polling)

    bridge.run_polling()

    assert lifecycle == ["worker:start", "poll", "worker:stop:10.0"]
    assert bridge.runtime_features == ()


def test_worker_tick_is_capped_at_fifteen_seconds(job_store: WirtelprimpfJobStore) -> None:
    runner = WirtelprimpfJobRunner(
        job_store=job_store,
        generator_client=_IdleClient(),
        slot=1,
        tick_seconds=60,
    )

    assert runner.tick_seconds == 15.0


def test_job_ids_are_plain_safe_tokens(job_store: WirtelprimpfJobStore) -> None:
    with pytest.raises(WirtelprimpfJobModelError):
        job_store.try_admit(job_id="../escape", idempotency_key="event", capacity=1)
    with pytest.raises(WirtelprimpfJobModelError):
        job_store.try_admit(job_id=str(UUID(int=0)) + "\n", idempotency_key="event", capacity=1)
