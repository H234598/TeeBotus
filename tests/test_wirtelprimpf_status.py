from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime
import fcntl
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

from TeeBotus.features.wirtelprimpf import cli as cli_module
from TeeBotus.features.wirtelprimpf.catalog import WirtelprimpfCatalog
from TeeBotus.features.wirtelprimpf.config import WirtelprimpfConfig
from TeeBotus.features.wirtelprimpf.models import (
    GeneratorCapabilities,
    CatalogRebuildResult,
    JobError,
    JobStatusEvent,
    WirtelprimpfAccountState,
    WirtelprimpfJob,
)
from TeeBotus.features.wirtelprimpf.status import build_wirtelprimpf_status
from TeeBotus.features.wirtelprimpf.state import (
    WirtelprimpfAccountStateStore,
    WirtelprimpfJobStore,
    delete_wirtelprimpf_account_data,
    recover_wirtelprimpf_account_data_deletions,
)
from TeeBotus.runtime.accounts import AccountStore, StaticSecretProvider, telegram_identity_key


ACCOUNT_ID = "account-secret-sentinel"
TELEGRAM_CHAT_ID = "telegram-chat-secret-sentinel"
SECRET = "OPENAI_SECRET_SENTINEL"


@dataclass
class FakeAccountStore:
    states: dict[str, dict[str, object]]

    def list_account_ids(self) -> tuple[str, ...]:
        return tuple(self.states)

    def read_agent_state(self, account_id: str) -> dict[str, object]:
        return self.states[account_id]


@dataclass
class FakeJobStore:
    jobs: tuple[WirtelprimpfJob, ...]
    lock_path: Path

    def list_jobs(self) -> tuple[WirtelprimpfJob, ...]:
        return self.jobs

    def read_snapshot(self) -> tuple[WirtelprimpfJob, ...]:
        return self.jobs


@dataclass
class FakeCatalog:
    count: int

    def record_count(self) -> int:
        return self.count

    def snapshot_record_count(self) -> int:
        return self.count


@dataclass
class FakeGeneratorClient:
    value: GeneratorCapabilities

    def peek_capabilities(self) -> GeneratorCapabilities:
        return self.value

    def capabilities(self) -> GeneratorCapabilities:
        raise AssertionError("status must not start generator capability discovery")


def _enabled_config(tmp_path: Path) -> WirtelprimpfConfig:
    repo = tmp_path / "Wirtelprimpf-generator"
    repo.mkdir()
    python = tmp_path / "python"
    script = repo / "generator.py"
    env_file = tmp_path / ".env"
    for path in (python, script, env_file):
        path.write_text("fixture", encoding="utf-8")
    return WirtelprimpfConfig(
        enabled=True,
        generator_python=python,
        generator_script=script,
        generator_env_file=env_file,
        repo_path=repo,
    )


def _capabilities(*, compatible: bool = True) -> GeneratorCapabilities:
    return GeneratorCapabilities(
        contract_schema_versions=(1,) if compatible else (2,),
        generator_version="1.2.3",
        operations=("story", "secret_agent") if compatible else ("story",),
        cats=("morticia", "gomez") if compatible else (),
        metadata_schema_versions=(1,),
        modes=("classic", "story", "both"),
    )


def _active_state() -> dict[str, object]:
    state = WirtelprimpfAccountState.from_mapping(
        {"subscription": {"enabled": True}}
    ).to_mapping()
    state["callback_tokens"] = {
        SECRET: {
            "route": TELEGRAM_CHAT_ID,
            "story": "Geschichtsteil",
        }
    }
    return {"wirtelprimpf": state}


def _jobs() -> tuple[WirtelprimpfJob, ...]:
    return (
        WirtelprimpfJob(
            job_id="generation-1",
            idempotency_key="generation-key",
            kind="generation",
            payload={"account_id": ACCOUNT_ID, "chat_id": TELEGRAM_CHAT_ID},
            created_at_utc="2026-08-03T08:00:00+00:00",
        ),
        WirtelprimpfJob(
            job_id="digest-1",
            idempotency_key="digest-key",
            kind="digest",
            payload={"account_id": ACCOUNT_ID},
            created_at_utc="2026-08-03T08:01:00+00:00",
            due_at_utc="2026-08-04T06:00:00+00:00",
        ),
        WirtelprimpfJob(
            job_id="delete-1",
            idempotency_key="delete-key",
            kind="delete",
            payload={"account_id": ACCOUNT_ID, "message_id": "123"},
            created_at_utc="2026-08-03T08:02:00+00:00",
            due_at_utc="2026-08-03T08:03:00+00:00",
        ),
        WirtelprimpfJob(
            job_id="completed-1",
            idempotency_key="completed-key",
            status="completed",
            created_at_utc="2026-08-03T07:00:00+00:00",
            history=(
                JobStatusEvent("admitting", "2026-08-03T07:00:00+00:00"),
                JobStatusEvent("queued", "2026-08-03T07:00:01+00:00"),
                JobStatusEvent("running", "2026-08-03T07:00:02+00:00"),
                JobStatusEvent("completed", "2026-08-03T07:00:03+00:00"),
            ),
        ),
        WirtelprimpfJob(
            job_id="failed-1",
            idempotency_key="failed-key",
            status="failed",
            created_at_utc="2026-08-03T07:30:00+00:00",
            last_error=JobError("DeleteExpired", SECRET, False),
            history=(
                JobStatusEvent("admitting", "2026-08-03T07:30:00+00:00"),
                JobStatusEvent("queued", "2026-08-03T07:30:01+00:00"),
                JobStatusEvent("running", "2026-08-03T07:30:02+00:00"),
                JobStatusEvent("failed", "2026-08-03T07:30:03+00:00"),
            ),
        ),
    )


def test_status_contains_aggregates_but_no_account_routes_or_secrets(
    tmp_path: Path,
) -> None:
    lock_path = tmp_path / "jobs.lock"
    lock_path.touch()
    status = build_wirtelprimpf_status(
        _enabled_config(tmp_path),
        account_store=FakeAccountStore(
            {
                ACCOUNT_ID: _active_state(),
                "second-account": _active_state(),
                "inactive-account": {"wirtelprimpf": {}},
            }
        ),
        job_store=FakeJobStore(_jobs(), lock_path),
        catalog=FakeCatalog(7),
        generator_client=FakeGeneratorClient(_capabilities()),
        worker_lock_path=lock_path,
        now=datetime.fromisoformat("2026-08-03T07:00:00+00:00"),
    )

    text = status.render()

    assert "active_subscription_count=2" in text
    assert "pending_generation_jobs=1" in text
    assert "pending_digest_jobs=1" in text
    assert "pending_delete_jobs=1" in text
    assert "catalog_record_count=7" in text
    assert "lock_status=free" in text
    assert "last_success_at_utc=2026-08-03T07:00:03+00:00" in text
    assert "last_error_class=DeleteExpired" in text
    assert "next_scheduler_tick_at_utc=2026-08-04T06:00:00+00:00" in text
    assert ACCOUNT_ID not in text
    assert TELEGRAM_CHAT_ID not in text
    assert SECRET not in text
    assert "Geschichtsteil" not in text


def test_status_snapshot_does_not_create_job_store_lock(tmp_path: Path) -> None:
    _account_store, job_store = _privacy_stores(tmp_path)

    build_wirtelprimpf_status(
        _enabled_config(tmp_path),
        account_store=FakeAccountStore({}),
        job_store=job_store,
        catalog=FakeCatalog(0),
        generator_client=FakeGeneratorClient(_capabilities()),
        worker_lock_path=tmp_path / "worker.lock",
    )

    assert not job_store.lock_path.exists()


def test_status_snapshot_does_not_mutate_catalog_files(tmp_path: Path) -> None:
    config = _enabled_config(tmp_path)
    archive = tmp_path / "Wirtelprimpf-0001"
    archive.mkdir()
    database_path = tmp_path / "runtime" / "catalog.sqlite3"
    catalog = WirtelprimpfCatalog(archive, database_path)
    assert catalog.record_count() == 0
    before = {
        path.relative_to(tmp_path): (
            path.stat().st_size,
            path.stat().st_mtime_ns,
            path.stat().st_ctime_ns,
            path.stat().st_mode,
        )
        for path in (database_path.parent, *database_path.parent.iterdir())
    }

    build_wirtelprimpf_status(
        config,
        account_store=FakeAccountStore({}),
        job_store=FakeJobStore((), tmp_path / "jobs.lock"),
        catalog=catalog,
        generator_client=FakeGeneratorClient(_capabilities()),
        worker_lock_path=tmp_path / "worker.lock",
    )

    after = {
        path.relative_to(tmp_path): (
            path.stat().st_size,
            path.stat().st_mtime_ns,
            path.stat().st_ctime_ns,
            path.stat().st_mode,
        )
        for path in (database_path.parent, *database_path.parent.iterdir())
    }
    assert before == after


def test_catalog_rebuild_reuses_archive_path_returned_by_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account_store, job_store = _privacy_stores(tmp_path)
    config = _enabled_config(tmp_path)
    archive = tmp_path / "Wirtelprimpf-0001"
    archive.mkdir()
    observed_archives: list[Path] = []

    class RebuildCatalog:
        def __init__(self, archive_path: Path, _database_path: Path) -> None:
            observed_archives.append(archive_path)

        def rebuild(self) -> CatalogRebuildResult:
            return CatalogRebuildResult(indexed=0, invalid=0, skipped=0)

    monkeypatch.setattr(
        WirtelprimpfConfig,
        "validate_runtime_paths",
        lambda _self: archive,
    )
    monkeypatch.setattr(
        WirtelprimpfConfig,
        "active_archive_path",
        lambda _self: (_ for _ in ()).throw(
            AssertionError("CLI must reuse the archive path returned by validation")
        ),
    )
    monkeypatch.setattr(cli_module, "WirtelprimpfCatalog", RebuildCatalog)
    runtime = cli_module._CliRuntime(
        instance_dir=tmp_path / "WirtelprimpfBot",
        config=config,
        account_store=account_store,
        job_store=job_store,
        jobs=(),
        catalog=FakeCatalog(0),  # type: ignore[arg-type]
        generator_client=FakeGeneratorClient(_capabilities()),
    )

    payload, healthy = cli_module._dispatch(
        SimpleNamespace(command="catalog-rebuild", dry_run=True),
        runtime,
    )

    assert healthy is True
    assert payload["status"] == "dry_run"
    assert observed_archives == [archive]


def test_catalog_snapshot_reads_committed_wal_without_mutating_source(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "catalog.sqlite3"
    connection = sqlite3.connect(database_path)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA wal_autocheckpoint=0")
        connection.execute("CREATE TABLE generations (generation_id TEXT PRIMARY KEY)")
        connection.commit()
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.execute("INSERT INTO generations VALUES ('committed-in-wal')")
        connection.commit()
        source_paths = tuple(
            path
            for path in (
                database_path,
                Path(f"{database_path}-wal"),
                Path(f"{database_path}-shm"),
            )
            if path.exists()
        )
        before = {
            path.name: (
                path.stat().st_size,
                path.stat().st_mtime_ns,
                path.stat().st_ctime_ns,
                path.stat().st_mode,
            )
            for path in source_paths
        }

        count = cli_module._ReadOnlyCatalog(database_path).snapshot_record_count()

        after = {
            path.name: (
                path.stat().st_size,
                path.stat().st_mtime_ns,
                path.stat().st_ctime_ns,
                path.stat().st_mode,
            )
            for path in source_paths
        }
        assert count == 1
        assert before == after
    finally:
        connection.close()


def test_status_degrades_when_catalog_is_broken(tmp_path: Path) -> None:
    class BrokenCatalog:
        def snapshot_record_count(self) -> int:
            raise RuntimeError("Geschichtsteil " + SECRET)

    status = build_wirtelprimpf_status(
        _enabled_config(tmp_path),
        account_store=FakeAccountStore({}),
        job_store=FakeJobStore((), tmp_path / "jobs.lock"),
        catalog=BrokenCatalog(),
        generator_client=FakeGeneratorClient(_capabilities()),
        worker_lock_path=tmp_path / "worker.lock",
    )

    assert status.catalog_record_count == 0
    assert status.degraded is True
    assert SECRET not in status.render()


def test_status_marks_incompatible_generator_contract(tmp_path: Path) -> None:
    status = build_wirtelprimpf_status(
        _enabled_config(tmp_path),
        account_store=FakeAccountStore({}),
        job_store=FakeJobStore((), tmp_path / "jobs.lock"),
        catalog=FakeCatalog(0),
        generator_client=FakeGeneratorClient(_capabilities(compatible=False)),
        worker_lock_path=tmp_path / "worker.lock",
    )

    assert status.contract_schema == "incompatible"
    assert status.generator_status == "incompatible"
    assert status.degraded is True


def test_status_degrades_when_generator_runtime_file_is_missing(tmp_path: Path) -> None:
    config = replace(
        _enabled_config(tmp_path),
        generator_env_file=tmp_path / "missing.env",
    )

    status = build_wirtelprimpf_status(
        config,
        account_store=FakeAccountStore({}),
        job_store=FakeJobStore((), tmp_path / "jobs.lock"),
        catalog=FakeCatalog(0),
        generator_client=FakeGeneratorClient(_capabilities()),
        worker_lock_path=tmp_path / "worker.lock",
    )

    assert status.repo_status == "ready"
    assert status.generator_status == "missing"
    assert status.contract_schema == "unavailable"
    assert status.degraded is True


def test_status_redacts_invalid_generator_version(tmp_path: Path) -> None:
    status = build_wirtelprimpf_status(
        _enabled_config(tmp_path),
        account_store=FakeAccountStore({}),
        job_store=FakeJobStore((), tmp_path / "jobs.lock"),
        catalog=FakeCatalog(0),
        generator_client=FakeGeneratorClient(
            replace(_capabilities(), generator_version=SECRET)
        ),
        worker_lock_path=tmp_path / "worker.lock",
    )

    assert status.generator_version == "invalid"
    assert status.generator_status == "incompatible"
    assert status.degraded is True
    assert SECRET not in status.render()


def test_status_reports_held_worker_lock(tmp_path: Path) -> None:
    lock_path = tmp_path / "worker.lock"
    with lock_path.open("a+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        status = build_wirtelprimpf_status(
            _enabled_config(tmp_path),
            account_store=FakeAccountStore({}),
            job_store=FakeJobStore((), tmp_path / "jobs.lock"),
            catalog=FakeCatalog(0),
            generator_client=FakeGeneratorClient(_capabilities()),
            worker_lock_path=lock_path,
        )

    assert status.lock_status == "held"


def test_disabled_status_does_not_touch_runtime_dependencies() -> None:
    class Exploding:
        def __getattr__(self, name: str) -> object:
            raise AssertionError(name)

    status = build_wirtelprimpf_status(
        WirtelprimpfConfig(enabled=False),
        account_store=Exploding(),
        job_store=Exploding(),
        catalog=Exploding(),
        generator_client=Exploding(),
    )

    assert status.enabled is False
    assert status.generator_status == "disabled"
    assert status.degraded is False


def _privacy_stores(tmp_path: Path) -> tuple[AccountStore, WirtelprimpfJobStore]:
    account_store = AccountStore(
        tmp_path / "accounts",
        "WirtelprimpfBot",
        StaticSecretProvider(b"p" * 32),
    )
    return account_store, WirtelprimpfJobStore(
        tmp_path / "runtime",
        instance_name="WirtelprimpfBot",
        secret_provider=account_store.secret_provider,
    )


def _admit_privacy_job(
    store: WirtelprimpfJobStore,
    *,
    job_id: str,
    account_id: str,
    kind: str,
    finalize: bool = True,
) -> None:
    admission = store.try_admit(
        job_id=job_id,
        idempotency_key=f"key:{job_id}",
        capacity=20,
        kind=kind,
        payload={"account_id": account_id},
    )
    assert admission.status == "admitted"
    if finalize:
        store.finalize_admission(
            WirtelprimpfJob(
                job_id=job_id,
                idempotency_key=f"key:{job_id}",
                kind=kind,
                payload={"account_id": account_id},
            )
        )


def test_account_data_deletion_is_scoped_and_retains_delete_jobs(tmp_path: Path) -> None:
    account_store, job_store = _privacy_stores(tmp_path)
    target = account_store.resolve_or_create_account(telegram_identity_key(101))
    foreign = account_store.resolve_or_create_account(telegram_identity_key(102))
    account_store.write_agent_state(target, {"other": {"keep": True}, "wirtelprimpf": _active_state()["wirtelprimpf"]})
    account_store.write_agent_state(foreign, {"wirtelprimpf": _active_state()["wirtelprimpf"]})
    _admit_privacy_job(job_store, job_id="target-queued", account_id=target, kind="generation")
    _admit_privacy_job(
        job_store,
        job_id="target-admitting",
        account_id=target,
        kind="generation",
        finalize=False,
    )
    _admit_privacy_job(job_store, job_id="target-delete", account_id=target, kind="delete")
    _admit_privacy_job(job_store, job_id="foreign-queued", account_id=foreign, kind="generation")

    result = delete_wirtelprimpf_account_data(account_store, job_store, target)

    assert result.account_state_deleted is True
    assert result.cancelled_job_count == 2
    assert result.retained_delete_job_count == 1
    assert result.complete is True
    assert account_store.read_agent_state(target) == {"other": {"keep": True}}
    assert "wirtelprimpf" in account_store.read_agent_state(foreign)
    remaining = {job.job_id: job for job in job_store.list_jobs()}
    assert "target-queued" not in remaining
    assert "target-admitting" not in remaining
    assert remaining["target-delete"].status == "queued"
    assert remaining["foreign-queued"].status == "queued"


def test_account_data_deletion_recovers_after_account_store_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account_store, job_store = _privacy_stores(tmp_path)
    target = account_store.resolve_or_create_account(telegram_identity_key(103))
    account_store.write_agent_state(target, {"wirtelprimpf": _active_state()["wirtelprimpf"]})
    _admit_privacy_job(job_store, job_id="target-recovery", account_id=target, kind="generation")
    original_mutate = account_store.mutate_agent_state

    def fail_mutation(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("account store unavailable")

    monkeypatch.setattr(account_store, "mutate_agent_state", fail_mutation)
    with pytest.raises(RuntimeError, match="account store unavailable"):
        delete_wirtelprimpf_account_data(account_store, job_store, target)

    assert job_store.pending_account_data_deletions() == (target,)
    monkeypatch.setattr(account_store, "mutate_agent_state", original_mutate)

    recovered = recover_wirtelprimpf_account_data_deletions(account_store, job_store)

    assert len(recovered) == 1
    assert recovered[0].complete is True
    assert "wirtelprimpf" not in account_store.read_agent_state(target)
    assert all(job.payload.get("account_id") != target for job in job_store.list_jobs())


def test_account_data_deletion_recovers_after_finalization_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account_store, job_store = _privacy_stores(tmp_path)
    target = account_store.resolve_or_create_account(telegram_identity_key(104))
    account_store.write_agent_state(
        target,
        {"wirtelprimpf": _active_state()["wirtelprimpf"]},
    )
    original_finish = job_store.finish_account_data_delete

    def fail_finish(_account_id: str) -> int:
        raise RuntimeError("job store unavailable")

    monkeypatch.setattr(job_store, "finish_account_data_delete", fail_finish)
    with pytest.raises(RuntimeError, match="job store unavailable"):
        delete_wirtelprimpf_account_data(account_store, job_store, target)

    assert "wirtelprimpf" not in account_store.read_agent_state(target)
    assert job_store.pending_account_data_deletions() == (target,)
    monkeypatch.setattr(job_store, "finish_account_data_delete", original_finish)

    recovered = recover_wirtelprimpf_account_data_deletions(account_store, job_store)

    assert len(recovered) == 1
    assert recovered[0].complete is True
    assert job_store.pending_account_data_deletions() == ()


def test_pending_account_data_deletion_blocks_only_target_admission(tmp_path: Path) -> None:
    account_store, job_store = _privacy_stores(tmp_path)
    target = account_store.resolve_or_create_account(telegram_identity_key(105))
    foreign = account_store.resolve_or_create_account(telegram_identity_key(106))
    job_store.begin_account_data_delete(target)

    blocked = job_store.try_admit(
        job_id="target-after-delete",
        idempotency_key="target-after-delete",
        capacity=20,
        payload={"account_id": target},
    )
    admitted = job_store.try_admit(
        job_id="foreign-after-delete",
        idempotency_key="foreign-after-delete",
        capacity=20,
        payload={"account_id": foreign},
    )

    assert blocked.status == "full"
    assert admitted.status == "admitted"


def test_stale_running_digest_cannot_recreate_state_after_account_deletion(
    tmp_path: Path,
) -> None:
    account_store, job_store = _privacy_stores(tmp_path)
    target = account_store.resolve_or_create_account(telegram_identity_key(107))
    account_store.write_agent_state(
        target,
        {"wirtelprimpf": _active_state()["wirtelprimpf"]},
    )
    due_at = datetime.fromisoformat("2030-08-03T12:00:00+00:00")
    digest = WirtelprimpfJob(
        job_id="running-digest",
        idempotency_key="key:running-digest",
        kind="digest",
        due_at_utc=due_at.isoformat(),
        payload={"account_id": target},
    )
    admission = job_store.try_admit(
        job_id=digest.job_id,
        idempotency_key=digest.idempotency_key,
        capacity=20,
        kind=digest.kind,
        payload=digest.payload,
    )
    assert admission.status == "admitted"
    job_store.finalize_admission(digest)
    claimed = job_store.claim_next(
        worker_id="digest-worker",
        now=due_at,
        lease_seconds=60,
    )
    assert claimed is not None

    result = delete_wirtelprimpf_account_data(account_store, job_store, target)

    assert result.pending_running_job_count == 1
    assert job_store.account_data_delete_requested(claimed.job_id) is True
    assert account_store.read_agent_state(target).get("wirtelprimpf") is None

    completed = WirtelprimpfAccountStateStore(account_store).complete_digest_day(
        target,
        date(2026, 8, 3),
    )
    job_store.complete(claimed.job_id)

    assert completed is False
    assert account_store.read_agent_state(target).get("wirtelprimpf") is None
    assert all(job.job_id != claimed.job_id for job in job_store.list_jobs())


def test_cli_status_emits_one_redacted_json_object(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    account_store, job_store = _privacy_stores(tmp_path)
    runtime = cli_module._CliRuntime(
        instance_dir=tmp_path / "WirtelprimpfBot",
        config=_enabled_config(tmp_path),
        account_store=account_store,
        job_store=job_store,
        jobs=(),
        catalog=FakeCatalog(3),
        generator_client=FakeGeneratorClient(_capabilities()),  # type: ignore[arg-type]
    )

    exit_code = cli_module.main(
        [
            "status",
            "--instances-dir",
            str(tmp_path / "instances"),
            "--instance",
            "WirtelprimpfBot",
            "--json",
        ],
        runtime_loader=lambda _instances, _instance: runtime,
    )

    output = capsys.readouterr().out
    payload = json.loads(output)
    assert exit_code == 0
    assert output.count("\n") == 1
    assert payload["command"] == "status"
    assert payload["catalog_record_count"] == 3
    assert ACCOUNT_ID not in output
    assert SECRET not in output


def test_read_only_catalog_handles_uri_characters_in_path(tmp_path: Path) -> None:
    database_path = tmp_path / "catalog ? #.sqlite3"
    connection = sqlite3.connect(database_path)
    try:
        connection.execute("CREATE TABLE generations (id TEXT PRIMARY KEY)")
        connection.execute("INSERT INTO generations (id) VALUES ('one')")
        connection.commit()
    finally:
        connection.close()

    assert cli_module._ReadOnlyCatalog(database_path).record_count() == 1


def test_cli_doctor_redacts_invalid_generator_version(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account_store, job_store = _privacy_stores(tmp_path)
    runtime = cli_module._CliRuntime(
        instance_dir=tmp_path / "WirtelprimpfBot",
        config=_enabled_config(tmp_path),
        account_store=account_store,
        job_store=job_store,
        jobs=(),
        catalog=FakeCatalog(3),
        generator_client=FakeGeneratorClient(_capabilities()),  # type: ignore[arg-type]
    )

    class InvalidVersionClient:
        def __init__(self, _config: WirtelprimpfConfig) -> None:
            pass

        def capabilities(self) -> GeneratorCapabilities:
            return replace(_capabilities(), generator_version=SECRET)

    monkeypatch.setattr(cli_module, "WirtelprimpfGeneratorClient", InvalidVersionClient)
    monkeypatch.setattr(
        WirtelprimpfConfig,
        "validate_runtime_paths",
        lambda _self: None,
    )

    exit_code = cli_module.main(
        [
            "doctor",
            "--instances-dir",
            str(tmp_path / "instances"),
            "--instance",
            "WirtelprimpfBot",
            "--json",
        ],
        runtime_loader=lambda _instances, _instance: runtime,
    )

    output = capsys.readouterr().out
    payload = json.loads(output)
    assert exit_code == 1
    assert payload["status"] == "degraded"
    assert payload["generator_version"] == "invalid"
    assert SECRET not in output


def test_cli_worker_dry_run_does_not_mutate_runtime_tree(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    account_store, job_store = _privacy_stores(tmp_path)
    target = account_store.resolve_or_create_account(telegram_identity_key(201))
    _admit_privacy_job(
        job_store,
        job_id="dry-run-generation",
        account_id=target,
        kind="generation",
    )
    runtime = cli_module._CliRuntime(
        instance_dir=tmp_path / "WirtelprimpfBot",
        config=_enabled_config(tmp_path),
        account_store=account_store,
        job_store=job_store,
        jobs=job_store.read_snapshot(),
        catalog=FakeCatalog(0),
        generator_client=FakeGeneratorClient(_capabilities()),  # type: ignore[arg-type]
    )
    before = {
        path.relative_to(tmp_path): (path.stat().st_size, path.stat().st_mtime_ns)
        for path in tmp_path.rglob("*")
        if path.is_file()
    }

    exit_code = cli_module.main(
        [
            "worker-once",
            "--instances-dir",
            str(tmp_path / "instances"),
            "--instance",
            "WirtelprimpfBot",
            "--dry-run",
            "--json",
        ],
        runtime_loader=lambda _instances, _instance: runtime,
    )

    after = {
        path.relative_to(tmp_path): (path.stat().st_size, path.stat().st_mtime_ns)
        for path in tmp_path.rglob("*")
        if path.is_file()
    }
    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert payload["generation_jobs"] == 1
    assert before == after


def test_cli_delete_drain_reports_retry_wait_as_degraded(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account_store, job_store = _privacy_stores(tmp_path)
    runtime = cli_module._CliRuntime(
        instance_dir=tmp_path / "WirtelprimpfBot",
        config=_enabled_config(tmp_path),
        account_store=account_store,
        job_store=job_store,
        jobs=(),
        catalog=FakeCatalog(0),
        generator_client=FakeGeneratorClient(_capabilities()),  # type: ignore[arg-type]
    )

    class RetryRunner:
        def __init__(self, **_kwargs: object) -> None:
            pass

        def drain_due_deletes(self) -> tuple[cli_module.WorkerCycleResult, ...]:
            return (cli_module.WorkerCycleResult("retry_wait", "delete-retry"),)

    monkeypatch.setattr(cli_module, "resolve_telegram_tokens", lambda _instance: ("token",))
    monkeypatch.setattr(cli_module, "TelegramAPI", lambda _token: object())
    monkeypatch.setattr(cli_module, "WirtelprimpfJobRunner", RetryRunner)

    exit_code = cli_module.main(
        [
            "worker-once",
            "--instances-dir",
            str(tmp_path / "instances"),
            "--instance",
            "WirtelprimpfBot",
            "--job-types",
            "delete_message",
            "--drain-due",
            "--json",
        ],
        runtime_loader=lambda _instances, _instance: runtime,
    )

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 1
    assert payload["status"] == "degraded"
    assert payload["retry_wait"] == 1


def test_cli_runtime_loader_does_not_mutate_existing_runtime_tree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instances_dir = tmp_path / "instances"
    instance_dir = instances_dir / "WirtelprimpfBot"
    accounts_dir = instance_dir / "data" / "accounts"
    accounts_dir.mkdir(parents=True)
    provider = StaticSecretProvider(b"r" * 32)
    account_store = AccountStore(accounts_dir, "WirtelprimpfBot", provider)
    runtime_dir = instance_dir / "data" / "runtime" / "wirtelprimpf"
    job_store = WirtelprimpfJobStore(
        runtime_dir,
        instance_name="WirtelprimpfBot",
        secret_provider=provider,
    )
    target = account_store.resolve_or_create_account(telegram_identity_key(301))
    _admit_privacy_job(
        job_store,
        job_id="loader-snapshot",
        account_id=target,
        kind="generation",
    )
    config_root = tmp_path / "config"
    config_root.mkdir()
    config = _enabled_config(config_root)
    monkeypatch.setattr(
        WirtelprimpfConfig,
        "from_env",
        classmethod(lambda _cls, _instance, _env: config),
    )
    monkeypatch.setattr(cli_module, "runtime_secret_provider", lambda: provider)

    before = {
        path.relative_to(tmp_path): (
            path.stat().st_size,
            path.stat().st_mtime_ns,
            path.stat().st_ctime_ns,
            path.stat().st_mode,
        )
        for path in tmp_path.rglob("*")
    }

    runtime = cli_module._load_runtime(instances_dir, "WirtelprimpfBot")

    after = {
        path.relative_to(tmp_path): (
            path.stat().st_size,
            path.stat().st_mtime_ns,
            path.stat().st_ctime_ns,
            path.stat().st_mode,
        )
        for path in tmp_path.rglob("*")
    }
    assert len(runtime.jobs) == 1
    assert before == after


def test_cli_rejects_other_instances_with_exit_code_two() -> None:
    with pytest.raises(SystemExit) as error:
        cli_module.main(["status", "--instance", "OtherBot", "--json"])

    assert error.value.code == 2


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        ["--drain-due"],
        ["--job-types", "delete_message"],
        ["--dry-run", "--drain-due"],
    ],
)
def test_cli_rejects_invalid_worker_modes_with_exit_code_two(
    arguments: list[str],
) -> None:
    with pytest.raises(SystemExit) as error:
        cli_module.main(
            [
                "worker-once",
                "--instance",
                "WirtelprimpfBot",
                *arguments,
            ]
        )

    assert error.value.code == 2
