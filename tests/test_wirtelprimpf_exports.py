from __future__ import annotations

import io
import json
import stat
import zipfile
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path

import pytest

import TeeBotus.features.wirtelprimpf.worker as worker_module
from TeeBotus.adapters.telegram_runtime import TelegramAPIError
from TeeBotus.features.wirtelprimpf.config import WirtelprimpfConfig
from TeeBotus.features.wirtelprimpf.exports import (
    StoryExportBuilder,
    StoryExportError,
    parse_story_volume_id,
    story_page,
    story_volume_id,
)
from TeeBotus.features.wirtelprimpf.models import CatalogRecord, StoryVolume, WirtelprimpfJob
from TeeBotus.features.wirtelprimpf.state import (
    WirtelprimpfAccountStateStore,
    WirtelprimpfJobStore,
)
from TeeBotus.features.wirtelprimpf.worker import WirtelprimpfJobRunner
from TeeBotus.runtime.accounts import (
    AccountStore,
    StaticSecretProvider,
    telegram_identity_key,
)


NOW = datetime(2026, 8, 3, 10, 0, tzinfo=timezone.utc)


def _volume(root: Path, number: int, *, title: str | None = None) -> StoryVolume:
    story = root / f"Wirtelprimpf_Story_{number}.md"
    story.write_text(
        f"# {title or f'Band {number}'}\n\nKanonischer Inhalt {number}.\n",
        encoding="utf-8",
    )
    data = story.read_bytes()
    return StoryVolume(
        number,
        title or f"Band {number}",
        story,
        2,
        sha256(data).hexdigest(),
        len(data),
    )


def _record(root: Path, index: int, *, generation_id: str | None = None) -> CatalogRecord:
    image = root / f"image-{index}.png"
    story = root / f"part-{index}.md"
    image.write_bytes(f"image-{index}".encode())
    story.write_text(f"## Teil {index}\n", encoding="utf-8")
    data = image.read_bytes()
    story_data = story.read_bytes()
    return CatalogRecord(
        generation_id=generation_id or f"generation-{index}",
        request_id=f"request-{index}",
        created_at_utc=NOW + timedelta(minutes=index),
        operation="story",
        cat_identity=None,
        story_volume=1,
        metadata_path=root / f"image-{index}.meta.json",
        image_path=image,
        story_part_path=story,
        full_story_path=root / "Wirtelprimpf_Story_1.md",
        image_sha256=sha256(data).hexdigest(),
        image_bytes=len(data),
        manifest_confirmed=True,
        source="sidecar",
        valid=True,
        story_sha256=sha256(story_data).hexdigest(),
        story_bytes=len(story_data),
    )


def _image_reader(record: CatalogRecord, *, max_bytes: int) -> bytes:
    assert record.image_path is not None
    data = record.image_path.read_bytes()
    if len(data) > max_bytes:
        raise ValueError("too large")
    return data


def _story_reader(record: CatalogRecord, *, max_bytes: int) -> str:
    assert record.story_part_path is not None
    data = record.story_part_path.read_bytes()
    if len(data) > max_bytes:
        raise ValueError("too large")
    return data.decode("utf-8")


def test_story_page_uses_eight_stable_volume_ids_and_marks_latest_active(
    tmp_path: Path,
) -> None:
    volumes = [_volume(tmp_path, number) for number in range(1, 11)]

    first = story_page(volumes, 0)
    second = story_page(volumes, 1)

    assert [entry.volume.volume for entry in first.entries] == list(range(1, 9))
    assert [entry.volume.volume for entry in second.entries] == [9, 10]
    assert first.has_previous is False and first.has_next is True
    assert second.has_previous is True and second.has_next is False
    assert second.entries[-1].status == "active"
    assert second.entries[0].status == "completed"
    assert story_volume_id(10) == "wp-story-v1:10"
    assert parse_story_volume_id("wp-story-v1:10") == 10
    assert story_page([_volume(tmp_path, 4000)], 0).entries == ()
    with pytest.raises(StoryExportError):
        parse_story_volume_id("wp-story-v1:4000")
    with pytest.raises(StoryExportError):
        parse_story_volume_id("../../10")


def test_without_images_uses_canonical_story_markdown(tmp_path: Path) -> None:
    volume = _volume(tmp_path, 1, title="Nebelkatzen")
    builder = StoryExportBuilder(tmp_path, _image_reader, _story_reader)

    artifact = builder.markdown_export(volume)

    assert artifact.data == volume.full_story_path.read_bytes()  # type: ignore[union-attr]
    assert artifact.filename == "Wirtelprimpf-Story-I-nebelkatzen.md"
    assert artifact.content_type == "text/markdown"


def test_full_story_cache_change_is_rejected(tmp_path: Path) -> None:
    volume = _volume(tmp_path, 1)
    assert volume.full_story_path is not None
    original = volume.full_story_path.read_bytes()
    volume.full_story_path.write_bytes(b"x" * len(original))
    builder = StoryExportBuilder(tmp_path, _image_reader, _story_reader)

    with pytest.raises(StoryExportError, match="changed"):
        builder.markdown_export(volume)


def test_full_story_without_integrity_metadata_is_rejected(tmp_path: Path) -> None:
    volume = _volume(tmp_path, 1)
    builder = StoryExportBuilder(tmp_path, _image_reader, _story_reader)

    with pytest.raises(StoryExportError, match="changed"):
        builder.markdown_export(replace(volume, full_story_sha256=None))


def test_full_story_symlink_must_resolve_inside_allowed_root(tmp_path: Path) -> None:
    story_root = tmp_path / "stories"
    story_root.mkdir()
    target = story_root / "canonical.md"
    target.write_text("# Sicher\n", encoding="utf-8")
    inside = story_root / "inside.md"
    inside.symlink_to(target)
    outside_target = tmp_path / "outside.md"
    outside_target.write_text("# Geheim\n", encoding="utf-8")
    outside = story_root / "outside-link.md"
    outside.symlink_to(outside_target)
    secret_dir = story_root / "secret-agents"
    secret_dir.mkdir()
    secret = secret_dir / "private.md"
    secret.write_text("# Privat\n", encoding="utf-8")
    secret_link = story_root / "secret-link.md"
    secret_link.symlink_to(secret)
    builder = StoryExportBuilder(story_root, _image_reader, _story_reader)

    safe_data = target.read_bytes()
    safe = builder.markdown_export(
        StoryVolume(1, "Sicher", inside, 1, sha256(safe_data).hexdigest(), len(safe_data))
    )

    assert safe.data == b"# Sicher\n"
    with pytest.raises(StoryExportError, match="root"):
        builder.markdown_export(StoryVolume(2, "Unsicher", outside, 1))
    with pytest.raises(StoryExportError, match="excluded"):
        builder.markdown_export(StoryVolume(3, "Privat", secret_link, 1))


def test_zip_export_is_deterministic_and_maps_story_parts_to_images(
    tmp_path: Path,
) -> None:
    volume = _volume(tmp_path, 1, title="Nebelkatzen")
    records = [_record(tmp_path, 2), _record(tmp_path, 1)]
    builder = StoryExportBuilder(tmp_path, _image_reader, _story_reader)

    first = builder.zip_export(volume, records)
    second = builder.zip_export(volume, records)

    assert first.data == second.data
    assert first.filename == "Wirtelprimpf-Story-I-nebelkatzen.zip"
    with zipfile.ZipFile(io.BytesIO(first.data)) as archive:
        assert archive.namelist() == [
            "README.md",
            "Story.md",
            "manifest.json",
            "images/0001.png",
            "images/0002.png",
        ]
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["schema_version"] == 1
        assert manifest["volume"] == 1
        assert manifest["entries"][0]["generation_id"] == "generation-1"
        assert manifest["entries"][0]["story_part"] == "part-1.md"
        assert manifest["entries"][0]["image"] == "images/0001.png"
        assert manifest["entries"][0]["image_sha256"] == records[1].image_sha256
        readme = archive.read("README.md").decode("utf-8")
        assert "Nebelkatzen" in readme
        assert (NOW + timedelta(minutes=2)).isoformat() in readme
        assert all("prompt" not in name.casefold() for name in archive.namelist())


def test_zip_rejects_duplicate_generation_and_oversized_output(tmp_path: Path) -> None:
    volume = _volume(tmp_path, 1)
    duplicate = [_record(tmp_path, 1), _record(tmp_path, 2, generation_id="generation-1")]
    builder = StoryExportBuilder(tmp_path, _image_reader, _story_reader)

    with pytest.raises(StoryExportError, match="duplicate"):
        builder.zip_export(volume, duplicate)

    tiny = StoryExportBuilder(
        tmp_path,
        _image_reader,
        _story_reader,
        max_export_bytes=32,
    )
    with pytest.raises(StoryExportError, match="45 MB|limit"):
        tiny.zip_export(volume, [_record(tmp_path, 3)])


def test_zip_rejects_unsafe_story_part_and_secret_agent_record(tmp_path: Path) -> None:
    volume = _volume(tmp_path, 1)
    record = _record(tmp_path, 1)
    builder = StoryExportBuilder(tmp_path, _image_reader, _story_reader)

    with pytest.raises(StoryExportError, match="unsafe"):
        builder.zip_export(
            volume,
            [replace(record, story_part_path=tmp_path / "unsafe story part.md")],
        )
    with pytest.raises(StoryExportError, match="invalid"):
        builder.zip_export(volume, [replace(record, operation="secret_agent")])

    secret_dir = tmp_path / "secret-agents"
    secret_dir.mkdir()
    hidden = secret_dir / "hidden.png"
    hidden.write_bytes(b"hidden")
    with pytest.raises(StoryExportError, match="excluded"):
        builder.zip_export(
            volume,
            [
                replace(
                    record,
                    image_path=hidden,
                    image_sha256=sha256(b"hidden").hexdigest(),
                    image_bytes=len(b"hidden"),
                )
            ],
        )


def test_zip_rejects_story_part_deleted_after_catalog_selection(tmp_path: Path) -> None:
    volume = _volume(tmp_path, 1)
    record = _record(tmp_path, 1)
    assert record.story_part_path is not None
    record.story_part_path.unlink()
    builder = StoryExportBuilder(tmp_path, _image_reader, _story_reader)

    with pytest.raises(StoryExportError, match="story part"):
        builder.zip_export(volume, [record])


def test_zip_bounds_aggregate_uncompressed_inputs(tmp_path: Path) -> None:
    volume = _volume(tmp_path, 1)
    records = []
    for index in (1, 2):
        record = _record(tmp_path, index)
        assert record.image_path is not None
        data = b"\0" * 1_100_000
        record.image_path.write_bytes(data)
        records.append(
            replace(
                record,
                image_sha256=sha256(data).hexdigest(),
                image_bytes=len(data),
            )
        )
    builder = StoryExportBuilder(
        tmp_path,
        _image_reader,
        _story_reader,
        max_export_bytes=2_000_000,
    )

    with pytest.raises(StoryExportError, match="limit"):
        builder.zip_export(volume, records)


class _IdleGenerator:
    def recover(self, request: object, job_dir: Path) -> None:
        raise AssertionError((request, job_dir))

    def run(self, request: object, job_dir: Path) -> None:
        raise AssertionError((request, job_dir))


class _ExportCatalog:
    def __init__(self, root: Path, volume: StoryVolume, records: list[CatalogRecord]) -> None:
        self.media_root = root
        self.volume = volume
        self.records = records

    def story_volumes(self) -> tuple[StoryVolume, ...]:
        return (self.volume,)

    def story_artifacts(self, volume: int) -> tuple[CatalogRecord, ...]:
        assert volume == self.volume.volume
        return tuple(self.records)

    def read_verified_image(self, record: CatalogRecord, *, max_bytes: int) -> bytes:
        return _image_reader(record, max_bytes=max_bytes)

    def read_verified_story_part(self, record: CatalogRecord, *, max_bytes: int) -> str:
        return _story_reader(record, max_bytes=max_bytes)


class _ExportTelegram:
    def __init__(self) -> None:
        self.documents: list[tuple[bytes, str, str]] = []
        self.messages: list[str] = []

    def send_document(
        self,
        chat_id: str,
        data: bytes,
        filename: str,
        content_type: str,
        **kwargs: object,
    ) -> int:
        del chat_id, kwargs
        self.documents.append((data, filename, content_type))
        return 701

    def send_message(self, chat_id: str, text: str, **kwargs: object) -> int:
        del chat_id, kwargs
        self.messages.append(text)
        return 702


def _export_runner(
    root: Path,
    *,
    with_images: bool,
    max_export_bytes: int = 45_000_000,
) -> tuple[WirtelprimpfJobRunner, WirtelprimpfJobStore, _ExportTelegram]:
    account_store = AccountStore(
        root / "accounts",
        "WirtelprimpfBot",
        StaticSecretProvider(b"e" * 32),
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
    job_store = WirtelprimpfJobStore(
        root / "runtime",
        instance_name="WirtelprimpfBot",
        secret_provider=account_store.secret_provider,
        retry_base_seconds=1,
    )
    volume = _volume(root, 1, title="Nebelkatzen")
    records = [_record(root, 1)]
    payload = {
        "account_id": account_id,
        "chat_id": "123",
        "identity_key": identity_key,
        "adapter_slot": 1,
        "volume_id": "wp-story-v1:1",
        "with_images": with_images,
    }
    admission = job_store.try_admit(
        job_id="story-export-test",
        idempotency_key="story-export-event",
        capacity=8,
        kind="story_export",
        payload=payload,
        now=NOW,
    )
    assert admission.status == "admitted"
    job_store.finalize_admission(
        WirtelprimpfJob(
            job_id="story-export-test",
            idempotency_key="story-export-event",
            kind="story_export",
            created_at_utc=NOW.isoformat(),
            due_at_utc=NOW.isoformat(),
            payload=payload,
        )
    )
    telegram = _ExportTelegram()
    runner = WirtelprimpfJobRunner(
        job_store=job_store,
        generator_client=_IdleGenerator(),
        slot=1,
        worker_id="worker-1",
        catalog=_ExportCatalog(root, volume, records),
        telegram_api=telegram,
        account_state=account_state,
        config=WirtelprimpfConfig(max_export_bytes=max_export_bytes),
    )
    return runner, job_store, telegram


def test_export_worker_uses_mode_0600_temp_and_removes_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner, job_store, telegram = _export_runner(tmp_path, with_images=True)
    original = worker_module._write_private_export
    observed: list[tuple[Path, int]] = []

    def record_private_export(worker_dir: Path, data: bytes, suffix: str) -> Path:
        path = original(worker_dir, data, suffix)
        observed.append((path, stat.S_IMODE(path.stat().st_mode)))
        return path

    monkeypatch.setattr(worker_module, "_write_private_export", record_private_export)

    result = runner.run_once(NOW)

    assert result.status == "completed"
    assert job_store.get("story-export-test").status == "completed"
    assert len(telegram.documents) == 1
    assert observed and observed[0][1] == 0o600
    assert not observed[0][0].exists()


def test_export_worker_restart_does_not_resend_checkpointed_document(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner, job_store, telegram = _export_runner(tmp_path, with_images=False)
    complete = job_store.complete
    calls = 0

    def fail_first_completion(job_id: str) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("simulated completion crash")
        complete(job_id)

    monkeypatch.setattr(job_store, "complete", fail_first_completion)

    first = runner.run_once(NOW)
    second = runner.run_once(NOW + timedelta(seconds=2))

    assert first.status == "retry_wait"
    assert second.status == "completed"
    assert len(telegram.documents) == 1
    checkpoint = job_store.get("story-export-test").checkpoint
    assert checkpoint is not None
    assert checkpoint.stage == "story_export_sent"
    assert checkpoint.data == {"message_id": "701"}


def test_export_completion_exhaustion_reports_failed_cycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner, job_store, telegram = _export_runner(tmp_path, with_images=False)

    def fail_completion(job_id: str) -> None:
        raise OSError(job_id)

    monkeypatch.setattr(job_store, "complete", fail_completion)

    results = [
        runner.run_once(NOW),
        runner.run_once(NOW + timedelta(seconds=2)),
        runner.run_once(NOW + timedelta(seconds=4)),
    ]

    assert [result.status for result in results] == [
        "retry_wait",
        "retry_wait",
        "failed",
    ]
    assert job_store.get("story-export-test").status == "failed"
    assert len(telegram.documents) == 1


def test_export_over_limit_fails_before_telegram_send(tmp_path: Path) -> None:
    runner, job_store, telegram = _export_runner(
        tmp_path,
        with_images=True,
        max_export_bytes=32,
    )

    result = runner.run_once(NOW)

    assert result.status == "completed"
    assert job_store.get("story-export-test").status == "completed"
    assert telegram.documents == []
    assert len(telegram.messages) == 1
    assert "zu groß" in telegram.messages[0]


def test_export_job_claim_is_bound_to_adapter_slot(tmp_path: Path) -> None:
    _runner, job_store, _telegram = _export_runner(tmp_path, with_images=False)

    wrong_slot = job_store.claim_next(
        worker_id="worker-2",
        now=NOW,
        lease_seconds=30,
        digest_adapter_slot=2,
    )
    correct_slot = job_store.claim_next(
        worker_id="worker-1",
        now=NOW,
        lease_seconds=30,
        digest_adapter_slot=1,
    )

    assert wrong_slot is None
    assert correct_slot is not None
    assert correct_slot.kind == "story_export"


def test_export_rechecks_private_route_immediately_before_send(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner, job_store, telegram = _export_runner(tmp_path, with_images=False)
    original = worker_module._read_private_export

    def change_route_after_read(path: Path, max_bytes: int) -> bytes:
        data = original(path, max_bytes)
        account_store = runner.account_state.account_store  # type: ignore[union-attr]
        account_store.update_identity_route(
            telegram_identity_key(42),
            channel="telegram",
            chat_id="999",
            chat_type="private",
            adapter_slot=1,
        )
        return data

    monkeypatch.setattr(worker_module, "_read_private_export", change_route_after_read)

    result = runner.run_once(NOW)

    assert result.status == "failed"
    assert job_store.get("story-export-test").status == "failed"
    assert telegram.documents == []


def test_export_attempt_removes_private_orphan_from_crashed_attempt(tmp_path: Path) -> None:
    runner, _job_store, _telegram = _export_runner(tmp_path, with_images=False)
    orphan = worker_module._write_private_export(
        runner.worker_dir,
        b"orphaned plaintext",
        ".md",
    )

    result = runner.run_once(NOW)

    assert result.status == "completed"
    assert not orphan.exists()


def test_idle_worker_cycle_removes_orphan_after_terminal_job(tmp_path: Path) -> None:
    runner, _job_store, _telegram = _export_runner(tmp_path, with_images=False)
    assert runner.run_once(NOW).status == "completed"
    orphan = worker_module._write_private_export(
        runner.worker_dir,
        b"orphan after terminal transition",
        ".zip",
    )

    result = runner.run_once(NOW + timedelta(seconds=1))

    assert result.status == "idle"
    assert not orphan.exists()


def test_export_deleted_after_admission_sends_clear_error(tmp_path: Path) -> None:
    runner, job_store, telegram = _export_runner(tmp_path, with_images=False)
    runner.catalog.story_volumes = lambda: ()  # type: ignore[method-assign,union-attr]

    result = runner.run_once(NOW)

    assert result.status == "completed"
    assert job_store.get("story-export-test").status == "completed"
    assert telegram.documents == []
    assert len(telegram.messages) == 1
    assert "nicht mehr verfügbar" in telegram.messages[0]


def test_export_429_retry_is_based_on_failure_time(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner, job_store, telegram = _export_runner(tmp_path, with_images=False)
    ticks = iter((100.0, 110.0))
    monkeypatch.setattr(worker_module, "monotonic", lambda: next(ticks))

    def rate_limited(*args: object, **kwargs: object) -> int:
        del args, kwargs
        raise TelegramAPIError("rate limited", status_code=429, retry_after=20)

    monkeypatch.setattr(telegram, "send_document", rate_limited)

    result = runner.run_once(NOW)

    retried = job_store.get("story-export-test")
    assert result.status == "retry_wait"
    assert retried.available_at_utc == (NOW + timedelta(seconds=30)).isoformat()
