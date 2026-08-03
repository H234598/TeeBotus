from __future__ import annotations

import os
import re
import stat
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

try:
    import fcntl
except ImportError:  # pragma: no cover - TeeBotus production targets Linux.
    fcntl = None  # type: ignore[assignment]

from TeeBotus.features.base import FeatureAccountExport
from TeeBotus.features.wirtelprimpf.catalog import WirtelprimpfCatalog
from TeeBotus.features.wirtelprimpf.config import WirtelprimpfConfig
from TeeBotus.features.wirtelprimpf.generator_client import WirtelprimpfGeneratorClient
from TeeBotus.features.wirtelprimpf.models import (
    GENERATOR_CATS,
    GENERATOR_OPERATIONS,
    GENERATOR_SCHEMA_VERSION,
    GeneratorCapabilities,
    JOB_ACTIVE_STATUSES,
    WirtelprimpfAccountState,
    WirtelprimpfJob,
)
from TeeBotus.features.wirtelprimpf.scheduling import (
    DigestSubscription,
    next_subscription_run,
    parse_local_time,
)
from TeeBotus.features.wirtelprimpf.state import (
    WIRTELPRIMPF_STATE_KEY,
    WirtelprimpfJobStore,
)
from TeeBotus.runtime.accounts import AccountStore


_SAFE_STATUS_VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:+-]{0,127}")
_SAFE_GENERATOR_VERSION = re.compile(
    r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
    r"(?:-[0-9A-Za-z.-]{1,32})?(?:\+[0-9A-Za-z.-]{1,32})?"
)


@dataclass(frozen=True, slots=True)
class WirtelprimpfStatus:
    enabled: bool
    contract_schema: str
    generator_version: str
    generator_status: str
    repo_status: str
    lock_status: str
    queue_depth: int
    pending_generation_jobs: int
    pending_digest_jobs: int
    pending_delete_jobs: int
    active_subscription_count: int
    catalog_record_count: int
    last_success_at_utc: str | None
    last_error_class: str | None
    next_scheduler_tick_at_utc: str | None
    degraded: bool = False

    def to_mapping(self) -> dict[str, object]:
        return asdict(self)

    def render(self) -> str:
        values = self.to_mapping()
        return "\n".join(
            f"{key}={_render_value(value)}"
            for key, value in values.items()
        )


def build_wirtelprimpf_account_export(
    account_store: AccountStore,
    account_id: str,
) -> FeatureAccountExport:
    raw = account_store.read_agent_state(account_id).get(WIRTELPRIMPF_STATE_KEY)
    if not isinstance(raw, Mapping):
        data: dict[str, Any] = {
            "stored": False,
            "deletion_scope": _deletion_scope(),
        }
        return FeatureAccountExport(
            section_name="wirtelprimpf",
            data=data,
            owned_agent_state_keys=(WIRTELPRIMPF_STATE_KEY,),
        )
    try:
        state = WirtelprimpfAccountState.from_mapping(raw)
    except Exception:  # noqa: BLE001 - malformed state must not leak through export.
        data = {
            "stored": True,
            "status": "unavailable",
            "deletion_scope": _deletion_scope(),
        }
    else:
        story_counts: dict[str, int] = {}
        reservations = state.story_quota.get("reservations")
        if isinstance(reservations, list):
            for reservation in reservations:
                if not isinstance(reservation, Mapping):
                    continue
                status = reservation.get("status")
                if status in {
                    "reserved",
                    "provider_started",
                    "released",
                    "indeterminate_started",
                }:
                    checked_status = str(status)
                    story_counts[checked_status] = story_counts.get(checked_status, 0) + 1
        starts = state.secret_agent.get("provider_starts")
        data = {
            "stored": True,
            "timezone": state.timezone,
            "subscription": {
                "enabled": state.subscription["enabled"],
                "local_time": state.subscription["local_time"],
                "last_completed_local_date": state.subscription[
                    "last_completed_local_date"
                ],
                "paused_reason": state.subscription["paused_reason"],
            },
            "quota_metadata": {
                "story_status_counts": story_counts,
                "private_agent_provider_start_count": (
                    len(starts) if isinstance(starts, list) else 0
                ),
                "private_agent_last_provider_started_local_date": state.secret_agent[
                    "last_provider_started_local_date"
                ],
                "private_agent_last_provider_started_timezone": state.secret_agent[
                    "last_provider_started_timezone"
                ],
                "private_agent_last_provider_started_at_utc": state.secret_agent[
                    "last_provider_started_at_utc"
                ],
            },
            "deletion_scope": _deletion_scope(),
        }
    return FeatureAccountExport(
        section_name="wirtelprimpf",
        data=data,
        owned_agent_state_keys=(WIRTELPRIMPF_STATE_KEY,),
    )


def build_wirtelprimpf_status(
    config: WirtelprimpfConfig,
    *,
    account_store: AccountStore,
    job_store: WirtelprimpfJobStore,
    catalog: WirtelprimpfCatalog,
    generator_client: WirtelprimpfGeneratorClient,
    worker_lock_path: Path | None = None,
    now: datetime | None = None,
) -> WirtelprimpfStatus:
    if not config.enabled:
        return WirtelprimpfStatus(
            enabled=False,
            contract_schema="disabled",
            generator_version="disabled",
            generator_status="disabled",
            repo_status="disabled",
            lock_status="disabled",
            queue_depth=0,
            pending_generation_jobs=0,
            pending_digest_jobs=0,
            pending_delete_jobs=0,
            active_subscription_count=0,
            catalog_record_count=0,
            last_success_at_utc=None,
            last_error_class=None,
            next_scheduler_tick_at_utc=None,
        )

    degraded = False
    repo_status = _repo_status(config.repo_path)
    generator_paths_ready = _generator_paths_ready(config)
    if repo_status != "ready" or not generator_paths_ready:
        degraded = True

    contract_schema = "unavailable"
    generator_version = "unavailable"
    generator_status = "missing" if not generator_paths_ready else "unavailable"
    if generator_paths_ready and repo_status == "ready":
        try:
            peek_capabilities = getattr(generator_client, "peek_capabilities")
            capabilities = peek_capabilities()
        except Exception:  # noqa: BLE001 - health checks must degrade, not expose provider details.
            degraded = True
        else:
            if capabilities is None:
                contract_schema = "unknown"
                generator_version = "unknown"
                generator_status = "unknown"
                degraded = True
            else:
                (
                    contract_schema,
                    generator_version,
                    generator_status,
                    compatible,
                ) = summarize_generator_capabilities(capabilities)
                if not compatible:
                    degraded = True

    try:
        jobs = job_store.read_snapshot()
    except Exception:  # noqa: BLE001 - encrypted-store damage remains a redacted health state.
        jobs = ()
        degraded = True
    job_counts = _job_counts(jobs)

    try:
        (
            active_subscription_count,
            next_scheduler_tick_at_utc,
            subscription_degraded,
        ) = _subscription_status(
            account_store,
            now or datetime.now(timezone.utc),
        )
        degraded = degraded or subscription_degraded
    except Exception:  # noqa: BLE001 - one unreadable account must not break status.
        active_subscription_count = 0
        next_scheduler_tick_at_utc = None
        degraded = True

    try:
        catalog_record_count = catalog.snapshot_record_count()
        if (
            isinstance(catalog_record_count, bool)
            or not isinstance(catalog_record_count, int)
            or catalog_record_count < 0
        ):
            raise ValueError("invalid catalog count")
    except Exception:  # noqa: BLE001 - catalog is rebuildable; expose only degradation.
        catalog_record_count = 0
        degraded = True

    lock_status = _lock_status(worker_lock_path)
    if lock_status == "unavailable":
        degraded = True

    return WirtelprimpfStatus(
        enabled=True,
        contract_schema=contract_schema,
        generator_version=generator_version,
        generator_status=generator_status,
        repo_status=repo_status,
        lock_status=lock_status,
        queue_depth=job_counts["queue_depth"],
        pending_generation_jobs=job_counts["pending_generation_jobs"],
        pending_digest_jobs=job_counts["pending_digest_jobs"],
        pending_delete_jobs=job_counts["pending_delete_jobs"],
        active_subscription_count=active_subscription_count,
        catalog_record_count=catalog_record_count,
        last_success_at_utc=job_counts["last_success_at_utc"],
        last_error_class=job_counts["last_error_class"],
        next_scheduler_tick_at_utc=next_scheduler_tick_at_utc,
        degraded=degraded,
    )


def _repo_status(path: Path | None) -> str:
    if path is None:
        return "missing"
    try:
        return "ready" if path.is_dir() else "missing"
    except OSError:
        return "unavailable"


def summarize_generator_capabilities(
    capabilities: GeneratorCapabilities,
) -> tuple[str, str, str, bool]:
    safe_version = (
        capabilities.generator_version
        if len(capabilities.generator_version) <= 64
        and _SAFE_GENERATOR_VERSION.fullmatch(capabilities.generator_version)
        else None
    )
    compatible = (
        GENERATOR_SCHEMA_VERSION in capabilities.contract_schema_versions
        and GENERATOR_OPERATIONS.issubset(capabilities.operations)
        and GENERATOR_CATS.issubset(capabilities.cats)
        and GENERATOR_SCHEMA_VERSION in capabilities.metadata_schema_versions
        and safe_version is not None
    )
    return (
        str(GENERATOR_SCHEMA_VERSION) if compatible else "incompatible",
        safe_version or "invalid",
        "ready" if compatible else "incompatible",
        compatible,
    )


def _generator_paths_ready(config: WirtelprimpfConfig) -> bool:
    paths = (
        config.generator_python,
        config.generator_script,
        config.generator_env_file,
    )
    try:
        return all(path is not None and path.is_file() for path in paths)
    except OSError:
        return False


def _subscription_status(
    account_store: AccountStore,
    now: datetime,
) -> tuple[int, str | None, bool]:
    active = 0
    next_runs: list[datetime] = []
    degraded = False
    for account_id in account_store.list_account_ids():
        try:
            raw = account_store.read_agent_state(account_id).get(WIRTELPRIMPF_STATE_KEY)
            if not isinstance(raw, Mapping):
                continue
            state = WirtelprimpfAccountState.from_mapping(raw)
            subscription = _digest_subscription(state)
            if subscription.enabled and subscription.paused_reason is None:
                active += 1
                next_runs.append(next_subscription_run(subscription, now))
        except Exception:  # noqa: BLE001 - skip one damaged account, retain aggregate health.
            degraded = True
    next_run = min(next_runs, default=None)
    return (
        active,
        None if next_run is None else next_run.isoformat(),
        degraded,
    )


def _digest_subscription(state: WirtelprimpfAccountState) -> DigestSubscription:
    completed_raw = state.subscription.get("last_completed_local_date")
    return DigestSubscription(
        enabled=bool(state.subscription["enabled"]),
        local_time=parse_local_time(str(state.subscription["local_time"])),
        timezone_name=state.timezone,
        last_completed_local_date=(
            None
            if completed_raw is None
            else datetime.fromisoformat(str(completed_raw)).date()
        ),
        paused_reason=(
            None
            if state.subscription.get("paused_reason") is None
            else str(state.subscription["paused_reason"])
        ),
        version=int(state.subscription["version"]),
    )


def _job_counts(jobs: tuple[WirtelprimpfJob, ...]) -> dict[str, Any]:
    active = tuple(job for job in jobs if job.status in JOB_ACTIVE_STATUSES)
    completed = tuple(job for job in jobs if job.status == "completed")
    with_error = tuple(job for job in jobs if job.last_error is not None)
    latest_success = max(completed, key=_job_event_time, default=None)
    latest_error = max(with_error, key=_job_event_time, default=None)
    error_class = None
    if latest_error is not None and latest_error.last_error is not None:
        error_class = _safe_status_value(latest_error.last_error.kind)
    return {
        "queue_depth": len(active),
        "pending_generation_jobs": sum(job.kind == "generation" for job in active),
        "pending_digest_jobs": sum(job.kind == "digest" for job in active),
        "pending_delete_jobs": sum(job.kind == "delete" for job in active),
        "last_success_at_utc": None
        if latest_success is None
        else _job_event_time(latest_success),
        "last_error_class": error_class,
    }


def _job_event_time(job: WirtelprimpfJob) -> str:
    if job.history:
        return job.history[-1].at_utc
    return job.created_at_utc


def _lock_status(raw_path: object) -> str:
    if fcntl is None:
        return "unavailable"
    if not isinstance(raw_path, (str, os.PathLike)):
        return "unavailable"
    path = Path(raw_path)
    if not path.exists():
        return "free"
    descriptor: int | None = None
    locked = False
    try:
        descriptor = os.open(
            path,
            os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
        )
        file_stat = os.fstat(descriptor)
        if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_nlink != 1:
            return "unavailable"
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        locked = True
        return "free"
    except BlockingIOError:
        return "held"
    except OSError:
        return "unavailable"
    finally:
        if descriptor is not None:
            if locked:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)


def _safe_status_value(value: object) -> str | None:
    candidate = str(value or "")
    return candidate if _SAFE_STATUS_VALUE.fullmatch(candidate) else None


def _render_value(value: object) -> str:
    if value is None:
        return "none"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _deletion_scope() -> dict[str, str]:
    return {
        "account_substate": "deleted after explicit confirmation",
        "queued_jobs": "cancelled",
        "telegram_messages": "not retroactively deleted except scheduled secret-agent deletion",
        "shared_repository_media": "not deleted",
    }
