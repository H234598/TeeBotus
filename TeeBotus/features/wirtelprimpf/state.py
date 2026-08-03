from __future__ import annotations

import os
import re
import stat
import threading
from collections.abc import Mapping
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, TypeVar, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    import fcntl
except ImportError:  # pragma: no cover - TeeBotus production targets Linux.
    fcntl = None  # type: ignore[assignment]

from TeeBotus.features.wirtelprimpf.models import (
    JOB_ACTIVE_STATUSES,
    JobAdmission,
    JobCheckpoint,
    JobError,
    JobStatus,
    JobStatusEvent,
    WirtelprimpfAccountState,
    WirtelprimpfJob,
    WirtelprimpfJobModelError,
    WirtelprimpfJobStateError,
    WirtelprimpfStateError,
    job_utc_now,
)
from TeeBotus.runtime.accounts import AccountStore, AccountStoreError, EncryptedJsonVault, InstanceSecretProvider

WIRTELPRIMPF_STATE_KEY = "wirtelprimpf"
WIRTELPRIMPF_JOB_STORE_PURPOSE = "wirtelprimpf-job-store-v1"
WIRTELPRIMPF_JOB_SCHEMA_VERSION = 2
_JOBS_FILENAME = "jobs.json"
_JOBS_LOCK_FILENAME = "jobs.lock"
_MAINTENANCE_KINDS = frozenset({"delete", "digest"})
_MAX_MAINTENANCE_STREAK = 2
_JOB_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@+-]{0,255}")

_JOB_STORE_LOCKS_GUARD = threading.Lock()
_JOB_STORE_LOCKS: dict[str, threading.RLock] = {}

MutationResult = TypeVar("MutationResult")


@dataclass(frozen=True, slots=True)
class DeletionResult:
    account_state_deleted: bool
    cancelled_job_count: int
    retained_delete_job_count: int
    pending_running_job_count: int
    complete: bool


class WirtelprimpfAccountStateStore:
    """Own only the Wirtelprimpf subschema inside encrypted agent state."""

    def __init__(self, account_store: AccountStore) -> None:
        self.account_store = account_store

    def read(self, account_id: str) -> WirtelprimpfAccountState:
        agent_state = self.account_store.read_agent_state(account_id)
        raw_state = agent_state.get(WIRTELPRIMPF_STATE_KEY)
        parsed_state = WirtelprimpfAccountState.from_mapping(
            cast(Mapping[str, Any] | None, raw_state)
        )
        if raw_state is None:
            return parsed_state
        if isinstance(raw_state, Mapping) and dict(raw_state) == parsed_state.to_mapping():
            return parsed_state
        return self.mutate(account_id, lambda state: (state, state))

    def delete(self, account_id: str) -> bool:
        def delete_substate(
            agent_state: dict[str, object],
        ) -> tuple[dict[str, object], bool]:
            if WIRTELPRIMPF_STATE_KEY not in agent_state:
                return agent_state, False
            updated = deepcopy(agent_state)
            del updated[WIRTELPRIMPF_STATE_KEY]
            return updated, True

        return cast(
            bool,
            self.account_store.mutate_agent_state(account_id, delete_substate),
        )

    def write(self, account_id: str, state: WirtelprimpfAccountState) -> None:
        if not isinstance(state, WirtelprimpfAccountState):
            raise WirtelprimpfStateError("state must be a WirtelprimpfAccountState")
        self.mutate(account_id, lambda _current: (state, None))

    def mutate(
        self,
        account_id: str,
        mutator: Callable[[WirtelprimpfAccountState], tuple[WirtelprimpfAccountState, MutationResult]],
    ) -> MutationResult:
        def mutate_agent_state(agent_state: dict[str, object]) -> tuple[dict[str, object], MutationResult]:
            current = WirtelprimpfAccountState.from_mapping(
                cast(Mapping[str, Any] | None, agent_state.get(WIRTELPRIMPF_STATE_KEY))
            )
            result = mutator(current)
            if not isinstance(result, tuple) or len(result) != 2 or not isinstance(result[0], WirtelprimpfAccountState):
                raise WirtelprimpfStateError(
                    "wirtelprimpf mutator must return (WirtelprimpfAccountState, domain value)"
                )
            updated_state, domain_value = result
            validated_state = WirtelprimpfAccountState.from_mapping(updated_state.to_mapping())
            updated_agent_state = deepcopy(agent_state)
            updated_agent_state[WIRTELPRIMPF_STATE_KEY] = validated_state.to_mapping()
            return updated_agent_state, domain_value

        return cast(MutationResult, self.account_store.mutate_agent_state(account_id, mutate_agent_state))

    def mutate_if_present(
        self,
        account_id: str,
        mutator: Callable[
            [WirtelprimpfAccountState],
            tuple[WirtelprimpfAccountState, MutationResult],
        ],
        *,
        missing_result: MutationResult,
    ) -> MutationResult:
        def mutate_agent_state(
            agent_state: dict[str, object],
        ) -> tuple[dict[str, object], MutationResult]:
            raw = agent_state.get(WIRTELPRIMPF_STATE_KEY)
            if not isinstance(raw, Mapping):
                return agent_state, missing_result
            current = WirtelprimpfAccountState.from_mapping(raw)
            updated_state, domain_value = mutator(current)
            validated = WirtelprimpfAccountState.from_mapping(
                updated_state.to_mapping()
            )
            updated_agent_state = deepcopy(agent_state)
            updated_agent_state[WIRTELPRIMPF_STATE_KEY] = validated.to_mapping()
            return updated_agent_state, domain_value

        return cast(
            MutationResult,
            self.account_store.mutate_agent_state(account_id, mutate_agent_state),
        )

    def reserve_petting_prompt(
        self,
        account_id: str,
        *,
        now: datetime,
        cooldown: timedelta,
    ) -> bool:
        checked_now = _aware_datetime(now, "petting prompt time")
        if cooldown <= timedelta(0):
            raise WirtelprimpfStateError("petting prompt cooldown must be positive")

        def reserve(state: WirtelprimpfAccountState) -> tuple[WirtelprimpfAccountState, bool]:
            last_raw = state.petting.get("last_asked_at_utc")
            if last_raw is not None:
                try:
                    last_asked = _parsed_datetime(str(last_raw))
                except (TypeError, ValueError, WirtelprimpfJobModelError):
                    return state, False
                if last_asked is None or checked_now - last_asked.astimezone(timezone.utc) < cooldown:
                    return state, False
            petting = deepcopy(state.petting)
            petting["last_asked_at_utc"] = checked_now.isoformat()
            return replace(state, petting=petting), True

        return self.mutate(account_id, reserve)

    def set_timezone(
        self, account_id: str, timezone_name: str
    ) -> WirtelprimpfAccountState:
        try:
            ZoneInfo(timezone_name)
        except (TypeError, ValueError, ZoneInfoNotFoundError) as exc:
            raise WirtelprimpfStateError("wirtelprimpf timezone is unknown") from exc

        def update(
            state: WirtelprimpfAccountState,
        ) -> tuple[WirtelprimpfAccountState, WirtelprimpfAccountState]:
            if state.timezone == timezone_name:
                return state, state
            subscription = deepcopy(state.subscription)
            subscription["version"] = cast(int, subscription["version"]) + 1
            updated = replace(state, timezone=timezone_name, subscription=subscription)
            return updated, updated

        return self.mutate(account_id, update)

    def subscription_is_active(self, account_id: str, version: int) -> bool:
        state = self.read(account_id)
        return (
            state.subscription["enabled"] is True
            and state.subscription["paused_reason"] is None
            and state.subscription["version"] == version
        )

    def pause_subscription(self, account_id: str, version: int, reason: str) -> bool:
        if not isinstance(reason, str) or not reason:
            raise WirtelprimpfStateError("subscription pause reason must be non-empty")

        def pause(state: WirtelprimpfAccountState) -> tuple[WirtelprimpfAccountState, bool]:
            if state.subscription["version"] != version:
                return state, False
            subscription = deepcopy(state.subscription)
            subscription["paused_reason"] = reason
            subscription["version"] = cast(int, subscription["version"]) + 1
            return replace(state, subscription=subscription), True

        return self.mutate_if_present(account_id, pause, missing_result=False)

    def complete_digest_day(self, account_id: str, local_date: date) -> bool:
        if not isinstance(local_date, date) or isinstance(local_date, datetime):
            raise WirtelprimpfStateError("digest completion local_date must be a date")

        def complete(state: WirtelprimpfAccountState) -> tuple[WirtelprimpfAccountState, bool]:
            subscription = deepcopy(state.subscription)
            current_raw = subscription.get("last_completed_local_date")
            current = date.fromisoformat(str(current_raw)) if current_raw is not None else None
            if current is None or local_date > current:
                subscription["last_completed_local_date"] = local_date.isoformat()
                return replace(state, subscription=subscription), True
            return state, True

        return self.mutate_if_present(account_id, complete, missing_result=False)


class WirtelprimpfJobStore:
    """Encrypted, process-atomic versioned job queue for one bot instance."""

    def __init__(
        self,
        runtime_dir: Path,
        *,
        instance_name: str,
        secret_provider: InstanceSecretProvider,
        retry_base_seconds: int = 30,
        prepare_runtime_dir: bool = True,
    ) -> None:
        if not instance_name or any(ord(char) < 0x20 or ord(char) == 0x7F for char in instance_name):
            raise WirtelprimpfJobModelError("instance_name must be a non-empty safe string")
        if (
            isinstance(retry_base_seconds, bool)
            or not isinstance(retry_base_seconds, int)
            or retry_base_seconds < 1
        ):
            raise WirtelprimpfJobModelError("retry_base_seconds must be a positive integer")
        self.runtime_dir = Path(runtime_dir).expanduser().absolute()
        self.instance_name = instance_name
        self.retry_base_seconds = retry_base_seconds
        if not isinstance(prepare_runtime_dir, bool):
            raise WirtelprimpfJobModelError("prepare_runtime_dir must be boolean")
        if prepare_runtime_dir:
            _ensure_private_directory(self.runtime_dir)
        else:
            _validate_private_directory(self.runtime_dir)
        self.jobs_path = self.runtime_dir / _JOBS_FILENAME
        self.lock_path = self.runtime_dir / _JOBS_LOCK_FILENAME
        self._vault = EncryptedJsonVault(
            instance_name=instance_name,
            provider=secret_provider,
            purpose=WIRTELPRIMPF_JOB_STORE_PURPOSE,
            root=self.runtime_dir,
        )

    @classmethod
    def from_context(cls, context: Any) -> WirtelprimpfJobStore:
        secret_provider = getattr(context.account_store, "secret_provider", None)
        if secret_provider is None:
            raise AccountStoreError("Wirtelprimpf job store requires an instance secret provider")
        return cls(
            Path(context.instance_dir) / "data" / "runtime" / "wirtelprimpf",
            instance_name=str(context.instance_name),
            secret_provider=secret_provider,
        )

    def try_admit(
        self,
        *,
        job_id: str,
        idempotency_key: str,
        capacity: int,
        kind: str = "generation",
        payload: Mapping[str, Any] | None = None,
        now: datetime | None = None,
        admission_lease_seconds: int = 300,
    ) -> JobAdmission:
        validated_id = _validate_admission_token(job_id, "job_id")
        validated_key = _validate_idempotency_key(idempotency_key)
        validated_kind = _validate_admission_token(kind, "job kind")
        if payload is not None and not isinstance(payload, Mapping):
            raise WirtelprimpfJobModelError("job admission payload must be an object")
        validated_payload = deepcopy(dict(payload or {}))
        if isinstance(capacity, bool) or not isinstance(capacity, int) or capacity < 0:
            raise WirtelprimpfJobModelError("job capacity must be a non-negative integer")
        if (
            isinstance(admission_lease_seconds, bool)
            or not isinstance(admission_lease_seconds, int)
            or admission_lease_seconds < 1
        ):
            raise WirtelprimpfJobModelError("admission lease seconds must be a positive integer")
        checked_now = _aware_datetime(now or datetime.now(timezone.utc), "admission now")
        with self._operation_lock():
            payload = self._read_payload()
            account_id = validated_payload.get("account_id")
            if (
                isinstance(account_id, str)
                and account_id in payload["pending_data_deletes"]
            ):
                return JobAdmission(status="full")
            jobs = self._jobs_from_payload(payload)
            reclaimed = False
            reusable_sequence: int | None = None
            for current in tuple(jobs.values()):
                created_at = _parsed_datetime(current.created_at_utc)
                if (
                    current.status != "admitting"
                    or created_at is None
                    or created_at + timedelta(seconds=admission_lease_seconds) > checked_now
                ):
                    continue
                if (
                    current.job_id == validated_id
                    and current.idempotency_key == validated_key
                    and current.kind == validated_kind
                ):
                    reusable_sequence = current.sequence
                    del payload["jobs"][current.job_id]
                    del jobs[current.job_id]
                    payload["idempotency_index"].pop(validated_key, None)
                    reclaimed = True
                    continue
                cancelled = _transition(
                    current,
                    "cancelled",
                    at_utc=checked_now.isoformat(),
                    reason="expired admission recovered",
                    allowed_from=frozenset({"admitting"}),
                )
                payload["jobs"][current.job_id] = cancelled.to_mapping()
                jobs[current.job_id] = cancelled
                reclaimed = True
            existing_id = payload["idempotency_index"].get(validated_key)
            if existing_id is not None:
                if reclaimed:
                    self._write_payload(payload)
                return JobAdmission(status="duplicate", existing_job_id=cast(str, existing_id))
            if validated_id in payload["jobs"]:
                raise WirtelprimpfJobStateError(f"job already exists: {validated_id}")
            active_count = sum(
                job.status in JOB_ACTIVE_STATUSES and job.kind != "delete"
                for job in jobs.values()
            )
            if active_count >= capacity and validated_kind != "delete":
                if reclaimed:
                    self._write_payload(payload)
                return JobAdmission(status="full")
            timestamp = checked_now.isoformat()
            sequence = (
                reusable_sequence
                if reusable_sequence is not None
                else cast(int, payload["next_sequence"])
            )
            placeholder = WirtelprimpfJob(
                job_id=validated_id,
                idempotency_key=validated_key,
                kind=validated_kind,
                payload=validated_payload,
                created_at_utc=timestamp,
                status="admitting",
                history=(JobStatusEvent(status="admitting", at_utc=timestamp),),
                sequence=sequence,
            )
            payload["jobs"][validated_id] = placeholder.to_mapping()
            payload["idempotency_index"][validated_key] = validated_id
            if reusable_sequence is None:
                payload["next_sequence"] = sequence + 1
            self._write_payload(payload)
            return JobAdmission(status="admitted", job_id=validated_id)

    def finalize_admission(self, job: WirtelprimpfJob) -> None:
        checked = _validated_job(job)
        if checked.status != "queued" or checked.attempts != 0 or checked.history:
            raise WirtelprimpfJobStateError("finalized job must be a fresh queued job")
        with self._operation_lock():
            payload = self._read_payload()
            jobs = self._jobs_from_payload(payload)
            current = jobs.get(checked.job_id)
            if current is None:
                raise WirtelprimpfJobStateError("job admission is missing or no longer admitting")
            if current.status != "admitting":
                if _same_immutable_job_definition(current, checked):
                    return
                raise WirtelprimpfJobStateError("existing job definition does not match admission")
            if current.idempotency_key != checked.idempotency_key:
                raise WirtelprimpfJobStateError("job admission idempotency key does not match")
            queued = replace(
                checked,
                status="queued",
                sequence=current.sequence,
                lease_owner=None,
                lease_expires_at_utc=None,
                available_at_utc=None,
                checkpoint=None,
                last_error=None,
                history=current.history
                + (JobStatusEvent(status="queued", at_utc=job_utc_now(), reason="admission finalized"),),
            )
            payload["jobs"][queued.job_id] = queued.to_mapping()
            self._write_payload(payload)

    def cancel_admission(self, job_id: str, reason: str) -> bool:
        validated_id = _validate_admission_token(job_id, "job_id")
        safe_reason = _safe_reason(reason)
        with self._operation_lock():
            payload = self._read_payload()
            jobs = self._jobs_from_payload(payload)
            current = _required_job(jobs, validated_id)
            if current.status != "admitting":
                return False
            cancelled = _transition(
                current,
                "cancelled",
                reason=safe_reason,
                allowed_from=frozenset({"admitting"}),
            )
            payload["jobs"][validated_id] = cancelled.to_mapping()
            self._write_payload(payload)
            return True

    def cancel_pending_digest_jobs(
        self, account_id: str, reason: str
    ) -> tuple[str, ...]:
        if not isinstance(account_id, str) or not account_id:
            raise WirtelprimpfJobModelError(
                "digest account_id must be a non-empty string"
            )
        safe_reason = _safe_reason(reason)
        with self._operation_lock():
            payload = self._read_payload()
            jobs = self._jobs_from_payload(payload)
            cancelled_ids: list[str] = []
            for current in sorted(jobs.values(), key=lambda job: job.sequence):
                if (
                    current.kind != "digest"
                    or current.payload.get("account_id") != account_id
                    or current.status not in {"admitting", "queued", "retry_wait"}
                ):
                    continue
                cancelled = _transition(
                    current,
                    "cancelled",
                    reason=safe_reason,
                    allowed_from=frozenset({"admitting", "queued", "retry_wait"}),
                    available_at_utc=None,
                )
                payload["jobs"][current.job_id] = cancelled.to_mapping()
                cancelled_ids.append(current.job_id)
            if cancelled_ids:
                self._write_payload(payload)
            return tuple(cancelled_ids)

    def claim_next(
        self,
        *,
        worker_id: str,
        now: datetime,
        lease_seconds: int,
        digest_adapter_slot: int | None = None,
        allowed_kinds: frozenset[str] | None = None,
    ) -> WirtelprimpfJob | None:
        checked_worker = _validate_admission_token(worker_id, "worker_id")
        checked_now = _aware_datetime(now, "claim now")
        if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int) or lease_seconds < 1:
            raise WirtelprimpfJobModelError("lease_seconds must be a positive integer")
        if digest_adapter_slot is not None and (
            isinstance(digest_adapter_slot, bool)
            or not isinstance(digest_adapter_slot, int)
            or digest_adapter_slot < 0
        ):
            raise WirtelprimpfJobModelError("digest adapter slot must be non-negative")
        if allowed_kinds is not None and (
            not isinstance(allowed_kinds, frozenset)
            or not allowed_kinds
            or any(_JOB_TOKEN_RE.fullmatch(kind) is None for kind in allowed_kinds)
        ):
            raise WirtelprimpfJobModelError("allowed job kinds must be safe tokens")
        with self._operation_lock():
            payload = self._read_payload()
            jobs = self._jobs_from_payload(payload)
            candidates = [
                job
                for job in jobs.values()
                if _job_is_due(job, checked_now)
                and (allowed_kinds is None or job.kind in allowed_kinds)
                and (
                    digest_adapter_slot is None
                    or not _job_requires_adapter_slot(job)
                    or _job_adapter_slot(job) == digest_adapter_slot
                )
            ]
            if not candidates:
                return None
            maintenance = sorted(
                (job for job in candidates if _is_due_maintenance(job, checked_now)),
                key=lambda job: (_parsed_datetime(job.due_at_utc), job.sequence),
            )
            ordinary = sorted(
                (job for job in candidates if job not in maintenance),
                key=lambda job: job.sequence,
            )
            due_deletes = [job for job in maintenance if job.kind == "delete"]
            streak = cast(int, payload["maintenance_claim_streak"])
            if due_deletes:
                selected = due_deletes[0]
                payload["maintenance_claim_streak"] = streak + 1
            elif maintenance and (not ordinary or streak < _MAX_MAINTENANCE_STREAK):
                selected = maintenance[0]
                payload["maintenance_claim_streak"] = streak + 1
            else:
                selected = ordinary[0]
                payload["maintenance_claim_streak"] = 0
            timestamp = checked_now.isoformat()
            claimed_payload = deepcopy(selected.payload)
            if selected.kind == "delete":
                claimed_payload["attempts"] = selected.attempts + 1
            claimed = _transition(
                selected,
                "running",
                at_utc=timestamp,
                reason=f"claimed by {checked_worker}",
                allowed_from=frozenset({"queued", "retry_wait"}),
                attempts=selected.attempts + 1,
                payload=claimed_payload,
                available_at_utc=None,
                lease_owner=checked_worker,
                lease_expires_at_utc=(checked_now + timedelta(seconds=lease_seconds)).isoformat(),
            )
            payload["jobs"][selected.job_id] = claimed.to_mapping()
            self._write_payload(payload)
            return claimed

    def prepare_digest_attempt(self, job_id: str) -> WirtelprimpfJob:
        validated_id = _validate_admission_token(job_id, "job_id")
        with self._operation_lock():
            payload = self._read_payload()
            jobs = self._jobs_from_payload(payload)
            current = _required_job(jobs, validated_id)
            if current.kind != "digest" or current.status != "running":
                raise WirtelprimpfJobStateError("digest attempt preparation requires running digest")
            if current.last_error is not None:
                return current
            updated = replace(current, attempts=0)
            payload["jobs"][validated_id] = updated.to_mapping()
            self._write_payload(payload)
            return updated

    def cancel_claimed_digest(self, job_id: str, reason: str) -> None:
        validated_id = _validate_admission_token(job_id, "job_id")
        safe_reason = _safe_reason(reason)
        with self._operation_lock():
            payload = self._read_payload()
            jobs = self._jobs_from_payload(payload)
            current = _required_job(jobs, validated_id)
            if _purge_data_delete_marked_job(payload, current):
                self._write_payload(payload)
                return
            if current.kind != "digest":
                raise WirtelprimpfJobStateError("claimed cancellation requires digest job")
            cancelled = _transition(
                current,
                "cancelled",
                reason=safe_reason,
                allowed_from=frozenset({"running", "delivering"}),
                available_at_utc=None,
                lease_owner=None,
                lease_expires_at_utc=None,
            )
            payload["jobs"][validated_id] = cancelled.to_mapping()
            self._write_payload(payload)

    def checkpoint(
        self,
        job_id: str,
        checkpoint: JobCheckpoint,
        *,
        worker_id: str | None = None,
        lease_seconds: int | None = None,
    ) -> None:
        validated_id = _validate_admission_token(job_id, "job_id")
        checked_checkpoint = JobCheckpoint.from_mapping(checkpoint.to_mapping())
        if (worker_id is None) != (lease_seconds is None):
            raise WirtelprimpfJobModelError(
                "checkpoint lease renewal requires worker_id and lease_seconds"
            )
        checked_worker = (
            None
            if worker_id is None
            else _validate_admission_token(worker_id, "worker_id")
        )
        if lease_seconds is not None and (
            isinstance(lease_seconds, bool)
            or not isinstance(lease_seconds, int)
            or lease_seconds < 1
        ):
            raise WirtelprimpfJobModelError(
                "checkpoint lease seconds must be positive"
            )
        with self._operation_lock():
            payload = self._read_payload()
            jobs = self._jobs_from_payload(payload)
            current = _required_job(jobs, validated_id)
            renewed_expiry = current.lease_expires_at_utc
            if checked_worker is not None:
                if current.lease_owner != checked_worker:
                    raise WirtelprimpfJobStateError(
                        "checkpoint worker does not own job lease"
                    )
                updated_at = _parsed_datetime(checked_checkpoint.updated_at_utc)
                assert updated_at is not None and lease_seconds is not None
                renewed_expiry = (
                    updated_at + timedelta(seconds=lease_seconds)
                ).isoformat()
            if current.status == "running":
                digest_reset = {"attempts": 0, "last_error": None} if current.kind == "digest" else {}
                updated = _transition(
                    current,
                    "delivering",
                    at_utc=checked_checkpoint.updated_at_utc,
                    reason=checked_checkpoint.stage,
                    allowed_from=frozenset({"running"}),
                    checkpoint=checked_checkpoint,
                    **digest_reset,
                    lease_expires_at_utc=renewed_expiry,
                )
            elif current.status == "delivering":
                updated = replace(
                    current,
                    checkpoint=checked_checkpoint,
                    attempts=0 if current.kind == "digest" else current.attempts,
                    last_error=None if current.kind == "digest" else current.last_error,
                    lease_expires_at_utc=renewed_expiry,
                )
            else:
                raise WirtelprimpfJobStateError(
                    f"job checkpoint requires running or delivering status, got {current.status}"
                )
            payload["jobs"][validated_id] = updated.to_mapping()
            self._write_payload(payload)

    def complete(self, job_id: str) -> bool:
        validated_id = _validate_admission_token(job_id, "job_id")
        with self._operation_lock():
            payload = self._read_payload()
            jobs = self._jobs_from_payload(payload)
            current = _required_job(jobs, validated_id)
            if _purge_data_delete_marked_job(payload, current):
                self._write_payload(payload)
                return False
            completed = _transition(
                current,
                "completed",
                reason="job completed",
                allowed_from=frozenset({"running", "delivering"}),
                lease_owner=None,
                lease_expires_at_utc=None,
            )
            payload["jobs"][validated_id] = completed.to_mapping()
            self._write_payload(payload)
            return True

    def complete_delete(self, job_id: str) -> None:
        """Remove a successful delete job so route/message data is not retained."""

        validated_id = _validate_admission_token(job_id, "job_id")
        with self._operation_lock():
            payload = self._read_payload()
            jobs = self._jobs_from_payload(payload)
            current = _required_job(jobs, validated_id)
            if current.kind != "delete" or current.status not in {"running", "delivering"}:
                raise WirtelprimpfJobStateError(
                    "delete completion requires a running or delivering delete job"
                )
            del payload["jobs"][validated_id]
            payload["idempotency_index"].pop(current.idempotency_key, None)
            self._write_payload(payload)

    def complete_with_followup(
        self,
        job_id: str,
        followup: WirtelprimpfJob,
        *,
        checkpoint: JobCheckpoint,
    ) -> None:
        validated_id = _validate_admission_token(job_id, "job_id")
        checked_followup = _validated_job(followup)
        checked_checkpoint = JobCheckpoint.from_mapping(checkpoint.to_mapping())
        if (
            checked_followup.kind != "delete"
            or checked_followup.status != "queued"
            or checked_followup.attempts != 0
            or checked_followup.history
        ):
            raise WirtelprimpfJobStateError(
                "completion follow-up must be a fresh queued delete job"
            )
        with self._operation_lock():
            payload = self._read_payload()
            jobs = self._jobs_from_payload(payload)
            current = _required_job(jobs, validated_id)
            indexed_id = payload["idempotency_index"].get(
                checked_followup.idempotency_key
            )
            existing = jobs.get(checked_followup.job_id)
            if indexed_id is not None and indexed_id != checked_followup.job_id:
                raise WirtelprimpfJobStateError(
                    "completion follow-up idempotency key conflicts"
                )
            if existing is None:
                if indexed_id is not None:
                    raise WirtelprimpfJobStateError(
                        "completion follow-up index is inconsistent"
                    )
                sequence = cast(int, payload["next_sequence"])
                timestamp = checked_checkpoint.updated_at_utc
                queued = replace(
                    checked_followup,
                    sequence=sequence,
                    history=(
                        JobStatusEvent(
                            status="admitting",
                            at_utc=timestamp,
                            reason="atomic completion follow-up",
                        ),
                        JobStatusEvent(
                            status="queued",
                            at_utc=timestamp,
                            reason="atomic completion follow-up",
                        ),
                    ),
                )
                payload["jobs"][queued.job_id] = queued.to_mapping()
                payload["idempotency_index"][queued.idempotency_key] = queued.job_id
                payload["next_sequence"] = sequence + 1
            elif existing.status == "admitting":
                if not (
                    existing.idempotency_key == checked_followup.idempotency_key
                    and existing.kind == checked_followup.kind
                    and existing.payload == checked_followup.payload
                ):
                    raise WirtelprimpfJobStateError(
                        "completion follow-up admission conflicts"
                    )
                queued = replace(
                    checked_followup,
                    sequence=existing.sequence,
                    history=existing.history
                    + (
                        JobStatusEvent(
                            status="queued",
                            at_utc=checked_checkpoint.updated_at_utc,
                            reason="atomic completion follow-up",
                        ),
                    ),
                )
                payload["jobs"][queued.job_id] = queued.to_mapping()
            elif not _same_immutable_job_definition(existing, checked_followup):
                raise WirtelprimpfJobStateError(
                    "completion follow-up definition conflicts"
                )

            if _purge_data_delete_marked_job(payload, current):
                self._write_payload(payload)
                return
            if current.status in {"running", "delivering"}:
                current = replace(current, checkpoint=checked_checkpoint)
                completed = _transition(
                    current,
                    "completed",
                    at_utc=checked_checkpoint.updated_at_utc,
                    reason="job completed with follow-up",
                    allowed_from=frozenset({"running", "delivering"}),
                    lease_owner=None,
                    lease_expires_at_utc=None,
                )
                payload["jobs"][validated_id] = completed.to_mapping()
            elif current.status != "completed":
                raise WirtelprimpfJobStateError(
                    "completion follow-up requires running, delivering, or completed job"
                )
            self._write_payload(payload)

    def fail_or_retry(self, job_id: str, error: JobError, now: datetime) -> None:
        validated_id = _validate_admission_token(job_id, "job_id")
        checked_error = JobError.from_mapping(error.to_mapping())
        checked_now = _aware_datetime(now, "failure now")
        with self._operation_lock():
            payload = self._read_payload()
            jobs = self._jobs_from_payload(payload)
            current = _required_job(jobs, validated_id)
            if _purge_data_delete_marked_job(payload, current):
                self._write_payload(payload)
                return
            if current.status not in {"running", "delivering"}:
                raise WirtelprimpfJobStateError(
                    f"job failure requires running or delivering status, got {current.status}"
                )
            retryable = checked_error.retryable and current.attempts < current.max_attempts
            failure_payload = deepcopy(current.payload)
            if current.kind == "delete":
                failure_payload = {
                    **(failure_payload if retryable else {}),
                    "attempts": current.attempts,
                    "last_error_class": checked_error.kind,
                }
            if retryable:
                delay = checked_error.retry_after_seconds
                if delay is None:
                    delay = self.retry_base_seconds * (2 ** max(current.attempts - 1, 0))
                updated = _transition(
                    current,
                    "retry_wait",
                    at_utc=checked_now.isoformat(),
                    reason=checked_error.kind,
                    allowed_from=frozenset({"running", "delivering"}),
                    available_at_utc=(checked_now + timedelta(seconds=delay)).isoformat(),
                    lease_owner=None,
                    lease_expires_at_utc=None,
                    last_error=checked_error,
                    payload=failure_payload,
                )
            else:
                updated = _transition(
                    current,
                    "failed",
                    at_utc=checked_now.isoformat(),
                    reason=checked_error.kind,
                    allowed_from=frozenset({"running", "delivering"}),
                    lease_owner=None,
                    lease_expires_at_utc=None,
                    last_error=checked_error,
                    payload=failure_payload,
                )
            payload["jobs"][validated_id] = updated.to_mapping()
            self._write_payload(payload)

    def recover_expired_leases(
        self,
        now: datetime,
        *,
        allowed_kinds: frozenset[str] | None = None,
    ) -> tuple[str, ...]:
        checked_now = _aware_datetime(now, "recovery now")
        with self._operation_lock():
            payload = self._read_payload()
            jobs = self._jobs_from_payload(payload)
            recovered: list[str] = []
            for current in sorted(jobs.values(), key=lambda job: job.sequence):
                if allowed_kinds is not None and current.kind not in allowed_kinds:
                    continue
                if current.status not in {"running", "delivering"}:
                    continue
                expires_at = _parsed_datetime(current.lease_expires_at_utc)
                if expires_at is None or expires_at > checked_now:
                    continue
                updated = _transition(
                    current,
                    "queued",
                    at_utc=checked_now.isoformat(),
                    reason="expired lease recovered",
                    allowed_from=frozenset({"running", "delivering"}),
                    available_at_utc=None,
                    lease_owner=None,
                    lease_expires_at_utc=None,
                    attempts=max(current.attempts - 1, 0),
                )
                payload["jobs"][current.job_id] = updated.to_mapping()
                recovered.append(current.job_id)
            if recovered:
                self._write_payload(payload)
            return tuple(recovered)

    def get(self, job_id: str) -> WirtelprimpfJob:
        validated_id = _validate_admission_token(job_id, "job_id")
        with self._operation_lock():
            return _required_job(self._jobs_from_payload(self._read_payload()), validated_id)

    def is_active_idempotency_key(self, idempotency_key: str) -> bool:
        validated_key = _validate_idempotency_key(idempotency_key)
        with self._operation_lock():
            payload = self._read_payload()
            existing_id = payload["idempotency_index"].get(validated_key)
            if existing_id is None:
                return False
            current = self._jobs_from_payload(payload).get(cast(str, existing_id))
            return current is not None and current.status in JOB_ACTIVE_STATUSES

    def list_jobs(self) -> tuple[WirtelprimpfJob, ...]:
        with self._operation_lock():
            jobs = self._jobs_from_payload(self._read_payload())
            return tuple(sorted(jobs.values(), key=lambda job: job.sequence))

    def read_snapshot(self) -> tuple[WirtelprimpfJob, ...]:
        """Read atomic encrypted snapshot without creating/acquiring lock files."""

        jobs = self._jobs_from_payload(self._read_payload())
        return tuple(sorted(jobs.values(), key=lambda job: job.sequence))

    def begin_account_data_delete(
        self,
        account_id: str,
        *,
        now: datetime | None = None,
    ) -> tuple[int, int, int]:
        checked_account_id = _validate_data_delete_account_id(account_id)
        checked_now = _aware_datetime(
            now or datetime.now(timezone.utc),
            "account data deletion time",
        )
        with self._operation_lock():
            payload = self._read_payload()
            existing = payload["pending_data_deletes"].get(checked_account_id)
            if isinstance(existing, Mapping):
                return (
                    cast(int, existing["cancelled_job_count"]),
                    cast(int, existing["retained_delete_job_count"]),
                    cast(int, existing["pending_running_job_count"]),
                )
            jobs = self._jobs_from_payload(payload)
            cancelled = 0
            retained_deletes = 0
            pending_running = 0
            for current in tuple(sorted(jobs.values(), key=lambda job: job.sequence)):
                if current.payload.get("account_id") != checked_account_id:
                    continue
                if current.kind == "delete":
                    if current.status in JOB_ACTIVE_STATUSES:
                        retained_deletes += 1
                    else:
                        del payload["jobs"][current.job_id]
                        payload["idempotency_index"].pop(current.idempotency_key, None)
                    continue
                if current.status in {"admitting", "queued", "retry_wait"}:
                    marked = replace(
                        current,
                        payload={
                            **current.payload,
                            "data_delete_state": "cancel_pending_data_delete",
                        },
                    )
                    cancelled_job = _transition(
                        marked,
                        "cancelled",
                        at_utc=checked_now.isoformat(),
                        reason="cancel_pending_data_delete",
                        allowed_from=frozenset({"admitting", "queued", "retry_wait"}),
                        available_at_utc=None,
                    )
                    payload["jobs"][current.job_id] = cancelled_job.to_mapping()
                    cancelled += 1
                elif current.status in {"running", "delivering"}:
                    marked = replace(
                        current,
                        payload={
                            **current.payload,
                            "data_delete_state": "cancel_pending_data_delete",
                        },
                    )
                    payload["jobs"][current.job_id] = marked.to_mapping()
                    pending_running += 1
                else:
                    del payload["jobs"][current.job_id]
                    payload["idempotency_index"].pop(current.idempotency_key, None)
            payload["pending_data_deletes"][checked_account_id] = {
                "started_at_utc": checked_now.isoformat(),
                "cancelled_job_count": cancelled,
                "retained_delete_job_count": retained_deletes,
                "pending_running_job_count": pending_running,
            }
            self._write_payload(payload)
            return cancelled, retained_deletes, pending_running

    def finish_account_data_delete(self, account_id: str) -> int:
        checked_account_id = _validate_data_delete_account_id(account_id)
        with self._operation_lock():
            payload = self._read_payload()
            jobs = self._jobs_from_payload(payload)
            pending_running = 0
            for current in tuple(jobs.values()):
                if (
                    current.kind == "delete"
                    or current.payload.get("account_id") != checked_account_id
                    or current.payload.get("data_delete_state")
                    != "cancel_pending_data_delete"
                ):
                    continue
                if current.status in {"running", "delivering"}:
                    pending_running += 1
                    continue
                del payload["jobs"][current.job_id]
                payload["idempotency_index"].pop(current.idempotency_key, None)
            payload["pending_data_deletes"].pop(checked_account_id, None)
            self._write_payload(payload)
            return pending_running

    def pending_account_data_deletions(self) -> tuple[str, ...]:
        with self._operation_lock():
            payload = self._read_payload()
            return tuple(sorted(payload["pending_data_deletes"]))

    def account_data_delete_requested(self, job_id: str) -> bool:
        current = self.get(job_id)
        return (
            current.payload.get("data_delete_state")
            == "cancel_pending_data_delete"
        )

    def cancel_account_data_delete_job(self, job_id: str) -> bool:
        validated_id = _validate_admission_token(job_id, "job_id")
        with self._operation_lock():
            payload = self._read_payload()
            jobs = self._jobs_from_payload(payload)
            current = _required_job(jobs, validated_id)
            if (
                current.payload.get("data_delete_state")
                != "cancel_pending_data_delete"
            ):
                return False
            if current.status in {"running", "delivering"}:
                current = _transition(
                    current,
                    "cancelled",
                    reason="cancel_pending_data_delete",
                    allowed_from=frozenset({"running", "delivering"}),
                    available_at_utc=None,
                    lease_owner=None,
                    lease_expires_at_utc=None,
                )
            if current.status not in {"completed", "failed", "cancelled"}:
                return False
            del payload["jobs"][validated_id]
            payload["idempotency_index"].pop(current.idempotency_key, None)
            self._write_payload(payload)
            return True

    @contextmanager
    def _operation_lock(self) -> Iterator[None]:
        lock_key = os.path.realpath(os.fspath(self.lock_path))
        with _JOB_STORE_LOCKS_GUARD:
            process_lock = _JOB_STORE_LOCKS.setdefault(lock_key, threading.RLock())
        with process_lock:
            flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
            try:
                descriptor = os.open(self.lock_path, flags, 0o600)
            except OSError as exc:
                raise AccountStoreError(f"could not open Wirtelprimpf job lock: {self.lock_path}") from exc
            with os.fdopen(descriptor, "a+b") as handle:
                file_stat = os.fstat(handle.fileno())
                if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_nlink != 1:
                    raise AccountStoreError(f"refusing unsafe Wirtelprimpf job lock: {self.lock_path}")
                os.fchmod(handle.fileno(), 0o600)
                if fcntl is None:
                    raise AccountStoreError("Wirtelprimpf job store requires flock support")
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _read_payload(self) -> dict[str, Any]:
        payload = self._vault.read_json(self.jobs_path, _empty_job_payload())
        return _validated_job_payload(payload)

    def _write_payload(self, payload: dict[str, Any]) -> None:
        checked = _validated_job_payload(payload)
        self._vault.write_json(self.jobs_path, checked)
        os.chmod(self.jobs_path, 0o600)
        os.chmod(self.runtime_dir, 0o700)

    @staticmethod
    def _jobs_from_payload(payload: Mapping[str, Any]) -> dict[str, WirtelprimpfJob]:
        raw_jobs = cast(Mapping[str, Mapping[str, object]], payload["jobs"])
        return {job_id: WirtelprimpfJob.from_mapping(raw_job) for job_id, raw_job in raw_jobs.items()}


def _empty_job_payload() -> dict[str, Any]:
    return {
        "schema_version": WIRTELPRIMPF_JOB_SCHEMA_VERSION,
        "jobs": {},
        "idempotency_index": {},
        "next_sequence": 1,
        "maintenance_claim_streak": 0,
        "pending_data_deletes": {},
    }


def _validated_job_payload(value: Mapping[str, object]) -> dict[str, Any]:
    schema_version = value.get("schema_version")
    expected = {
        "schema_version",
        "jobs",
        "idempotency_index",
        "next_sequence",
        "maintenance_claim_streak",
    }
    if schema_version == WIRTELPRIMPF_JOB_SCHEMA_VERSION:
        expected.add("pending_data_deletes")
    if set(value) != expected:
        raise WirtelprimpfJobModelError("job store payload fields do not match its schema")
    if (
        isinstance(schema_version, bool)
        or schema_version not in {1, WIRTELPRIMPF_JOB_SCHEMA_VERSION}
    ):
        raise WirtelprimpfJobModelError("unsupported Wirtelprimpf job store schema")
    raw_jobs = value["jobs"]
    raw_index = value["idempotency_index"]
    if not isinstance(raw_jobs, Mapping) or not isinstance(raw_index, Mapping):
        raise WirtelprimpfJobModelError("job store jobs and idempotency_index must be objects")
    jobs: dict[str, dict[str, object]] = {}
    expected_index: dict[str, str] = {}
    for raw_job_id, raw_job in raw_jobs.items():
        if not isinstance(raw_job_id, str) or not isinstance(raw_job, Mapping):
            raise WirtelprimpfJobModelError("job store entries must be named objects")
        job = WirtelprimpfJob.from_mapping(raw_job)
        if job.job_id != raw_job_id:
            raise WirtelprimpfJobModelError("job store key does not match job_id")
        if job.idempotency_key in expected_index:
            raise WirtelprimpfJobModelError("job store contains duplicate idempotency keys")
        expected_index[job.idempotency_key] = job.job_id
        jobs[job.job_id] = job.to_mapping()
    index: dict[str, str] = {}
    for raw_key, raw_job_id in raw_index.items():
        key = _validate_idempotency_key(raw_key)
        job_id = _validate_admission_token(raw_job_id, "idempotency index job_id")
        index[key] = job_id
    if index != expected_index:
        raise WirtelprimpfJobModelError("job store idempotency index is inconsistent")
    next_sequence = value["next_sequence"]
    maintenance_streak = value["maintenance_claim_streak"]
    if isinstance(next_sequence, bool) or not isinstance(next_sequence, int) or next_sequence < 1:
        raise WirtelprimpfJobModelError("job store next_sequence must be a positive integer")
    if jobs and next_sequence <= max(WirtelprimpfJob.from_mapping(job).sequence for job in jobs.values()):
        raise WirtelprimpfJobModelError("job store next_sequence is not monotone")
    if isinstance(maintenance_streak, bool) or not isinstance(maintenance_streak, int) or maintenance_streak < 0:
        raise WirtelprimpfJobModelError("job store maintenance streak must be non-negative")
    raw_deletes = value.get("pending_data_deletes", {})
    if not isinstance(raw_deletes, Mapping):
        raise WirtelprimpfJobModelError("pending data deletions must be an object")
    pending_data_deletes: dict[str, dict[str, object]] = {}
    for raw_account_id, raw_delete in raw_deletes.items():
        account_id = _validate_data_delete_account_id(raw_account_id)
        if not isinstance(raw_delete, Mapping) or set(raw_delete) != {
            "started_at_utc",
            "cancelled_job_count",
            "retained_delete_job_count",
            "pending_running_job_count",
        }:
            raise WirtelprimpfJobModelError("pending data deletion is invalid")
        started_at = _parsed_datetime(cast(str | None, raw_delete["started_at_utc"]))
        if started_at is None:
            raise WirtelprimpfJobModelError("pending data deletion time is missing")
        counts: dict[str, int] = {}
        for key in (
            "cancelled_job_count",
            "retained_delete_job_count",
            "pending_running_job_count",
        ):
            count = raw_delete[key]
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise WirtelprimpfJobModelError("pending data deletion count is invalid")
            counts[key] = count
        pending_data_deletes[account_id] = {
            "started_at_utc": started_at.isoformat(),
            **counts,
        }
    return {
        "schema_version": WIRTELPRIMPF_JOB_SCHEMA_VERSION,
        "jobs": jobs,
        "idempotency_index": index,
        "next_sequence": next_sequence,
        "maintenance_claim_streak": maintenance_streak,
        "pending_data_deletes": pending_data_deletes,
    }


def delete_wirtelprimpf_account_data(
    account_store: AccountStore,
    job_store: WirtelprimpfJobStore,
    account_id: str,
) -> DeletionResult:
    cancelled, retained_deletes, pending_running = job_store.begin_account_data_delete(
        account_id
    )
    WirtelprimpfAccountStateStore(account_store).delete(account_id)
    pending_running = job_store.finish_account_data_delete(account_id)
    return DeletionResult(
        account_state_deleted=True,
        cancelled_job_count=cancelled,
        retained_delete_job_count=retained_deletes,
        pending_running_job_count=pending_running,
        complete=True,
    )


def recover_wirtelprimpf_account_data_deletions(
    account_store: AccountStore,
    job_store: WirtelprimpfJobStore,
) -> tuple[DeletionResult, ...]:
    return tuple(
        delete_wirtelprimpf_account_data(account_store, job_store, account_id)
        for account_id in job_store.pending_account_data_deletions()
    )


def _purge_data_delete_marked_job(
    payload: dict[str, Any],
    job: WirtelprimpfJob,
) -> bool:
    if (
        job.kind == "delete"
        or job.payload.get("data_delete_state")
        != "cancel_pending_data_delete"
    ):
        return False
    del payload["jobs"][job.job_id]
    payload["idempotency_index"].pop(job.idempotency_key, None)
    return True


def _validated_job(job: WirtelprimpfJob) -> WirtelprimpfJob:
    if not isinstance(job, WirtelprimpfJob):
        raise WirtelprimpfJobModelError("job must be a WirtelprimpfJob")
    return WirtelprimpfJob.from_mapping(job.to_mapping())


def _required_job(jobs: Mapping[str, WirtelprimpfJob], job_id: str) -> WirtelprimpfJob:
    try:
        return jobs[job_id]
    except KeyError as exc:
        raise WirtelprimpfJobStateError(f"unknown job: {job_id}") from exc


def _transition(
    job: WirtelprimpfJob,
    status: JobStatus,
    *,
    reason: str,
    allowed_from: frozenset[JobStatus],
    at_utc: str | None = None,
    **changes: Any,
) -> WirtelprimpfJob:
    if job.status not in allowed_from:
        raise WirtelprimpfJobStateError(f"invalid job transition {job.status} -> {status}")
    timestamp = at_utc or job_utc_now()
    if job.history:
        previous = _parsed_datetime(job.history[-1].at_utc)
        current = _parsed_datetime(timestamp)
        if previous is not None and current is not None and current < previous:
            timestamp = previous.isoformat()
    event = JobStatusEvent(status=status, at_utc=timestamp, reason=_safe_reason(reason))
    return replace(job, status=status, history=job.history + (event,), **changes)


def _job_is_due(job: WirtelprimpfJob, now: datetime) -> bool:
    if job.status not in {"queued", "retry_wait"} or job.attempts >= job.max_attempts:
        return False
    available = _parsed_datetime(job.available_at_utc)
    if available is not None and available > now:
        return False
    if job.kind in _MAINTENANCE_KINDS:
        due = _parsed_datetime(job.due_at_utc)
        return due is not None and due <= now
    return True


def _job_adapter_slot(job: WirtelprimpfJob) -> object:
    if job.kind != "delete":
        return job.payload.get("adapter_slot")
    route = job.payload.get("route")
    return route.get("adapter_slot") if isinstance(route, Mapping) else None


def _job_requires_adapter_slot(job: WirtelprimpfJob) -> bool:
    return job.kind in {"delete", "digest", "story_export"} or "adapter_slot" in job.payload


def _is_due_maintenance(job: WirtelprimpfJob, now: datetime) -> bool:
    due = _parsed_datetime(job.due_at_utc)
    return job.kind in _MAINTENANCE_KINDS and due is not None and due <= now


def _parsed_datetime(value: str | None) -> datetime | None:
    if value is None:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise WirtelprimpfJobModelError("persisted job timestamp must include a UTC offset")
    return parsed


def _same_immutable_job_definition(current: WirtelprimpfJob, candidate: WirtelprimpfJob) -> bool:
    return (
        current.job_id == candidate.job_id
        and current.idempotency_key == candidate.idempotency_key
        and current.kind == candidate.kind
        and current.request == candidate.request
        and current.job_dir == candidate.job_dir
        and current.created_at_utc == candidate.created_at_utc
        and current.due_at_utc == candidate.due_at_utc
        and current.max_attempts == candidate.max_attempts
        and current.payload == candidate.payload
    )


def _aware_datetime(value: datetime, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise WirtelprimpfJobModelError(f"{field_name} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _validate_admission_token(value: object, field_name: str) -> str:
    if not isinstance(value, str) or _JOB_TOKEN_RE.fullmatch(value) is None:
        raise WirtelprimpfJobModelError(f"{field_name} must be a plain safe token")
    return value


def _validate_data_delete_account_id(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > 256:
        raise WirtelprimpfJobModelError(
            "data deletion account_id must be a non-empty bounded string"
        )
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        raise WirtelprimpfJobModelError(
            "data deletion account_id contains control characters"
        )
    return value


def _validate_idempotency_key(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > 1024:
        raise WirtelprimpfJobModelError("idempotency key must be a non-empty string of at most 1024 characters")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        raise WirtelprimpfJobModelError("idempotency key contains control characters")
    return value


def _safe_reason(value: object) -> str:
    if not isinstance(value, str):
        raise WirtelprimpfJobModelError("job transition reason must be a string")
    sanitized = " ".join(value.split())
    return sanitized[:256]


def _ensure_private_directory(path: Path) -> None:
    for candidate in (path, *path.parents):
        if candidate.is_symlink():
            raise AccountStoreError(f"refusing unsafe Wirtelprimpf runtime path: {path}")
    try:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        path_stat = path.stat(follow_symlinks=False)
    except OSError as exc:
        raise AccountStoreError(f"could not create Wirtelprimpf runtime directory: {path}") from exc
    if not stat.S_ISDIR(path_stat.st_mode):
        raise AccountStoreError(f"Wirtelprimpf runtime path is not a directory: {path}")
    os.chmod(path, 0o700)


def _validate_private_directory(path: Path) -> None:
    for candidate in (path, *path.parents):
        if candidate.is_symlink():
            raise AccountStoreError(f"refusing unsafe Wirtelprimpf runtime path: {path}")
    try:
        path_stat = path.stat(follow_symlinks=False)
    except OSError as exc:
        raise AccountStoreError(f"Wirtelprimpf runtime directory is unavailable: {path}") from exc
    if not stat.S_ISDIR(path_stat.st_mode):
        raise AccountStoreError(f"Wirtelprimpf runtime path is not a directory: {path}")
    if stat.S_IMODE(path_stat.st_mode) & 0o077:
        raise AccountStoreError(f"Wirtelprimpf runtime directory is not private: {path}")
