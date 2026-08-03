from __future__ import annotations

import argparse
import json
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from TeeBotus.adapters.telegram_runtime import TelegramAPI
from TeeBotus.features.wirtelprimpf.catalog import (
    WirtelprimpfCatalog,
    snapshot_catalog_record_count,
)
from TeeBotus.features.wirtelprimpf.config import (
    WIRTELPRIMPF_INSTANCE_NAME,
    WirtelprimpfConfig,
)
from TeeBotus.features.wirtelprimpf.generator_client import WirtelprimpfGeneratorClient
from TeeBotus.features.wirtelprimpf.models import JOB_ACTIVE_STATUSES, WirtelprimpfJob
from TeeBotus.features.wirtelprimpf.state import (
    WirtelprimpfAccountStateStore,
    WirtelprimpfJobStore,
)
from TeeBotus.features.wirtelprimpf.status import (
    build_wirtelprimpf_status,
    summarize_generator_capabilities,
)
from TeeBotus.features.wirtelprimpf.worker import (
    WirtelprimpfJobRunner,
    WorkerCycleResult,
)
from TeeBotus.runtime.accounts import (
    AccountStore,
    InstanceSecretProvider,
    runtime_secret_provider,
)
from TeeBotus.runtime.config import resolve_telegram_tokens
from TeeBotus.runtime.dotenv import load_project_dotenv_for_instances


@dataclass(frozen=True, slots=True)
class _SnapshotJobStore:
    jobs: tuple[WirtelprimpfJob, ...]

    def list_jobs(self) -> tuple[WirtelprimpfJob, ...]:
        return self.jobs

    def read_snapshot(self) -> tuple[WirtelprimpfJob, ...]:
        return self.jobs


@dataclass(frozen=True, slots=True)
class _ReadOnlyCatalog:
    database_path: Path

    def snapshot_record_count(self) -> int:
        return snapshot_catalog_record_count(self.database_path)

    def record_count(self) -> int:
        return self.snapshot_record_count()


@dataclass(frozen=True, slots=True)
class _ReadOnlySecretProvider:
    source: InstanceSecretProvider

    def get_secret(self, instance_name: str, purpose: str) -> bytes:
        return self.source.get_secret(instance_name, purpose)


@dataclass(frozen=True, slots=True)
class _CliRuntime:
    instance_dir: Path
    config: WirtelprimpfConfig
    account_store: AccountStore
    job_store: WirtelprimpfJobStore
    jobs: tuple[WirtelprimpfJob, ...]
    catalog: WirtelprimpfCatalog | _ReadOnlyCatalog
    generator_client: WirtelprimpfGeneratorClient


RuntimeLoader = Callable[[Path, str], _CliRuntime]


def main(
    argv: list[str] | None = None,
    *,
    runtime_loader: RuntimeLoader | None = None,
) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.instance != WIRTELPRIMPF_INSTANCE_NAME:
        parser.error(f"only {WIRTELPRIMPF_INSTANCE_NAME} is supported")
    _validate_args(parser, args)
    loader = runtime_loader or _load_runtime
    with _dotenv_defaults_for_instances_dir(args.instances_dir):
        try:
            runtime = loader(Path(args.instances_dir), args.instance)
            payload, healthy = _dispatch(args, runtime)
        except Exception as exc:  # noqa: BLE001 - CLI emits only redacted failure classes.
            payload = {
                "command": str(args.command or "unknown"),
                "status": "degraded",
                "error_class": type(exc).__name__,
            }
            healthy = False
    _emit(payload, json_output=bool(args.json))
    return 0 if healthy else 1


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Wirtelprimpf health and recovery tools.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    def common(command: str, help_text: str) -> argparse.ArgumentParser:
        child = subparsers.add_parser(command, help=help_text)
        child.add_argument("--instances-dir", default="instances")
        child.add_argument("--instance", required=True)
        child.add_argument("--json", action="store_true")
        return child

    common("status", "Render read-only aggregate status.")
    common("doctor", "Run bounded live configuration and contract checks.")
    rebuild = common("catalog-rebuild", "Scan or rebuild the media catalog.")
    mode = rebuild.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    worker = common("worker-once", "Inspect jobs or drain due delete jobs.")
    worker.add_argument("--dry-run", action="store_true")
    worker.add_argument("--job-types", choices=("delete_message",))
    worker.add_argument("--drain-due", action="store_true")
    return parser


def _validate_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.command != "worker-once":
        return
    dry_run = bool(args.dry_run)
    delete_drain = args.job_types == "delete_message" and bool(args.drain_due)
    if dry_run == delete_drain or (dry_run and (args.job_types or args.drain_due)):
        parser.error(
            "worker-once requires either --dry-run or "
            "--job-types delete_message --drain-due"
        )


def _dispatch(args: argparse.Namespace, runtime: _CliRuntime) -> tuple[dict[str, Any], bool]:
    if args.command == "status":
        worker_lock = (
            runtime.job_store.runtime_dir / "workers" / "slot-1" / "worker.lock"
        )
        status = build_wirtelprimpf_status(
            runtime.config,
            account_store=runtime.account_store,
            job_store=_SnapshotJobStore(runtime.jobs),  # type: ignore[arg-type]
            catalog=runtime.catalog,  # type: ignore[arg-type]
            generator_client=runtime.generator_client,
            worker_lock_path=worker_lock,
        )
        return {"command": "status", **status.to_mapping()}, not status.degraded
    if args.command == "doctor":
        runtime.config.validate_runtime_paths()
        client = WirtelprimpfGeneratorClient(
            replace(
                runtime.config,
                generator_timeout_seconds=min(
                    runtime.config.generator_timeout_seconds,
                    30,
                ),
            )
        )
        capabilities = client.capabilities()
        contract_schema, generator_version, generator_status, healthy = (
            summarize_generator_capabilities(capabilities)
        )
        source_inspector = getattr(runtime.catalog, "inspect_source", None)
        catalog_source = source_inspector() if callable(source_inspector) else None
        catalog_healthy = catalog_source is None or (
            catalog_source.invalid == 0 and catalog_source.skipped == 0
        )
        return {
            "command": "doctor",
            "status": "healthy" if healthy and catalog_healthy else "degraded",
            "contract_schema": contract_schema,
            "generator_version": generator_version,
            "generator_status": generator_status,
            "catalog_record_count": runtime.catalog.record_count(),
            "manifest_record_count": (
                runtime.catalog.record_count()
                if catalog_source is None
                else catalog_source.indexed
            ),
        }, healthy and catalog_healthy
    if args.command == "catalog-rebuild":
        archive_path = runtime.config.validate_runtime_paths()
        assert archive_path is not None
        if args.dry_run:
            with TemporaryDirectory(prefix="teebotus-wirtelprimpf-catalog-") as directory:
                result = WirtelprimpfCatalog(
                    archive_path,
                    Path(directory) / "catalog.sqlite3",
                ).rebuild()
            mode = "dry_run"
        else:
            result = WirtelprimpfCatalog(
                archive_path,
                runtime.job_store.runtime_dir / "catalog.sqlite3",
            ).rebuild()
            mode = "applied"
        return {
            "command": "catalog-rebuild",
            "status": mode,
            "indexed": result.indexed,
            "invalid": result.invalid,
            "skipped": result.skipped,
        }, result.invalid == 0 and result.skipped == 0
    if args.command == "worker-once":
        if args.dry_run:
            return _worker_dry_run(runtime.jobs), True
        if args.job_types != "delete_message" or not args.drain_due:
            raise ValueError("non-dry worker-once requires delete_message --drain-due")
        return _drain_due_deletes(runtime)
    raise ValueError("unsupported command")


def _worker_dry_run(jobs: tuple[WirtelprimpfJob, ...]) -> dict[str, Any]:
    active = tuple(job for job in jobs if job.status in JOB_ACTIVE_STATUSES)
    now = datetime.now(timezone.utc)
    due_deletes = sum(
        job.kind == "delete"
        and job.status in {"queued", "retry_wait"}
        and job.due_at_utc is not None
        and datetime.fromisoformat(job.due_at_utc.replace("Z", "+00:00")) <= now
        and (
            job.available_at_utc is None
            or datetime.fromisoformat(
                job.available_at_utc.replace("Z", "+00:00")
            )
            <= now
        )
        for job in active
    )
    return {
        "command": "worker-once",
        "status": "dry_run",
        "generation_jobs": sum(job.kind == "generation" for job in active),
        "digest_jobs": sum(job.kind == "digest" for job in active),
        "story_export_jobs": sum(job.kind == "story_export" for job in active),
        "delete_jobs": sum(job.kind == "delete" for job in active),
        "due_delete_jobs": due_deletes,
    }


def _drain_due_deletes(runtime: _CliRuntime) -> tuple[dict[str, Any], bool]:
    tokens = resolve_telegram_tokens(WIRTELPRIMPF_INSTANCE_NAME)
    if not tokens:
        raise ValueError("Telegram slots are unavailable")
    account_state = WirtelprimpfAccountStateStore(runtime.account_store)
    results: list[WorkerCycleResult] = []
    for slot, token in enumerate(tokens, start=1):
        runner = WirtelprimpfJobRunner(
            job_store=runtime.job_store,
            generator_client=runtime.generator_client,
            slot=slot,
            telegram_api=TelegramAPI(token),
            account_state=account_state,
            config=runtime.config,
        )
        results.extend(runner.drain_due_deletes())
    failed = sum(result.status == "failed" for result in results)
    retry_wait = sum(result.status == "retry_wait" for result in results)
    unhealthy = failed + retry_wait
    return {
        "command": "worker-once",
        "status": "drained" if unhealthy == 0 else "degraded",
        "processed": len(results),
        "failed": failed,
        "retry_wait": retry_wait,
    }, unhealthy == 0


def _load_runtime(instances_dir: Path, instance_name: str) -> _CliRuntime:
    instance_dir = instances_dir.expanduser().absolute() / instance_name
    accounts_dir = instance_dir / "data" / "accounts"
    runtime_dir = instance_dir / "data" / "runtime" / "wirtelprimpf"
    if not instance_dir.is_dir() or not accounts_dir.is_dir() or not runtime_dir.is_dir():
        raise FileNotFoundError("Wirtelprimpf runtime is unavailable")
    config = WirtelprimpfConfig.from_env(instance_name, os.environ)
    if not config.enabled:
        raise ValueError("Wirtelprimpf is disabled")
    provider = _ReadOnlySecretProvider(runtime_secret_provider())
    account_store = AccountStore(
        accounts_dir,
        instance_name,
        provider,
        create_dirs=False,
    )
    job_store = WirtelprimpfJobStore(
        runtime_dir,
        instance_name=instance_name,
        secret_provider=provider,
        prepare_runtime_dir=False,
    )
    return _CliRuntime(
        instance_dir=instance_dir,
        config=config,
        account_store=account_store,
        job_store=job_store,
        jobs=job_store.read_snapshot(),
        catalog=_ReadOnlyCatalog(runtime_dir / "catalog.sqlite3"),
        generator_client=WirtelprimpfGeneratorClient(config),
    )


def _emit(payload: dict[str, Any], *, json_output: bool) -> None:
    if json_output:
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return
    print("\n".join(f"{key}={value}" for key, value in payload.items()))


@contextmanager
def _dotenv_defaults_for_instances_dir(instances_dir: str | Path) -> Iterator[None]:
    result = load_project_dotenv_for_instances(instances_dir)
    try:
        yield
    finally:
        for key in result.loaded_keys:
            os.environ.pop(key, None)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
