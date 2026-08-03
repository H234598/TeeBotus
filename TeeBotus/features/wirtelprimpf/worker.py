from __future__ import annotations

import logging
import os
import stat
import threading
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

try:
    import fcntl
except ImportError:  # pragma: no cover - TeeBotus production targets Linux.
    fcntl = None  # type: ignore[assignment]

from TeeBotus.features.wirtelprimpf.generator_client import (
    GeneratorClientError,
    GeneratorContractError,
)
from TeeBotus.features.wirtelprimpf.config import WirtelprimpfConfig
from TeeBotus.features.wirtelprimpf.media import story_delivery_actions
from TeeBotus.features.wirtelprimpf.models import (
    GeneratorRequest,
    GeneratorResult,
    JobCheckpoint,
    JobError,
    WirtelprimpfJob,
    WorkerCycleResult,
)
from TeeBotus.features.wirtelprimpf.state import WirtelprimpfJobStore
from TeeBotus.features.wirtelprimpf.quota import StoryQuotaService
from TeeBotus.adapters.telegram import send_telegram_actions
from TeeBotus.runtime.accounts import AccountStoreError
from TeeBotus.runtime.message_tracking import SentMessageRef


LOGGER = logging.getLogger("TeeBotus.wirtelprimpf.worker")
_MAX_TICK_SECONDS = 15.0


class WirtelprimpfWorkerLockError(RuntimeError):
    """Raised when another process owns this instance/slot worker."""


class GeneratorClientLike(Protocol):
    def recover(self, request: GeneratorRequest, job_dir: Path) -> GeneratorResult | None: ...

    def run(self, request: GeneratorRequest, job_dir: Path) -> GeneratorResult: ...


class CatalogLike(Protocol):
    def upsert_metadata(self, metadata_path: Path) -> object: ...

    def rebuild(self) -> object: ...


DeliveryHandler = Callable[[WirtelprimpfJob, GeneratorResult], None]


class WirtelprimpfJobRunner:
    """Single daemon worker with restart-safe leases and result checkpoints."""

    def __init__(
        self,
        *,
        job_store: WirtelprimpfJobStore,
        generator_client: GeneratorClientLike,
        slot: int,
        worker_id: str | None = None,
        lease_seconds: int = 120,
        tick_seconds: float = _MAX_TICK_SECONDS,
        delivery_handler: DeliveryHandler | None = None,
        catalog: CatalogLike | None = None,
        telegram_api: Any | None = None,
        message_tracker: Any | None = None,
        quota: StoryQuotaService | None = None,
        config: WirtelprimpfConfig | None = None,
    ) -> None:
        if isinstance(slot, bool) or not isinstance(slot, int) or slot < 0:
            raise ValueError("Wirtelprimpf worker slot must be a non-negative integer")
        if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int) or lease_seconds < 1:
            raise ValueError("Wirtelprimpf worker lease_seconds must be a positive integer")
        if isinstance(tick_seconds, bool) or not isinstance(tick_seconds, (int, float)) or tick_seconds <= 0:
            raise ValueError("Wirtelprimpf worker tick_seconds must be positive")
        self.job_store = job_store
        self.generator_client = generator_client
        self.slot = slot
        self.worker_id = worker_id or f"worker-{slot}-{os.getpid()}-{uuid4().hex}"
        self.lease_seconds = lease_seconds
        self.tick_seconds = min(float(tick_seconds), _MAX_TICK_SECONDS)
        self.delivery_handler = delivery_handler
        self.catalog = catalog
        self.telegram_api = telegram_api
        self.message_tracker = message_tracker
        self.quota = quota
        self.config = config or WirtelprimpfConfig()
        self.worker_dir = self.job_store.runtime_dir / "workers" / f"slot-{slot}"
        self.worker_lock_path = self.worker_dir / "worker.lock"
        self._condition = threading.Condition()
        self._stop_event = threading.Event()
        self._lifecycle_lock = threading.RLock()
        self._worker_thread: threading.Thread | None = None
        self._worker_lock_handle: Any | None = None
        self._catalog_rebuild_pending = False

    @property
    def worker_thread(self) -> threading.Thread | None:
        return self._worker_thread

    @property
    def is_running(self) -> bool:
        thread = self._worker_thread
        return thread is not None and thread.is_alive()

    def start(self) -> None:
        with self._lifecycle_lock:
            if self.is_running:
                return
            self._acquire_worker_lock()
            self._stop_event.clear()
            thread = threading.Thread(
                target=self._run_loop,
                name=f"wirtelprimpf-worker-{self.job_store.instance_name}-{self.slot}",
                daemon=True,
            )
            self._worker_thread = thread
            try:
                thread.start()
            except BaseException:
                self._worker_thread = None
                self._release_worker_lock()
                raise

    def stop(self, timeout_seconds: float = 10.0) -> None:
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) or timeout_seconds < 0:
            raise ValueError("Wirtelprimpf worker stop timeout must be non-negative")
        self._stop_event.set()
        with self._condition:
            self._condition.notify_all()
        self._cancel_generator()
        thread = self._worker_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=float(timeout_seconds))
        if thread is None or not thread.is_alive():
            with self._lifecycle_lock:
                self._worker_thread = None
                self._release_worker_lock()

    def wake(self) -> None:
        with self._condition:
            self._condition.notify_all()

    def run_once(self, now: datetime | None = None) -> WorkerCycleResult:
        cycle_now = _aware_utc(now or datetime.now(timezone.utc))
        self._rebuild_catalog_if_pending()
        recovered = self.job_store.recover_expired_leases(cycle_now)
        job = self.job_store.claim_next(
            worker_id=self.worker_id,
            now=cycle_now,
            lease_seconds=self.lease_seconds,
        )
        if job is None:
            return WorkerCycleResult(status="idle", recovered_job_ids=recovered)
        try:
            request = _required_request(job)
            result = self.generator_client.recover(request, Path(job.job_dir))
            if result is None:
                if not self._provider_start_allowed(job, cycle_now):
                    self.job_store.fail_or_retry(
                        job.job_id,
                        JobError(
                            kind="QuotaReservationMissing",
                            message="story quota reservation is unavailable",
                            retryable=False,
                        ),
                        cycle_now,
                    )
                    return WorkerCycleResult(
                        status="failed",
                        job_id=job.job_id,
                        recovered_job_ids=recovered,
                    )
                result = self.generator_client.run(request, Path(job.job_dir))
            self._finalize_quota(job, result.provider_request_started, cycle_now)
            if not result.is_deliverable:
                self.job_store.fail_or_retry(
                    job.job_id,
                    JobError(
                        kind="GeneratorResultFailure",
                        message=f"generator returned {result.status}",
                        retryable=False,
                    ),
                    cycle_now,
                )
                return WorkerCycleResult(
                    status="failed",
                    job_id=job.job_id,
                    recovered_job_ids=recovered,
                )

            checkpoint_data = _checkpoint_data(job, result)
            self._checkpoint(job.job_id, "result_validated", checkpoint_data, cycle_now)
            if self.catalog is not None and not checkpoint_data.get("catalog_upserted", False):
                try:
                    self.catalog.upsert_metadata(_metadata_path_for_result(result))
                except Exception as exc:  # noqa: BLE001 - catalog is rebuildable; delivery must continue.
                    LOGGER.error(
                        "Wirtelprimpf catalog update failed error_type=%s",
                        type(exc).__name__,
                    )
                    self._catalog_rebuild_pending = True
                    checkpoint_data["health_warnings"] = ["catalog_update_failed"]
                    checkpoint_data["catalog_rebuild_required"] = True
                else:
                    checkpoint_data["catalog_upserted"] = True
                self._checkpoint(job.job_id, "catalog_processed", checkpoint_data, cycle_now)
            if self.delivery_handler is not None:
                self.delivery_handler(job, result)
                self.job_store.complete(job.job_id)
                return WorkerCycleResult(
                    status="completed",
                    job_id=job.job_id,
                    recovered_job_ids=recovered,
                )
            if self.telegram_api is None:
                return WorkerCycleResult(
                    status="delivering",
                    job_id=job.job_id,
                    recovered_job_ids=recovered,
                )

            actions = story_delivery_actions(_required_payload_text(job, "chat_id"), result, self.config)
            delivery = checkpoint_data.setdefault(
                "delivery",
                {"sent_indices": [], "message_ids": {}},
            )
            if not isinstance(delivery, dict):
                raise GeneratorContractError("job delivery checkpoint is invalid")
            raw_sent = delivery.setdefault("sent_indices", [])
            raw_ids = delivery.setdefault("message_ids", {})
            if not isinstance(raw_sent, list) or not isinstance(raw_ids, dict):
                raise GeneratorContractError("job delivery checkpoint is invalid")
            sent_indices = {int(index) for index in raw_sent}
            for index, action in enumerate(actions):
                if index in sent_indices:
                    continue
                refs = send_telegram_actions(self.telegram_api, [action])
                sent_indices.add(index)
                delivery["sent_indices"] = sorted(sent_indices)
                if refs and refs[0] is not None:
                    raw_ids[str(index)] = str(refs[0])
                    self._record_message(job, str(refs[0]), track=bool(getattr(action, "track", True)))
                self._checkpoint(job.job_id, f"delivery_{index}", checkpoint_data, cycle_now)
            self.job_store.complete(job.job_id)
            return WorkerCycleResult(
                status="completed",
                job_id=job.job_id,
                recovered_job_ids=recovered,
            )
        except GeneratorContractError:
            self._finalize_quota(job, None, cycle_now)
            self.job_store.fail_or_retry(
                job.job_id,
                JobError(
                    kind="GeneratorContractError",
                    message="generator result contract rejected",
                    retryable=False,
                ),
                cycle_now,
            )
        except GeneratorClientError as exc:
            self._finalize_quota(job, None, cycle_now)
            self.job_store.fail_or_retry(
                job.job_id,
                JobError(
                    kind=type(exc).__name__,
                    message="generator attempt failed",
                    retryable=True,
                ),
                cycle_now,
            )
        except Exception as exc:  # noqa: BLE001 - persist a safe retry state; worker loop must survive.
            LOGGER.error(
                "Wirtelprimpf job failed job_id=%s error_type=%s",
                job.job_id,
                type(exc).__name__,
            )
            self._finalize_quota(job, None, cycle_now)
            self.job_store.fail_or_retry(
                job.job_id,
                JobError(kind="WorkerError", message="worker attempt failed", retryable=True),
                cycle_now,
            )
        failed = self.job_store.get(job.job_id)
        if failed.status == "retry_wait":
            return WorkerCycleResult(status="retry_wait", job_id=job.job_id, recovered_job_ids=recovered)
        return WorkerCycleResult(status="failed", job_id=job.job_id, recovered_job_ids=recovered)

    def _finalize_quota(
        self,
        job: WirtelprimpfJob,
        provider_request_started: bool | None,
        now: datetime,
    ) -> None:
        if self.quota is None:
            return
        account_id = job.payload.get("account_id")
        reservation_id = job.payload.get("quota_reservation_id")
        if not isinstance(account_id, str) or not account_id or not isinstance(reservation_id, str) or not reservation_id:
            return
        self.quota.finalize(
            account_id,
            reservation_id,
            provider_request_started=provider_request_started,
            now=now,
        )

    def _provider_start_allowed(self, job: WirtelprimpfJob, now: datetime) -> bool:
        if self.quota is None:
            return True
        account_id = job.payload.get("account_id")
        reservation_id = job.payload.get("quota_reservation_id")
        if not isinstance(account_id, str) or not account_id or not isinstance(reservation_id, str) or not reservation_id:
            return False
        return self.quota.is_reserved(
            account_id,
            reservation_id,
            idempotency_key=job.idempotency_key,
            now=now,
        )

    def _checkpoint(
        self,
        job_id: str,
        stage: str,
        data: dict[str, Any],
        now: datetime,
    ) -> None:
        self.job_store.checkpoint(
            job_id,
            JobCheckpoint(stage=stage, data=data, updated_at_utc=now.isoformat()),
        )

    def _record_message(self, job: WirtelprimpfJob, message_ref: str, *, track: bool) -> None:
        if self.message_tracker is None or not track:
            return
        try:
            self.message_tracker.record(
                SentMessageRef(
                    channel="telegram",
                    instance_name=self.job_store.instance_name,
                    account_id=_required_payload_text(job, "account_id"),
                    chat_id=_required_payload_text(job, "chat_id"),
                    message_ref=message_ref,
                    ref_kind="telegram_message_id",
                )
            )
        except Exception as exc:  # noqa: BLE001 - delivery checkpoint remains authoritative.
            LOGGER.error(
                "Wirtelprimpf message tracking failed job_id=%s error_type=%s",
                job.job_id,
                type(exc).__name__,
            )

    def _run_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                try:
                    result = self.run_once()
                except Exception as exc:  # noqa: BLE001 - keep daemon alive after persistence/provider faults.
                    LOGGER.error("Wirtelprimpf worker cycle failed error_type=%s", type(exc).__name__)
                    result = WorkerCycleResult(status="idle")
                if self._stop_event.is_set():
                    break
                if result.status != "idle" and not self._catalog_rebuild_pending:
                    continue
                with self._condition:
                    self._condition.wait_for(self._stop_event.is_set, timeout=self.tick_seconds)
        finally:
            with self._lifecycle_lock:
                self._release_worker_lock()

    def _acquire_worker_lock(self) -> None:
        _ensure_private_worker_directory(self.worker_dir)
        if fcntl is None:
            raise WirtelprimpfWorkerLockError("Wirtelprimpf worker requires flock support")
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            descriptor = os.open(self.worker_lock_path, flags, 0o600)
        except OSError as exc:
            raise WirtelprimpfWorkerLockError(
                f"could not open Wirtelprimpf worker lock: {self.worker_lock_path}"
            ) from exc
        try:
            handle = os.fdopen(descriptor, "a+b")
        except BaseException:
            os.close(descriptor)
            raise
        try:
            file_stat = os.fstat(handle.fileno())
            if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_nlink != 1:
                raise WirtelprimpfWorkerLockError(
                    f"refusing unsafe Wirtelprimpf worker lock: {self.worker_lock_path}"
                )
            os.fchmod(handle.fileno(), 0o600)
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError) as exc:
            handle.close()
            raise WirtelprimpfWorkerLockError(
                f"Wirtelprimpf worker already runs for instance={self.job_store.instance_name} slot={self.slot}"
            ) from exc
        except BaseException:
            handle.close()
            raise
        self._worker_lock_handle = handle

    def _release_worker_lock(self) -> None:
        handle = self._worker_lock_handle
        if handle is None:
            return
        self._worker_lock_handle = None
        try:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()

    def _cancel_generator(self) -> None:
        cancel = getattr(self.generator_client, "cancel", None)
        if callable(cancel):
            try:
                cancel()
            except Exception as exc:  # noqa: BLE001 - bounded stop must still return.
                LOGGER.error("Wirtelprimpf generator cancellation failed error_type=%s", type(exc).__name__)

    def _rebuild_catalog_if_pending(self) -> None:
        if not self._catalog_rebuild_pending or self.catalog is None:
            return
        try:
            self.catalog.rebuild()
        except Exception as exc:  # noqa: BLE001 - retry on a later bounded worker tick.
            LOGGER.error(
                "Wirtelprimpf catalog rebuild failed error_type=%s",
                type(exc).__name__,
            )
            return
        self._catalog_rebuild_pending = False


def _required_request(job: WirtelprimpfJob) -> GeneratorRequest:
    if job.kind != "generation" or job.request is None or not job.job_dir:
        raise GeneratorContractError("job has no supported generator request")
    return GeneratorRequest.from_mapping(job.request.to_mapping())


def _checkpoint_data(job: WirtelprimpfJob, result: GeneratorResult) -> dict[str, Any]:
    result_mapping = result.to_mapping()
    if job.checkpoint is None or job.checkpoint.data.get("result") != result_mapping:
        return {"result": result_mapping}
    return dict(job.checkpoint.data)


def _required_payload_text(job: WirtelprimpfJob, field: str) -> str:
    value = job.payload.get(field)
    if not isinstance(value, str) or not value:
        raise GeneratorContractError(f"job payload has no {field}")
    return value


def _metadata_path_for_result(result: GeneratorResult) -> Path:
    images = [Path(artifact.local_path) for artifact in result.artifacts if artifact.kind == "image"]
    if len(images) != 1:
        raise ValueError("generator result must contain exactly one catalog image")
    image = images[0]
    if not image.is_absolute() or ".." in image.parts:
        raise ValueError("catalog image path must be absolute and normalized")
    try:
        if image.is_symlink() or image.resolve(strict=True) != image:
            raise ValueError("catalog image path must be a real file")
    except OSError as exc:
        raise ValueError("catalog image path must exist") from exc
    return image.with_name(f"{image.stem}.meta.json")


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Wirtelprimpf worker time must be timezone-aware")
    return value.astimezone(timezone.utc)


def _ensure_private_worker_directory(path: Path) -> None:
    for candidate in (path, *path.parents):
        if candidate.is_symlink():
            raise AccountStoreError(f"refusing unsafe Wirtelprimpf worker directory: {path}")
    try:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        path_stat = path.stat(follow_symlinks=False)
    except OSError as exc:
        raise AccountStoreError(f"could not create Wirtelprimpf worker directory: {path}") from exc
    if not stat.S_ISDIR(path_stat.st_mode):
        raise AccountStoreError(f"Wirtelprimpf worker path is not a directory: {path}")
    os.chmod(path, 0o700)
