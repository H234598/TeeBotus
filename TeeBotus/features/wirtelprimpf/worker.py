from __future__ import annotations

import logging
import os
import re
import stat
import threading
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from time import monotonic
from typing import Any, Protocol
from uuid import NAMESPACE_URL, uuid4, uuid5

try:
    import fcntl
except ImportError:  # pragma: no cover - TeeBotus production targets Linux.
    fcntl = None  # type: ignore[assignment]

from TeeBotus.features.wirtelprimpf.generator_client import (
    GeneratorClientError,
    GeneratorContractError,
)
from TeeBotus.features.wirtelprimpf.config import WirtelprimpfConfig
from TeeBotus.features.wirtelprimpf.catalog import CatalogError
from TeeBotus.features.wirtelprimpf.exports import (
    StoryExportBuilder,
    StoryExportError,
    StoryExportTooLargeError,
    parse_story_volume_id,
)
from TeeBotus.features.wirtelprimpf.media import (
    build_digest_markdown,
    prepare_photo_delivery,
    story_delivery_actions,
)
from TeeBotus.features.wirtelprimpf.models import (
    CatalogRecord,
    DeleteMessageJob,
    DigestCheckpoint,
    DigestJobKey,
    GeneratorRequest,
    GeneratorResult,
    JobCheckpoint,
    JobError,
    StoryVolume,
    WirtelprimpfAccountState,
    WirtelprimpfJob,
    WorkerCycleResult,
)
from TeeBotus.features.wirtelprimpf.scheduling import (
    DigestSubscription,
    due_digest_local_date,
    local_day_interval,
    parse_local_time,
)
from TeeBotus.features.wirtelprimpf.state import WirtelprimpfAccountStateStore, WirtelprimpfJobStore
from TeeBotus.features.wirtelprimpf.quota import SecretAgentQuotaService, StoryQuotaService
from TeeBotus.adapters.telegram import send_telegram_actions
from TeeBotus.adapters.telegram_runtime import TelegramAPIError, TelegramNetworkError
from TeeBotus.runtime.accounts import AccountStoreError
from TeeBotus.runtime.actions import SendAttachment, SendPhoto, SendText
from TeeBotus.runtime.message_tracking import SentMessageRef


LOGGER = logging.getLogger("TeeBotus.wirtelprimpf.worker")
_MAX_TICK_SECONDS = 15.0
_DIGEST_CHECKPOINT_STAGE = "digest_progress"
_DIGEST_MAX_ELEMENT_RETRIES = 3
_STORY_EXPORT_CHECKPOINT_STAGE = "story_export_sent"
_STORY_EXPORT_ERROR_CHECKPOINT_STAGE = "story_export_error_sent"
_SECRET_AGENT_SENT_STAGE = "secret_agent_sent_pending_delete"
_SECRET_AGENT_DELETE_STAGE = "secret_agent_delete_scheduled"
_EXPORT_TEMP_RE = re.compile(r"[0-9a-f]{32}\.(?:md|zip)\Z")
_IMAGE_CONTENT_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}


class WirtelprimpfWorkerLockError(RuntimeError):
    """Raised when another process owns this instance/slot worker."""


class _DigestRouteError(RuntimeError):
    """Raised when a queued digest no longer owns its private Telegram route."""


class _DigestSubscriptionError(RuntimeError):
    """Raised when a queued digest is no longer due before its first send."""


class GeneratorClientLike(Protocol):
    def recover(self, request: GeneratorRequest, job_dir: Path) -> GeneratorResult | None: ...

    def run(self, request: GeneratorRequest, job_dir: Path) -> GeneratorResult: ...


class CatalogLike(Protocol):
    media_root: Path

    def upsert_metadata(self, metadata_path: Path) -> object: ...

    def rebuild(self) -> object: ...

    def story_artifacts_for_utc_interval(
        self,
        start_utc: datetime,
        end_utc: datetime,
    ) -> tuple[CatalogRecord, ...]: ...

    def read_verified_image(self, record: CatalogRecord, *, max_bytes: int) -> bytes: ...

    def read_verified_story_part(self, record: CatalogRecord, *, max_bytes: int) -> str: ...

    def story_volumes(self) -> tuple[StoryVolume, ...]: ...

    def story_artifacts(self, volume: int) -> tuple[CatalogRecord, ...]: ...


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
        secret_agent_quota: SecretAgentQuotaService | None = None,
        account_state: WirtelprimpfAccountStateStore | None = None,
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
        self.secret_agent_quota = secret_agent_quota
        self.account_state = account_state or (
            quota.store
            if quota is not None
            else secret_agent_quota.store
            if secret_agent_quota is not None
            else None
        )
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
            try:
                _cleanup_orphaned_exports(self.worker_dir)
            except BaseException:
                self._release_worker_lock()
                raise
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
        _cleanup_orphaned_exports(self.worker_dir)
        self._rebuild_catalog_if_pending()
        self._schedule_due_digest_jobs(cycle_now)
        recovered = self.job_store.recover_expired_leases(cycle_now)
        job = self.job_store.claim_next(
            worker_id=self.worker_id,
            now=cycle_now,
            lease_seconds=self.lease_seconds,
            digest_adapter_slot=self.slot,
        )
        if job is None:
            return WorkerCycleResult(status="idle", recovered_job_ids=recovered)
        if job.kind != "delete" and self._cancel_for_account_data_delete(job.job_id):
            if job.kind == "generation":
                self._finalize_quota(job, False, cycle_now)
            return WorkerCycleResult("failed", job.job_id, recovered)
        if job.kind == "digest":
            prepared = self.job_store.prepare_digest_attempt(job.job_id)
            return self._run_digest_job(prepared, cycle_now, recovered)
        if job.kind == "story_export":
            return self._run_story_export_job(job, cycle_now, recovered)
        if job.kind == "delete":
            return self._run_delete_job(job, cycle_now, recovered)
        attempt_started = monotonic()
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
            attempt_now = _elapsed_utc(cycle_now, attempt_started)
            self._finalize_quota(job, result.provider_request_started, attempt_now)
            if self._cancel_for_account_data_delete(job.job_id):
                return WorkerCycleResult("failed", job.job_id, recovered)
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
            if (
                request.operation == "story"
                and self.catalog is not None
                and not checkpoint_data.get("catalog_upserted", False)
            ):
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
            if request.operation == "secret_agent":
                return self._deliver_secret_agent(
                    job,
                    request,
                    result,
                    checkpoint_data,
                    _elapsed_utc(cycle_now, attempt_started),
                    recovered,
                )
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
                if self._cancel_for_account_data_delete(job.job_id):
                    return WorkerCycleResult("failed", job.job_id, recovered)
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

    def drain_due_deletes(
        self,
        now: datetime | None = None,
    ) -> tuple[WorkerCycleResult, ...]:
        """Process each currently due delete job once under the slot worker lock."""

        results: list[WorkerCycleResult] = []
        processed: set[str] = set()
        with self._lifecycle_lock:
            if self._worker_thread is not None:
                raise WirtelprimpfWorkerLockError("Wirtelprimpf worker is already active")
            self._acquire_worker_lock()
            try:
                while True:
                    cycle_now = _aware_utc(now or datetime.now(timezone.utc))
                    recovered = self.job_store.recover_expired_leases(
                        cycle_now,
                        allowed_kinds=frozenset({"delete"}),
                    )
                    job = self.job_store.claim_next(
                        worker_id=self.worker_id,
                        now=cycle_now,
                        lease_seconds=self.lease_seconds,
                        digest_adapter_slot=self.slot,
                        allowed_kinds=frozenset({"delete"}),
                    )
                    if job is None or job.job_id in processed:
                        break
                    processed.add(job.job_id)
                    results.append(self._run_delete_job(job, cycle_now, recovered))
            finally:
                self._release_worker_lock()
        return tuple(results)

    def _deliver_secret_agent(
        self,
        job: WirtelprimpfJob,
        request: GeneratorRequest,
        result: GeneratorResult,
        checkpoint_data: dict[str, Any],
        now: datetime,
        recovered_job_ids: tuple[str, ...],
    ) -> WorkerCycleResult:
        if self.telegram_api is None or self.account_state is None:
            raise GeneratorContractError("secret-agent delivery runtime is unavailable")
        if (
            result.operation != "secret_agent"
            or result.cat_identity != request.secret_agent_cat
        ):
            raise GeneratorContractError("secret-agent result does not match request")
        delivery = checkpoint_data.get("secret_agent_delivery")
        if delivery is None:
            if self._cancel_for_account_data_delete(job.job_id):
                return WorkerCycleResult("failed", job.job_id, recovered_job_ids)
            delivery_started = monotonic()
            if not self._digest_route_is_current(job):
                raise GeneratorContractError("secret-agent private route changed")
            image_artifact = next(
                (artifact for artifact in result.artifacts if artifact.kind == "image"),
                None,
            )
            if image_artifact is None:
                raise GeneratorContractError("secret-agent result has no image")
            image_path = Path(image_artifact.local_path)
            if image_path.parent.name != "secret-agents":
                raise GeneratorContractError(
                    "secret-agent image is outside the dedicated artifact root"
                )
            try:
                prepared = prepare_photo_delivery(
                    image_path,
                    max_bytes=self.config.max_photo_bytes,
                    expected_bytes=image_artifact.bytes,
                    expected_sha256=image_artifact.sha256,
                )
            except ValueError as exc:
                raise GeneratorContractError(
                    "secret-agent image changed or is invalid"
                ) from exc
            try:
                if prepared.as_document:
                    raise GeneratorContractError(
                        "secret-agent image cannot be sent with Telegram protection"
                    )
                mode = _required_payload_text(job, "protection_mode")
                if mode not in {"delete_after_60", "best_effort"}:
                    raise GeneratorContractError("secret-agent protection mode is invalid")
                if self._cancel_for_account_data_delete(job.job_id):
                    return WorkerCycleResult("failed", job.job_id, recovered_job_ids)
                refs = send_telegram_actions(
                    self.telegram_api,
                    [
                        SendPhoto(
                            _required_payload_text(job, "chat_id"),
                            prepared.data,
                            prepared.filename,
                            prepared.content_type,
                            protect_content=True,
                            has_spoiler=mode == "best_effort",
                            track=False,
                        )
                    ],
                )
            finally:
                prepared.cleanup()
            if not refs or refs[0] is None:
                raise GeneratorContractError(
                    "secret-agent Telegram response has no message ID"
                )
            message_id = str(refs[0])
            if not message_id.isdecimal() or int(message_id) < 1:
                raise GeneratorContractError(
                    "secret-agent Telegram response has an invalid message ID"
                )
            delete_job_id = _secret_delete_job_id(job.job_id, message_id)
            sent_at = _elapsed_utc(now, delivery_started)
            delivery = {
                "message_id": message_id,
                "sent_at_utc": sent_at.isoformat(),
                "delete_job_id": delete_job_id,
                "delete_scheduled": False,
            }
            checkpoint_data["secret_agent_delivery"] = delivery
            try:
                self._checkpoint(
                    job.job_id,
                    _SECRET_AGENT_SENT_STAGE,
                    checkpoint_data,
                    sent_at,
                    lease_seconds=min(
                        self.lease_seconds,
                        self.config.delete_after_seconds,
                    ),
                )
            except Exception as exc:
                self._delete_secret_synchronously(job, message_id)
                LOGGER.critical(
                    "Wirtelprimpf secret-agent send checkpoint failed job_id=%s error_type=%s",
                    job.job_id,
                    type(exc).__name__,
                )
                raise GeneratorContractError(
                    "secret-agent send checkpoint failed"
                ) from exc
        elif not _valid_secret_delivery_checkpoint(delivery):
            raise GeneratorContractError("secret-agent delivery checkpoint is invalid")

        assert isinstance(delivery, dict)
        if not delivery["delete_scheduled"]:
            try:
                self._complete_with_secret_delete(job, checkpoint_data, delivery)
            except Exception as exc:
                self._delete_secret_synchronously(job, str(delivery["message_id"]))
                LOGGER.critical(
                    "Wirtelprimpf secret-agent delete persistence failed job_id=%s error_type=%s",
                    job.job_id,
                    type(exc).__name__,
                )
                raise GeneratorContractError(
                    "secret-agent delete persistence failed"
                ) from exc
        elif self.job_store.get(job.job_id).status != "completed":
            raise GeneratorContractError(
                "secret-agent delete checkpoint is inconsistent with parent status"
            )
        return WorkerCycleResult("completed", job.job_id, recovered_job_ids)

    def _complete_with_secret_delete(
        self,
        generation_job: WirtelprimpfJob,
        checkpoint_data: dict[str, Any],
        delivery: dict[str, Any],
    ) -> None:
        sent_at = _aware_utc(
            datetime.fromisoformat(str(delivery["sent_at_utc"]).replace("Z", "+00:00"))
        )
        delete_job_id = str(delivery["delete_job_id"])
        due_at = sent_at + timedelta(seconds=self.config.delete_after_seconds)
        delete = DeleteMessageJob(
            job_id=delete_job_id,
            account_id=_required_payload_text(generation_job, "account_id"),
            route={
                "channel": "telegram",
                "chat_id": _required_payload_text(generation_job, "chat_id"),
                "chat_type": "private",
                "adapter_slot": _required_payload_int(generation_job, "adapter_slot"),
            },
            message_id=str(delivery["message_id"]),
            due_at_utc=due_at.isoformat(),
            attempts=0,
            last_error_class=None,
        )
        payload = delete.to_mapping()
        queued_job = WirtelprimpfJob(
            job_id=delete.job_id,
            idempotency_key=f"secret-agent-delete:{generation_job.job_id}",
            kind="delete",
            created_at_utc=sent_at.isoformat(),
            due_at_utc=delete.due_at_utc,
            max_attempts=self.config.delete_max_age_seconds + 1,
            payload=payload,
        )
        delivery["delete_scheduled"] = True
        checkpoint_data["secret_agent_delivery"] = delivery
        self.job_store.complete_with_followup(
            generation_job.job_id,
            queued_job,
            checkpoint=JobCheckpoint(
                stage=_SECRET_AGENT_DELETE_STAGE,
                data=checkpoint_data,
                updated_at_utc=sent_at.isoformat(),
            ),
        )

    def _delete_secret_synchronously(
        self,
        generation_job: WirtelprimpfJob,
        message_id: str,
    ) -> None:
        api = self.telegram_api
        if api is None:
            LOGGER.critical(
                "Wirtelprimpf synchronous secret-agent delete has no Telegram API job_id=%s",
                generation_job.job_id,
            )
            return
        try:
            api.delete_message(
                int(_required_payload_text(generation_job, "chat_id")),
                int(message_id),
            )
        except Exception as exc:  # noqa: BLE001 - critical path still becomes terminal.
            LOGGER.critical(
                "Wirtelprimpf synchronous secret-agent delete failed job_id=%s error_type=%s",
                generation_job.job_id,
                type(exc).__name__,
            )

    def _run_delete_job(
        self,
        job: WirtelprimpfJob,
        now: datetime,
        recovered_job_ids: tuple[str, ...],
    ) -> WorkerCycleResult:
        try:
            persisted = DeleteMessageJob.from_mapping(job.payload)
        except (TypeError, ValueError):
            self.job_store.fail_or_retry(
                job.job_id,
                JobError("DeleteJobInvalid", "delete job is invalid", False),
                now,
            )
            return WorkerCycleResult("failed", job.job_id, recovered_job_ids)
        expected_error_class = None if job.last_error is None else job.last_error.kind
        if (
            persisted.job_id != job.job_id
            or persisted.due_at_utc != job.due_at_utc
            or persisted.attempts != job.attempts
            or persisted.last_error_class != expected_error_class
            or persisted.route["adapter_slot"] != self.slot
        ):
            self.job_store.fail_or_retry(
                job.job_id,
                JobError(
                    "DeleteJobEnvelopeMismatch",
                    "delete job payload does not match its envelope",
                    False,
                ),
                now,
            )
            return WorkerCycleResult("failed", job.job_id, recovered_job_ids)
        if self.telegram_api is None:
            self.job_store.fail_or_retry(
                job.job_id,
                JobError("DeleteConfigurationError", "delete runtime is unavailable", False),
                now,
            )
            return WorkerCycleResult("failed", job.job_id, recovered_job_ids)
        created_at = _aware_utc(
            datetime.fromisoformat(job.created_at_utc.replace("Z", "+00:00"))
        )
        deadline = created_at + timedelta(seconds=self.config.delete_max_age_seconds)
        if now >= deadline:
            LOGGER.error(
                "Wirtelprimpf secret-agent delete expired job_id=%s",
                job.job_id,
            )
            self.job_store.fail_or_retry(
                job.job_id,
                JobError("DeleteExpired", "delete job exceeded maximum age", False),
                now,
            )
            return WorkerCycleResult("failed", job.job_id, recovered_job_ids)
        attempt_started = monotonic()
        try:
            self.telegram_api.delete_message(
                int(persisted.route["chat_id"]),
                int(persisted.message_id),
            )
        except TelegramAPIError as exc:
            failure_now = _elapsed_utc(now, attempt_started)
            detail = str(exc).casefold()
            if exc.status_code == 400 and (
                "message to delete not found" in detail or "message not found" in detail
            ):
                self.job_store.complete_delete(job.job_id)
                return WorkerCycleResult("completed", job.job_id, recovered_job_ids)
            if failure_now >= deadline:
                LOGGER.error(
                    "Wirtelprimpf secret-agent delete expired after attempt job_id=%s",
                    job.job_id,
                )
                self.job_store.fail_or_retry(
                    job.job_id,
                    JobError("DeleteExpired", "delete job exceeded maximum age", False),
                    failure_now,
                )
                return WorkerCycleResult("failed", job.job_id, recovered_job_ids)
            transient = (
                isinstance(exc, TelegramNetworkError)
                or exc.status_code == 429
                or (exc.status_code is not None and exc.status_code >= 500)
            )
            exponent = min(max(job.attempts - 1, 0), 6)
            exponential = min(60 * (2**exponent), 3600)
            requested_retry = (
                exc.retry_after
                if exc.status_code == 429 and exc.retry_after is not None
                else exponential
            )
            remaining = max(1, int((deadline - failure_now).total_seconds()))
            retry_after = min(requested_retry, remaining)
            self.job_store.fail_or_retry(
                job.job_id,
                JobError(
                    type(exc).__name__,
                    "secret-agent Telegram delete failed",
                    transient,
                    retry_after if transient else None,
                ),
                failure_now,
            )
            current = self.job_store.get(job.job_id)
            status = "retry_wait" if current.status == "retry_wait" else "failed"
            return WorkerCycleResult(status, job.job_id, recovered_job_ids)  # type: ignore[arg-type]
        self.job_store.complete_delete(job.job_id)
        return WorkerCycleResult("completed", job.job_id, recovered_job_ids)

    def _schedule_due_digest_jobs(self, now: datetime) -> None:
        if self.account_state is None or self.catalog is None:
            return
        interval_reader = getattr(self.catalog, "story_artifacts_for_utc_interval", None)
        if not callable(interval_reader):
            return
        account_store = self.account_state.account_store
        try:
            account_ids = account_store.list_account_ids()
        except AccountStoreError:
            LOGGER.error("Wirtelprimpf digest account discovery failed")
            return
        for account_id in account_ids:
            try:
                state = self.account_state.read(account_id)
                subscription = _digest_subscription(state)
                local_date = due_digest_local_date(
                    subscription,
                    now,
                    timedelta(hours=self.config.digest_catchup_hours),
                )
                if local_date is None:
                    continue
                route = self._private_route_snapshot(account_id)
                if route is None:
                    continue
                interval = local_day_interval(local_date, state.timezone)
                records = _selected_digest_records(
                    interval_reader(interval.start_utc, interval.end_utc)
                )
                key = DigestJobKey(account_id, local_date, subscription.version)
                job_payload = {
                    "account_id": account_id,
                    "chat_id": route["chat_id"],
                    "identity_key": route["identity_key"],
                    "adapter_slot": self.slot,
                    "local_date": local_date.isoformat(),
                    "timezone": state.timezone,
                    "subscription_version": subscription.version,
                    "start_utc": interval.start_utc.isoformat(),
                    "end_utc": interval.end_utc.isoformat(),
                    "generation_ids": [record.generation_id for record in records],
                }
                admission = self.job_store.try_admit(
                    job_id=key.job_id,
                    idempotency_key=key.job_id,
                    capacity=self.config.queue_capacity,
                    kind="digest",
                    payload=job_payload,
                    now=now,
                )
                if admission.status != "admitted":
                    continue
                current = self.account_state.read(account_id)
                current_subscription = _digest_subscription(current)
                still_due = due_digest_local_date(
                    current_subscription,
                    now,
                    timedelta(hours=self.config.digest_catchup_hours),
                )
                if (
                    current_subscription.version != subscription.version
                    or not current_subscription.enabled
                    or current_subscription.paused_reason is not None
                    or still_due != local_date
                ):
                    self.job_store.cancel_admission(key.job_id, "digest subscription changed")
                    continue
                self.job_store.finalize_admission(
                    WirtelprimpfJob(
                        job_id=key.job_id,
                        idempotency_key=key.job_id,
                        kind="digest",
                        created_at_utc=now.isoformat(),
                        due_at_utc=now.isoformat(),
                        max_attempts=_DIGEST_MAX_ELEMENT_RETRIES + 1,
                        payload=job_payload,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - one corrupt account must not stop the tick.
                LOGGER.error(
                    "Wirtelprimpf digest scheduling failed error_type=%s",
                    type(exc).__name__,
                )

    def _run_story_export_job(
        self,
        job: WirtelprimpfJob,
        now: datetime,
        recovered_job_ids: tuple[str, ...],
    ) -> WorkerCycleResult:
        if self._cancel_for_account_data_delete(job.job_id):
            return WorkerCycleResult("failed", job.job_id, recovered_job_ids)
        attempt_started = monotonic()
        if job.checkpoint is not None:
            if (
                job.checkpoint.stage
                not in {
                    _STORY_EXPORT_CHECKPOINT_STAGE,
                    _STORY_EXPORT_ERROR_CHECKPOINT_STAGE,
                }
                or set(job.checkpoint.data) != {"message_id"}
                or not isinstance(job.checkpoint.data["message_id"], str)
            ):
                self.job_store.fail_or_retry(
                    job.job_id,
                    JobError(
                        "StoryExportCheckpointError",
                        "story export checkpoint is invalid",
                        False,
                    ),
                    now,
                )
                return WorkerCycleResult("failed", job.job_id, recovered_job_ids)
            try:
                self.job_store.complete(job.job_id)
            except Exception as exc:  # noqa: BLE001 - checkpoint prevents duplicate delivery.
                LOGGER.error(
                    "Wirtelprimpf story export completion failed job_id=%s error_type=%s",
                    job.job_id,
                    type(exc).__name__,
                )
                self.job_store.fail_or_retry(
                    job.job_id,
                    JobError(
                        "StoryExportCompletionError",
                        "story export completion failed",
                        True,
                    ),
                    now,
                )
                current = self.job_store.get(job.job_id)
                status = "retry_wait" if current.status == "retry_wait" else "failed"
                return WorkerCycleResult(status, job.job_id, recovered_job_ids)  # type: ignore[arg-type]
            return WorkerCycleResult("completed", job.job_id, recovered_job_ids)
        if self.catalog is None or self.telegram_api is None or self.account_state is None:
            self.job_store.fail_or_retry(
                job.job_id,
                JobError(
                    "StoryExportConfigurationError",
                    "story export runtime is unavailable",
                    False,
                ),
                now,
            )
            return WorkerCycleResult("failed", job.job_id, recovered_job_ids)

        temporary: Path | None = None
        try:
            volume_number = parse_story_volume_id(
                _required_payload_text(job, "volume_id")
            )
            with_images = _required_payload_bool(job, "with_images")
            volume = next(
                (
                    item
                    for item in self.catalog.story_volumes()
                    if item.volume == volume_number
                ),
                None,
            )
            if volume is None:
                raise StoryExportError("selected story volume is unavailable")
            builder = StoryExportBuilder(
                self.catalog.media_root,
                self.catalog.read_verified_image,
                self.catalog.read_verified_story_part,
                max_export_bytes=self.config.max_export_bytes,
            )
            artifact = (
                builder.zip_export(
                    volume,
                    self.catalog.story_artifacts(volume_number),
                )
                if with_images
                else builder.markdown_export(volume)
            )
            temporary = _write_private_export(
                self.worker_dir,
                artifact.data,
                Path(artifact.filename).suffix,
            )
            if not self._digest_route_is_current(job):
                raise _DigestRouteError("story export private route changed")
            if self._cancel_for_account_data_delete(job.job_id):
                return WorkerCycleResult("failed", job.job_id, recovered_job_ids)
            data = _read_private_export(temporary, self.config.max_export_bytes)
            if data != artifact.data:
                raise StoryExportError("private story export changed before delivery")
            if not self._digest_route_is_current(job):
                raise _DigestRouteError("story export private route changed")
            refs = send_telegram_actions(
                self.telegram_api,
                [
                    SendAttachment(
                        _required_payload_text(job, "chat_id"),
                        data,
                        artifact.filename,
                        artifact.content_type,
                        caption="Wirtelprimpf-Storyexport.",
                    )
                ],
            )
            if not refs or refs[0] is None:
                raise StoryExportError(
                    "Telegram story export response has no message ID"
                )
            message_id = str(refs[0])
            self._record_message(job, message_id, track=True)
            self._checkpoint(
                job.job_id,
                _STORY_EXPORT_CHECKPOINT_STAGE,
                {"message_id": message_id},
                _elapsed_utc(now, attempt_started),
            )
            self.job_store.complete(job.job_id)
            return WorkerCycleResult("completed", job.job_id, recovered_job_ids)
        except _DigestRouteError:
            self.job_store.fail_or_retry(
                job.job_id,
                JobError(
                    "StoryExportRouteError",
                    "story export private route changed",
                    False,
                ),
                now,
            )
        except StoryExportTooLargeError as exc:
            LOGGER.error(
                "Wirtelprimpf story export content failed job_id=%s error_type=%s",
                job.job_id,
                type(exc).__name__,
            )
            return self._deliver_story_export_error(
                job,
                "Miau. Dieser Storyexport ist zu groß und wird nicht aufgeteilt.",
                _elapsed_utc(now, attempt_started),
                recovered_job_ids,
            )
        except (CatalogError, GeneratorContractError, StoryExportError) as exc:
            LOGGER.error(
                "Wirtelprimpf story export content failed job_id=%s error_type=%s",
                job.job_id,
                type(exc).__name__,
            )
            return self._deliver_story_export_error(
                job,
                "Miau. Diese Story ist nicht mehr verfügbar oder nicht sicher lesbar.",
                _elapsed_utc(now, attempt_started),
                recovered_job_ids,
            )
        except TelegramAPIError as exc:
            return self._handle_story_export_telegram_error(
                job,
                exc,
                _elapsed_utc(now, attempt_started),
                recovered_job_ids,
            )
        except Exception as exc:  # noqa: BLE001 - persist retry after local/checkpoint failure.
            LOGGER.error(
                "Wirtelprimpf story export failed job_id=%s error_type=%s",
                job.job_id,
                type(exc).__name__,
            )
            self.job_store.fail_or_retry(
                job.job_id,
                JobError(
                    "StoryExportWorkerError",
                    "story export attempt failed",
                    True,
                ),
                now,
            )
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        current = self.job_store.get(job.job_id)
        status = "retry_wait" if current.status == "retry_wait" else "failed"
        return WorkerCycleResult(status, job.job_id, recovered_job_ids)  # type: ignore[arg-type]

    def _deliver_story_export_error(
        self,
        job: WirtelprimpfJob,
        text: str,
        now: datetime,
        recovered_job_ids: tuple[str, ...],
    ) -> WorkerCycleResult:
        if self._cancel_for_account_data_delete(job.job_id):
            return WorkerCycleResult("failed", job.job_id, recovered_job_ids)
        if not self._digest_route_is_current(job):
            self.job_store.fail_or_retry(
                job.job_id,
                JobError("StoryExportRouteError", "story export private route changed", False),
                now,
            )
            return WorkerCycleResult("failed", job.job_id, recovered_job_ids)
        try:
            refs = send_telegram_actions(
                self.telegram_api,
                [SendText(_required_payload_text(job, "chat_id"), text)],
            )
            if not refs or refs[0] is None:
                raise StoryExportError(
                    "Telegram story export error response has no message ID"
                )
            message_id = str(refs[0])
            self._record_message(job, message_id, track=True)
            self._checkpoint(
                job.job_id,
                _STORY_EXPORT_ERROR_CHECKPOINT_STAGE,
                {"message_id": message_id},
                now,
            )
            self.job_store.complete(job.job_id)
        except TelegramAPIError as exc:
            return self._handle_story_export_telegram_error(
                job,
                exc,
                now,
                recovered_job_ids,
            )
        except Exception as exc:  # noqa: BLE001 - checkpoint makes retry idempotent.
            LOGGER.error(
                "Wirtelprimpf story export error delivery failed job_id=%s error_type=%s",
                job.job_id,
                type(exc).__name__,
            )
            self.job_store.fail_or_retry(
                job.job_id,
                JobError(
                    "StoryExportErrorDeliveryError",
                    "story export error delivery failed",
                    True,
                ),
                now,
            )
            current = self.job_store.get(job.job_id)
            status = "retry_wait" if current.status == "retry_wait" else "failed"
            return WorkerCycleResult(status, job.job_id, recovered_job_ids)  # type: ignore[arg-type]
        return WorkerCycleResult("completed", job.job_id, recovered_job_ids)

    def _handle_story_export_telegram_error(
        self,
        job: WirtelprimpfJob,
        error: TelegramAPIError,
        now: datetime,
        recovered_job_ids: tuple[str, ...],
    ) -> WorkerCycleResult:
        transient = (
            isinstance(error, TelegramNetworkError)
            or error.status_code == 429
            or (error.status_code is not None and error.status_code >= 500)
        )
        retry_after = error.retry_after if error.status_code == 429 else None
        self.job_store.fail_or_retry(
            job.job_id,
            JobError(
                type(error).__name__,
                "story export Telegram delivery failed",
                transient,
                retry_after,
            ),
            now,
        )
        current = self.job_store.get(job.job_id)
        status = "retry_wait" if current.status == "retry_wait" else "failed"
        return WorkerCycleResult(status, job.job_id, recovered_job_ids)  # type: ignore[arg-type]

    def _run_digest_job(
        self,
        job: WirtelprimpfJob,
        now: datetime | None = None,
        recovered_job_ids: tuple[str, ...] = (),
    ) -> WorkerCycleResult:
        cycle_now = _aware_utc(now or datetime.now(timezone.utc))
        attempt_started = monotonic()
        if self.account_state is None or self.catalog is None or self.telegram_api is None:
            self.job_store.fail_or_retry(
                job.job_id,
                JobError(
                    kind="DigestConfigurationError",
                    message="digest runtime is unavailable",
                    retryable=False,
                ),
                cycle_now,
            )
            return WorkerCycleResult("failed", job.job_id, recovered_job_ids)
        try:
            if self._cancel_for_account_data_delete(job.job_id):
                return WorkerCycleResult("failed", job.job_id, recovered_job_ids)
            account_id = _required_payload_text(job, "account_id")
            subscription_version = _required_payload_int(job, "subscription_version")
            local_date = date.fromisoformat(_required_payload_text(job, "local_date"))
            start_utc = datetime.fromisoformat(_required_payload_text(job, "start_utc"))
            end_utc = datetime.fromisoformat(_required_payload_text(job, "end_utc"))
            timezone_name = _required_payload_text(job, "timezone")
            generation_ids = _required_payload_strings(job, "generation_ids")
            progress = _digest_checkpoint(job)
            if progress.story_file_message_id is not None:
                if progress.next_image_index != len(generation_ids):
                    raise ValueError("completed digest checkpoint is inconsistent")
                if self._cancel_for_account_data_delete(job.job_id):
                    return WorkerCycleResult("failed", job.job_id, recovered_job_ids)
                self.account_state.complete_digest_day(account_id, local_date)
                self.job_store.complete(job.job_id)
                return WorkerCycleResult("completed", job.job_id, recovered_job_ids)
            if (
                not progress.sent_image_message_ids
                and not self._digest_is_still_due(
                    account_id,
                    subscription_version,
                    local_date,
                    cycle_now,
                )
            ):
                self.job_store.cancel_claimed_digest(job.job_id, "digest subscription is stale")
                return WorkerCycleResult("failed", job.job_id, recovered_job_ids)
            if not self._digest_route_is_current(job):
                self.job_store.cancel_claimed_digest(job.job_id, "digest private route changed")
                return WorkerCycleResult("failed", job.job_id, recovered_job_ids)
            records = _selected_digest_records(
                self.catalog.story_artifacts_for_utc_interval(start_utc, end_utc)
            )
            by_id = {record.generation_id: record for record in records}
            if any(generation_id not in by_id for generation_id in generation_ids):
                raise ValueError("digest catalog snapshot changed")
            frozen_records = tuple(by_id[generation_id] for generation_id in generation_ids)
            if not frozen_records:
                if not self._digest_is_still_due(
                    account_id,
                    subscription_version,
                    local_date,
                    cycle_now,
                ):
                    self.job_store.cancel_claimed_digest(
                        job.job_id,
                        "digest subscription changed before empty-day completion",
                    )
                    return WorkerCycleResult("failed", job.job_id, recovered_job_ids)
                if self._cancel_for_account_data_delete(job.job_id):
                    return WorkerCycleResult("failed", job.job_id, recovered_job_ids)
                self.account_state.complete_digest_day(account_id, local_date)
                self.job_store.complete(job.job_id)
                return WorkerCycleResult("completed", job.job_id, recovered_job_ids)
            story_reader = getattr(self.catalog, "read_verified_story_part", None)
            story_parts = (
                [
                    story_reader(record, max_bytes=self.config.max_export_bytes)
                    for record in frozen_records
                ]
                if callable(story_reader)
                else None
            )
            markdown = build_digest_markdown(
                frozen_records,
                local_date,
                timezone_name=timezone_name,
                story_parts=story_parts,
            )
            if len(markdown) > self.config.max_export_bytes:
                raise ValueError("digest markdown exceeds configured limit")
            if (
                progress.next_image_index == 0
                and progress.story_file_message_id is None
                and not self._digest_is_still_due(
                    account_id,
                    subscription_version,
                    local_date,
                    cycle_now,
                )
            ):
                self.job_store.cancel_claimed_digest(
                    job.job_id,
                    "digest subscription changed before first send",
                )
                return WorkerCycleResult("failed", job.job_id, recovered_job_ids)

            sent_ids = list(progress.sent_image_message_ids)
            for index in range(progress.next_image_index, len(frozen_records)):
                if self._cancel_for_account_data_delete(job.job_id):
                    return WorkerCycleResult("failed", job.job_id, recovered_job_ids)
                record = frozen_records[index]
                if record.image_path is None:
                    raise ValueError("digest story record has no image")
                image = self.catalog.read_verified_image(
                    record,
                    max_bytes=self.config.max_photo_bytes,
                )
                content_type = _IMAGE_CONTENT_TYPES.get(record.image_path.suffix.casefold())
                if content_type is None:
                    raise ValueError("digest image extension is unsupported")
                message_id = self._send_digest_action(
                    job,
                    SendPhoto(
                        _required_payload_text(job, "chat_id"),
                        image,
                        record.image_path.name,
                        content_type,
                        caption=(
                            f"{local_date.isoformat()} · Bild {index + 1}/{len(frozen_records)}"
                        ),
                    ),
                    first_send=(account_id, subscription_version, local_date, cycle_now)
                    if not sent_ids
                    else None,
                )
                sent_ids.append(message_id)
                progress = DigestCheckpoint(index + 1, tuple(sent_ids), None)
                self._checkpoint_digest(
                    job.job_id,
                    progress,
                    _elapsed_utc(cycle_now, attempt_started),
                    element_attempts=0,
                )

            if progress.story_file_message_id is None:
                if self._cancel_for_account_data_delete(job.job_id):
                    return WorkerCycleResult("failed", job.job_id, recovered_job_ids)
                story_message_id = self._send_digest_action(
                    job,
                    SendAttachment(
                        _required_payload_text(job, "chat_id"),
                        markdown,
                        f"Wirtelprimpf-Story-{local_date.isoformat()}.md",
                        "text/markdown",
                        caption="Tagesgeschichte als Markdown.",
                    ),
                )
                progress = DigestCheckpoint(
                    len(frozen_records),
                    tuple(sent_ids),
                    story_message_id,
                )
                self._checkpoint_digest(
                    job.job_id,
                    progress,
                    _elapsed_utc(cycle_now, attempt_started),
                    element_attempts=0,
                )
            if self._cancel_for_account_data_delete(job.job_id):
                return WorkerCycleResult("failed", job.job_id, recovered_job_ids)
            self.account_state.complete_digest_day(account_id, local_date)
            self.job_store.complete(job.job_id)
            return WorkerCycleResult("completed", job.job_id, recovered_job_ids)
        except _DigestRouteError:
            self.job_store.cancel_claimed_digest(job.job_id, "digest private route changed")
        except _DigestSubscriptionError:
            self.job_store.cancel_claimed_digest(
                job.job_id,
                "digest subscription changed before first send",
            )
        except TelegramAPIError as exc:
            return self._handle_digest_telegram_error(
                job,
                _digest_checkpoint(self.job_store.get(job.job_id)),
                exc,
                _elapsed_utc(cycle_now, attempt_started),
                recovered_job_ids,
            )
        except (CatalogError, GeneratorContractError, OSError, UnicodeError, ValueError) as exc:
            LOGGER.error(
                "Wirtelprimpf digest content failed job_id=%s error_type=%s",
                job.job_id,
                type(exc).__name__,
            )
            self.job_store.fail_or_retry(
                job.job_id,
                JobError(
                    kind=type(exc).__name__,
                    message="digest content is unavailable or invalid",
                    retryable=False,
                ),
                cycle_now,
            )
        return WorkerCycleResult("failed", job.job_id, recovered_job_ids)

    def _handle_digest_telegram_error(
        self,
        job: WirtelprimpfJob,
        progress: DigestCheckpoint,
        error: TelegramAPIError,
        now: datetime,
        recovered_job_ids: tuple[str, ...],
    ) -> WorkerCycleResult:
        account_id = _required_payload_text(job, "account_id")
        version = _required_payload_int(job, "subscription_version")
        detail = str(error).casefold()
        blocked = error.status_code == 403 or "blocked" in detail or "chat not found" in detail
        if blocked:
            paused = self.account_state.pause_subscription(account_id, version, "blocked")  # type: ignore[union-attr]
            if paused:
                self.job_store.cancel_pending_digest_jobs(account_id, "digest route blocked")
            self.job_store.fail_or_retry(
                job.job_id,
                JobError("TelegramBlocked", "digest route blocked", False),
                now,
            )
            return WorkerCycleResult("failed", job.job_id, recovered_job_ids)

        current = self.job_store.get(job.job_id)
        raw_attempts = current.checkpoint.data.get("element_attempts", 0) if current.checkpoint else 0
        attempts = int(raw_attempts) + 1
        self._checkpoint_digest(job.job_id, progress, now, element_attempts=attempts)
        transient = (
            isinstance(error, TelegramNetworkError)
            or error.status_code == 429
            or (error.status_code is not None and error.status_code >= 500)
        )
        retryable = transient and attempts <= _DIGEST_MAX_ELEMENT_RETRIES
        retry_after = error.retry_after if error.status_code == 429 else 60 * (2 ** (attempts - 1))
        self.job_store.fail_or_retry(
            job.job_id,
            JobError(
                type(error).__name__,
                "digest Telegram delivery failed",
                retryable,
                retry_after if retryable else None,
            ),
            now,
        )
        status = "retry_wait" if retryable else "failed"
        return WorkerCycleResult(status, job.job_id, recovered_job_ids)  # type: ignore[arg-type]

    def _checkpoint_digest(
        self,
        job_id: str,
        progress: DigestCheckpoint,
        now: datetime,
        *,
        element_attempts: int,
    ) -> None:
        data = progress.to_mapping()
        data["element_attempts"] = element_attempts
        self._checkpoint(job_id, _DIGEST_CHECKPOINT_STAGE, data, now)

    def _send_digest_action(
        self,
        job: WirtelprimpfJob,
        action: object,
        *,
        first_send: tuple[str, int, date, datetime] | None = None,
    ) -> str:
        if not self._digest_route_is_current(job):
            raise _DigestRouteError("digest private route changed")
        if first_send is not None and not self._digest_is_still_due(*first_send):
            raise _DigestSubscriptionError("digest subscription changed")
        refs = send_telegram_actions(self.telegram_api, [action])
        if not refs or refs[0] is None:
            raise ValueError("Telegram digest response has no message ID")
        message_id = str(refs[0])
        self._record_message(job, message_id, track=bool(getattr(action, "track", True)))
        return message_id

    def _digest_is_still_due(
        self,
        account_id: str,
        version: int,
        local_date: date,
        now: datetime,
    ) -> bool:
        if self.account_state is None:
            return False
        subscription = _digest_subscription(self.account_state.read(account_id))
        return (
            subscription.version == version
            and due_digest_local_date(
                subscription,
                now,
                timedelta(hours=self.config.digest_catchup_hours),
            )
            == local_date
        )

    def _private_route_snapshot(self, account_id: str) -> dict[str, str] | None:
        if self.account_state is None:
            return None
        account_store = self.account_state.account_store
        candidates: list[tuple[str, str, str]] = []
        for identity_key in account_store.list_identities_for_account(account_id):
            if not identity_key.startswith("telegram:"):
                continue
            route = account_store.get_identity_route(identity_key)
            if (
                route is None
                or route.get("channel") != "telegram"
                or route.get("chat_type") != "private"
                or route.get("adapter_slot") != self.slot
            ):
                continue
            candidates.append(
                (
                    str(route.get("last_seen_at") or ""),
                    identity_key,
                    str(route["chat_id"]),
                )
            )
        if not candidates:
            return None
        _seen, identity_key, chat_id = max(candidates)
        return {"identity_key": identity_key, "chat_id": chat_id}

    def _digest_route_is_current(self, job: WirtelprimpfJob) -> bool:
        if self.account_state is None:
            return False
        account_id = _required_payload_text(job, "account_id")
        identity_key = _required_payload_text(job, "identity_key")
        account_store = self.account_state.account_store
        if account_store.get_account_for_identity(identity_key) != account_id:
            return False
        route = account_store.get_identity_route(identity_key)
        return bool(
            route is not None
            and route.get("channel") == "telegram"
            and route.get("chat_type") == "private"
            and route.get("chat_id") == _required_payload_text(job, "chat_id")
            and route.get("adapter_slot") == self.slot
        )

    def _finalize_quota(
        self,
        job: WirtelprimpfJob,
        provider_request_started: bool | None,
        now: datetime,
    ) -> None:
        account_id = job.payload.get("account_id")
        reservation_id = job.payload.get("quota_reservation_id")
        if not isinstance(account_id, str) or not account_id or not isinstance(reservation_id, str) or not reservation_id:
            return
        if job.request is not None and job.request.operation == "secret_agent":
            timezone_name = job.payload.get("timezone_name")
            if self.secret_agent_quota is None or not isinstance(timezone_name, str):
                return
            self.secret_agent_quota.finalize(
                account_id,
                reservation_id,
                provider_request_started=provider_request_started,
                timezone_name=timezone_name,
                now=now,
            )
            return
        if self.quota is None:
            return
        self.quota.finalize(
            account_id,
            reservation_id,
            provider_request_started=provider_request_started,
            now=now,
        )

    def _provider_start_allowed(self, job: WirtelprimpfJob, now: datetime) -> bool:
        is_secret_agent = (
            job.request is not None and job.request.operation == "secret_agent"
        )
        if not is_secret_agent and self.quota is None:
            return True
        account_id = job.payload.get("account_id")
        reservation_id = job.payload.get("quota_reservation_id")
        if not isinstance(account_id, str) or not account_id or not isinstance(reservation_id, str) or not reservation_id:
            return False
        if is_secret_agent:
            if self.secret_agent_quota is None:
                return False
            return self.secret_agent_quota.is_reserved(
                account_id,
                reservation_id,
                idempotency_key=job.idempotency_key,
                now=now,
            )
        assert self.quota is not None
        return self.quota.is_reserved(
            account_id,
            reservation_id,
            idempotency_key=job.idempotency_key,
            now=now,
        )

    def _cancel_for_account_data_delete(self, job_id: str) -> bool:
        if not self.job_store.account_data_delete_requested(job_id):
            return False
        return self.job_store.cancel_account_data_delete_job(job_id)

    def _checkpoint(
        self,
        job_id: str,
        stage: str,
        data: dict[str, Any],
        now: datetime,
        *,
        lease_seconds: int | None = None,
    ) -> None:
        effective_lease = lease_seconds or self.lease_seconds
        secret_delivery = data.get("secret_agent_delivery")
        if (
            _valid_secret_delivery_checkpoint(secret_delivery)
            and isinstance(secret_delivery, dict)
            and not secret_delivery["delete_scheduled"]
        ):
            effective_lease = min(
                effective_lease,
                self.config.delete_after_seconds,
            )
        self.job_store.checkpoint(
            job_id,
            JobCheckpoint(stage=stage, data=data, updated_at_utc=now.isoformat()),
            worker_id=self.worker_id,
            lease_seconds=effective_lease,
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


def _secret_delete_job_id(generation_job_id: str, message_id: str) -> str:
    return f"delete-{uuid5(NAMESPACE_URL, f'wirtelprimpf-delete:{generation_job_id}:{message_id}').hex}"


def _valid_secret_delivery_checkpoint(value: object) -> bool:
    if not isinstance(value, dict) or set(value) != {
        "message_id",
        "sent_at_utc",
        "delete_job_id",
        "delete_scheduled",
    }:
        return False
    if (
        not isinstance(value["message_id"], str)
        or not value["message_id"].isdecimal()
        or int(value["message_id"]) < 1
        or not isinstance(value["delete_job_id"], str)
        or not value["delete_job_id"]
        or not isinstance(value["delete_scheduled"], bool)
    ):
        return False
    try:
        sent_at = datetime.fromisoformat(
            str(value["sent_at_utc"]).replace("Z", "+00:00")
        )
    except ValueError:
        return False
    return sent_at.tzinfo is not None and sent_at.utcoffset() is not None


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


def _required_payload_int(job: WirtelprimpfJob, field: str) -> int:
    value = job.payload.get(field)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise GeneratorContractError(f"job payload has no valid {field}")
    return value


def _required_payload_bool(job: WirtelprimpfJob, field: str) -> bool:
    value = job.payload.get(field)
    if not isinstance(value, bool):
        raise GeneratorContractError(f"job payload has no valid {field}")
    return value


def _required_payload_strings(job: WirtelprimpfJob, field: str) -> tuple[str, ...]:
    value = job.payload.get(field)
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item for item in value
    ):
        raise GeneratorContractError(f"job payload has no valid {field}")
    result = tuple(value)
    if len(set(result)) != len(result):
        raise GeneratorContractError(f"job payload {field} contains duplicates")
    return result


def _digest_subscription(state: WirtelprimpfAccountState) -> DigestSubscription:
    subscription = state.subscription
    completed_raw = subscription.get("last_completed_local_date")
    return DigestSubscription(
        enabled=subscription["enabled"],
        local_time=parse_local_time(subscription["local_time"]),
        timezone_name=state.timezone,
        last_completed_local_date=(
            date.fromisoformat(completed_raw) if completed_raw is not None else None
        ),
        paused_reason=subscription["paused_reason"],
        version=subscription["version"],
    )


def _selected_digest_records(
    records: tuple[CatalogRecord, ...],
) -> tuple[CatalogRecord, ...]:
    selected: dict[str, CatalogRecord] = {}
    for record in sorted(records, key=lambda item: (item.created_at_utc, item.generation_id)):
        if (
            record.valid
            and record.operation == "story"
            and record.image_path is not None
            and record.story_part_path is not None
        ):
            selected.setdefault(record.generation_id, record)
    return tuple(selected.values())


def _digest_checkpoint(job: WirtelprimpfJob) -> DigestCheckpoint:
    checkpoint = job.checkpoint
    if checkpoint is None:
        return DigestCheckpoint()
    if checkpoint.stage != _DIGEST_CHECKPOINT_STAGE:
        raise GeneratorContractError("digest checkpoint stage is invalid")
    return DigestCheckpoint.from_mapping(
        {
            "next_image_index": checkpoint.data.get("next_image_index"),
            "sent_image_message_ids": checkpoint.data.get("sent_image_message_ids"),
            "story_file_message_id": checkpoint.data.get("story_file_message_id"),
        }
    )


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


def _elapsed_utc(base: datetime, started_monotonic: float) -> datetime:
    elapsed_seconds = max(0.0, monotonic() - started_monotonic)
    return base + timedelta(seconds=elapsed_seconds)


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


def _write_private_export(worker_dir: Path, data: bytes, suffix: str) -> Path:
    if not isinstance(data, bytes):
        raise StoryExportError("story export data is invalid")
    if suffix not in {".md", ".zip"}:
        raise StoryExportError("story export suffix is invalid")
    export_dir = worker_dir / "exports"
    _ensure_private_worker_directory(export_dir)
    path = export_dir / f"{uuid4().hex}{suffix}"
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        descriptor = os.open(path, flags, 0o600)
        with os.fdopen(descriptor, "wb", closefd=True) as handle:
            opened = os.fstat(handle.fileno())
            if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
                raise StoryExportError("private story export path is unsafe")
            os.fchmod(handle.fileno(), 0o600)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


def _cleanup_orphaned_exports(worker_dir: Path, *, max_files: int = 128) -> None:
    export_dir = worker_dir / "exports"
    _ensure_private_worker_directory(export_dir)
    for index, path in enumerate(export_dir.iterdir()):
        if index >= max_files:
            break
        path_stat = path.stat(follow_symlinks=False)
        if (
            _EXPORT_TEMP_RE.fullmatch(path.name) is None
            or not stat.S_ISREG(path_stat.st_mode)
            or path_stat.st_nlink != 1
        ):
            raise AccountStoreError(
                f"refusing unsafe Wirtelprimpf export temp path: {path}"
            )
        path.unlink()


def _read_private_export(path: Path, max_bytes: int) -> bytes:
    try:
        before = path.stat(follow_symlinks=False)
    except OSError as exc:
        raise StoryExportError("private story export is unavailable") from exc
    if (
        not stat.S_ISREG(before.st_mode)
        or before.st_nlink != 1
        or before.st_size > max_bytes
    ):
        raise StoryExportError("private story export path is unsafe")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(path, flags)
        with os.fdopen(descriptor, "rb", closefd=True) as handle:
            opened = os.fstat(handle.fileno())
            if (
                (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino)
                or not stat.S_ISREG(opened.st_mode)
                or opened.st_nlink != 1
            ):
                raise StoryExportError("private story export changed while opening")
            data = handle.read(max_bytes + 1)
    except OSError as exc:
        raise StoryExportError("private story export is unavailable") from exc
    if len(data) > max_bytes:
        raise StoryExportError("private story export exceeds configured limit")
    return data
