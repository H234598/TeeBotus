from __future__ import annotations

import hashlib
import inspect
import re
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Protocol

from TeeBotus.history_dispatcher_bridge import (
    TEEBOTUS_CAPABILITY_V2,
    WP070_CANARY_PROJECT_ID,
    HistoryDispatcherBridge,
    validate_wp070_canary,
)


MAX_PROVIDER_BATCH = 100
MAX_PROVIDER_RECIPIENTS = 32
_SUCCESS_STATES = frozenset({"accepted", "delivered", "acknowledged"})
_OPEN_STATES = frozenset({"pending", "claimed", "failed_retryable"})
_ALLOWED_OUTCOMES = frozenset(
    {
        "accepted",
        "delivered",
        "acknowledged",
        "failed",
        "skipped",
        "possible_duplicate",
    }
)
_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_CLAIM_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,512}$")
_REASON_RE = re.compile(r"[^a-z0-9_]+")


class ProviderV2WorkerError(RuntimeError):
    pass


class ProviderBridge(Protocol):
    async def flush_provider_v2_spool(self) -> dict[str, int]: ...

    async def provider_v2_spool_is_empty(self) -> bool: ...

    async def heartbeat_provider_v2(self, **kwargs: Any) -> dict[str, Any]: ...

    async def claim_provider_v2(
        self,
        worker_id: str,
        **kwargs: Any,
    ) -> list[dict[str, Any]]: ...

    async def register_provider_v2_recipients(
        self,
        **kwargs: Any,
    ) -> dict[str, Any]: ...

    async def renew_provider_v2_claim(
        self,
        **kwargs: Any,
    ) -> dict[str, Any]: ...

    async def record_provider_v2_recipients(
        self,
        **kwargs: Any,
    ) -> dict[str, Any]: ...

    async def complete_provider_v2_claim(
        self,
        **kwargs: Any,
    ) -> dict[str, Any]: ...


RequestIdFactory = Callable[[str, str, int], str]
SendCallback = Callable[
    [Mapping[str, Any], str],
    Mapping[str, Any] | Awaitable[Mapping[str, Any]],
]
CanarySendCallback = Callable[
    [Mapping[str, Any], str],
    object | Awaitable[object],
]


def _safe_ref(value: object, *, field: str) -> str:
    if not isinstance(value, str):
        raise ProviderV2WorkerError(f"{field} must be a string")
    normalized = value.strip()
    if not _SAFE_REF_RE.fullmatch(normalized):
        raise ProviderV2WorkerError(f"{field} is invalid")
    return normalized


def _safe_claim_token(value: object) -> str:
    if not isinstance(value, str) or not _CLAIM_TOKEN_RE.fullmatch(value):
        raise ProviderV2WorkerError("claim_token is invalid")
    return value


def _safe_attempt_no(value: object, *, field: str = "attempt_no") -> int:
    if type(value) is not int or value < 1:
        raise ProviderV2WorkerError(f"{field} is invalid")
    return value


def _default_request_id(
    phase: str,
    target_delivery_id: str,
    attempt_no: int,
) -> str:
    if phase == "claim":
        return f"pv2-claim-{uuid.uuid4().hex}"
    digest = hashlib.sha256(
        f"{phase}\x00{target_delivery_id}\x00{attempt_no}".encode("utf-8")
    ).hexdigest()[:40]
    return f"pv2-{phase[:32]}-{digest}"


def _request_id(
    factory: RequestIdFactory,
    phase: str,
    target_delivery_id: str,
    attempt_no: int,
) -> str:
    return _safe_ref(
        factory(phase, target_delivery_id, attempt_no),
        field="request_id",
    )


def _empty_result(*, reason: str, ok: bool, blocked: bool) -> dict[str, Any]:
    return {
        "ok": ok,
        "blocked": blocked,
        "reason": reason,
        "claims": 0,
        "sent": 0,
        "spooled": 0,
        "items": [],
        "status_counts": {},
    }


def _normalize_recipient_refs(values: Sequence[str]) -> tuple[str, ...]:
    if isinstance(values, (str, bytes, bytearray)):
        raise ProviderV2WorkerError("recipient_refs must be a sequence")
    refs: list[str] = []
    seen: set[str] = set()
    for value in values:
        ref = _safe_ref(value, field="recipient_ref")
        if ref in seen:
            continue
        seen.add(ref)
        refs.append(ref)
        if len(refs) > MAX_PROVIDER_RECIPIENTS:
            raise ProviderV2WorkerError("too many provider recipients")
    return tuple(refs)


def _normalize_reason(value: object, *, default: str) -> str:
    normalized = str(value or "").strip().casefold()
    normalized = _REASON_RE.sub("_", normalized).strip("_")
    return (normalized or default)[:96]


def _normalize_send_outcome(
    value: Mapping[str, Any],
    *,
    recipient_ref: str,
) -> dict[str, Any]:
    outcome = dict(value)
    returned_ref = _safe_ref(
        outcome.get("recipient_ref", recipient_ref),
        field="recipient_ref",
    )
    if returned_ref != recipient_ref:
        raise ProviderV2WorkerError("transport result recipient mismatch")
    status = str(outcome.get("status") or "").strip().casefold()
    if status not in _ALLOWED_OUTCOMES:
        raise ProviderV2WorkerError("transport result status is invalid")
    normalized: dict[str, Any] = {
        "recipient_ref": recipient_ref,
        "status": status,
    }
    if outcome.get("possible_duplicate"):
        normalized["possible_duplicate"] = True
    message_ref_key = outcome.get("message_ref_key")
    if message_ref_key:
        normalized["message_ref_key"] = _safe_ref(
            message_ref_key,
            field="message_ref_key",
        )
    reason_code = outcome.get("reason_code")
    if reason_code:
        normalized["reason_code"] = _normalize_reason(
            reason_code,
            default="transport_result",
        )
    error_class = str(outcome.get("error_class") or "").strip().casefold()
    if error_class:
        if error_class not in {"network_error", "rate_limited", "timeout"}:
            raise ProviderV2WorkerError("transport result error_class is invalid")
        normalized["error_class"] = error_class
    retry_after = outcome.get("retry_after_seconds")
    if retry_after is not None:
        if not isinstance(retry_after, int) or isinstance(retry_after, bool) or not 1 <= retry_after <= 604800:
            raise ProviderV2WorkerError("transport result retry_after_seconds is invalid")
        normalized["retry_after_seconds"] = retry_after
    status_code = outcome.get("status_code")
    if status_code is not None:
        if not isinstance(status_code, int) or isinstance(status_code, bool) or not 100 <= status_code <= 599:
            raise ProviderV2WorkerError("transport result status_code is invalid")
        normalized["status_code"] = status_code
    return normalized


async def _heartbeat(
    bridge: ProviderBridge,
    *,
    worker_id: str,
    state: str,
    details: Mapping[str, Any],
    request_id_factory: RequestIdFactory,
    phase: str,
) -> None:
    await bridge.heartbeat_provider_v2(
        worker_id=worker_id,
        state=state,
        details=dict(details),
        request_id=_request_id(request_id_factory, phase, "batch", 0),
    )


async def _flush_legacy_callback_spool(bridge: ProviderBridge) -> dict[str, int]:
    flush = getattr(bridge, "flush_spool", None)
    if not callable(flush):
        return {"delivered": 0, "failed": 0}
    result = await flush()
    if not isinstance(result, Mapping):
        raise ProviderV2WorkerError("legacy callback spool flush result is invalid")
    try:
        failed = int(result.get("failed", 0) or 0)
        delivered = int(result.get("delivered", 0) or 0)
    except (TypeError, ValueError) as exc:
        raise ProviderV2WorkerError("legacy callback spool flush result is invalid") from exc
    if failed < 0 or delivered < 0:
        raise ProviderV2WorkerError("legacy callback spool flush result is invalid")
    return {"delivered": delivered, "failed": failed}


def _canary_recipient_state(
    response: Mapping[str, Any],
    *,
    recipient_id_hash: str,
    expected_state: str,
) -> None:
    if response.get("spooled"):
        raise ProviderV2WorkerError("canary provider callback was spooled")
    recipients = response.get("recipients")
    if not isinstance(recipients, list) or recipients != [
        {"recipient_ref": recipient_id_hash, "state": expected_state}
    ]:
        raise ProviderV2WorkerError("canary recipient state mismatch")


async def dispatch_provider_v2_canary(
    bridge: ProviderBridge | HistoryDispatcherBridge,
    *,
    worker_id: str,
    canary: Mapping[str, Any],
    send: CanarySendCallback,
    lease_seconds: int = 120,
    request_id_factory: RequestIdFactory | None = None,
) -> dict[str, Any]:
    """Run one exact paused WP-070 Telegram canary send window."""

    normalized_worker = _safe_ref(worker_id, field="worker_id")
    normalized_canary = validate_wp070_canary(canary)
    recipient_id_hash = str(normalized_canary["recipient_id_hash"])
    factory = request_id_factory or _default_request_id
    safe_lease = max(10, min(int(lease_seconds), 1800))

    try:
        spool_empty = await bridge.provider_v2_spool_is_empty()
    except Exception as exc:
        raise ProviderV2WorkerError(
            "provider callback spool could not be verified"
        ) from exc
    if spool_empty is not True:
        raise ProviderV2WorkerError("provider callback spool is not empty")

    await _heartbeat(
        bridge,
        worker_id=normalized_worker,
        state="polling",
        details={"mode": "wp070_canary"},
        request_id_factory=factory,
        phase="heartbeat-canary",
    )
    claims = await bridge.claim_provider_v2(
        normalized_worker,
        limit=1,
        lease_seconds=safe_lease,
        canary=normalized_canary,
        request_id=_request_id(factory, "claim", "canary", 0),
    )
    if len(claims) != 1:
        raise ProviderV2WorkerError("canary claim must return exactly one claim")

    claim = claims[0]
    if "reconciliation_only" in claim:
        raise ProviderV2WorkerError("canary claim cannot be reconciliation-only")
    payload = claim.get("payload")
    if (
        claim.get("canary") != normalized_canary
        or claim.get("target_id") != "telegram"
        or claim.get("provider_id") != "teebotus"
        or claim.get("worker_id") != normalized_worker
        or claim.get("capability_version") != TEEBOTUS_CAPABILITY_V2
        or not isinstance(payload, Mapping)
        or payload.get("project_id") != WP070_CANARY_PROJECT_ID
        or claim.get("successful_recipient_refs") != []
        or claim.get("open_recipient_refs") != []
    ):
        raise ProviderV2WorkerError("canary claim binding mismatch")
    target_delivery_id = _safe_ref(
        claim.get("target_delivery_id"),
        field="target_delivery_id",
    )
    event_id = _safe_ref(claim.get("event_id"), field="event_id")
    attempt_no = _safe_attempt_no(claim.get("attempt_no"), field="canary attempt_no")
    if attempt_no != 1:
        raise ProviderV2WorkerError("canary claim attempt mismatch")
    claim_token = _safe_claim_token(claim.get("claim_token"))

    registered = await bridge.register_provider_v2_recipients(
        target_delivery_id=target_delivery_id,
        worker_id=normalized_worker,
        claim_token=claim_token,
        recipient_refs=(recipient_id_hash,),
        previous_attempt_no=attempt_no,
        request_id=_request_id(factory, "register", target_delivery_id, attempt_no),
    )
    _canary_recipient_state(
        registered,
        recipient_id_hash=recipient_id_hash,
        expected_state="pending",
    )
    renewed = await bridge.renew_provider_v2_claim(
        target_delivery_id=target_delivery_id,
        worker_id=normalized_worker,
        claim_token=claim_token,
        lease_seconds=safe_lease,
        request_id=_request_id(factory, "renew", target_delivery_id, attempt_no),
    )
    if renewed.get("spooled"):
        raise ProviderV2WorkerError("canary renewal was spooled")

    external_message_ref_hash = ""
    outcome: dict[str, Any]
    try:
        raw_message_ref = send(claim, recipient_id_hash)
        if inspect.isawaitable(raw_message_ref):
            raw_message_ref = await raw_message_ref
        if isinstance(raw_message_ref, bool) or not isinstance(
            raw_message_ref, (str, int)
        ):
            raw_ref = ""
        else:
            raw_ref = str(raw_message_ref).strip()
        if raw_ref:
            raw_ref = _safe_ref(raw_ref, field="message_ref_key")
            external_message_ref_hash = (
                "sha256:" + hashlib.sha256(raw_ref.encode("utf-8")).hexdigest()
            )
            outcome = {
                "recipient_ref": recipient_id_hash,
                "status": "delivered",
                "message_ref_key": raw_ref,
            }
        else:
            outcome = {
                "recipient_ref": recipient_id_hash,
                "status": "possible_duplicate",
                "possible_duplicate": True,
                "reason_code": "missing_message_reference",
            }
    except Exception:
        outcome = {
            "recipient_ref": recipient_id_hash,
            "status": "possible_duplicate",
            "possible_duplicate": True,
            "reason_code": "uncertain_send_result",
        }

    expected_state = str(outcome["status"])
    recorded = await bridge.record_provider_v2_recipients(
        target_delivery_id=target_delivery_id,
        worker_id=normalized_worker,
        claim_token=claim_token,
        outcomes=(outcome,),
        previous_attempt_no=attempt_no,
        request_id=_request_id(factory, "record", target_delivery_id, attempt_no),
    )
    _canary_recipient_state(
        recorded,
        recipient_id_hash=recipient_id_hash,
        expected_state=expected_state,
    )
    completed = await bridge.complete_provider_v2_claim(
        target_delivery_id=target_delivery_id,
        worker_id=normalized_worker,
        claim_token=claim_token,
        previous_attempt_no=attempt_no,
        request_id=_request_id(factory, "complete", target_delivery_id, attempt_no),
        outcome=expected_state,
        error_class="",
        retry_after_seconds=0,
    )
    if completed.get("spooled") or completed.get("state") != expected_state:
        raise ProviderV2WorkerError("canary completion state mismatch")

    terminal_claims = await bridge.claim_provider_v2(
        normalized_worker,
        limit=1,
        lease_seconds=safe_lease,
        canary=normalized_canary,
        request_id=_request_id(factory, "claim-terminal", "canary", 0),
    )
    if terminal_claims:
        raise ProviderV2WorkerError("terminal canary claim was not empty")
    return {
        "ok": expected_state == "delivered",
        "provider_call": True,
        "delivery_state": expected_state,
        "event_id": event_id,
        "target_delivery_id": target_delivery_id,
        "recipient_id_hash": recipient_id_hash,
        "external_message_ref_hash": external_message_ref_hash,
    }


async def dispatch_provider_v2_batch(
    bridge: ProviderBridge | HistoryDispatcherBridge,
    *,
    worker_id: str,
    recipient_refs: Sequence[str],
    send: SendCallback,
    limit: int = 20,
    lease_seconds: int = 120,
    request_id_factory: RequestIdFactory | None = None,
) -> dict[str, Any]:
    """Dispatch one fail-closed provider-v2 batch.

    The function never sends while a previous encrypted callback remains
    unresolved. Recipient callbacks are persisted before target completion, and
    a spooled callback blocks completion so a later retry cannot silently erase
    an uncertain external accept window.
    """

    normalized_worker = _safe_ref(worker_id, field="worker_id")
    normalized_recipients = _normalize_recipient_refs(recipient_refs)
    factory = request_id_factory or _default_request_id
    safe_limit = max(1, min(int(limit), MAX_PROVIDER_BATCH))
    safe_lease = max(10, min(int(lease_seconds), 1800))

    legacy_flushed = await _flush_legacy_callback_spool(bridge)
    if legacy_flushed["failed"] > 0:
        await _heartbeat(
            bridge,
            worker_id=normalized_worker,
            state="blocked",
            details={"reason": "legacy_callback_spool_blocked"},
            request_id_factory=factory,
            phase="heartbeat-legacy-spool-blocked",
        )
        return _empty_result(
            reason="legacy_callback_spool_blocked",
            ok=False,
            blocked=True,
        )

    flushed = await bridge.flush_provider_v2_spool()
    if int(flushed.get("failed", 0) or 0) > 0:
        await _heartbeat(
            bridge,
            worker_id=normalized_worker,
            state="blocked",
            details={"reason": "provider_callback_spool_blocked"},
            request_id_factory=factory,
            phase="heartbeat-blocked",
        )
        return _empty_result(
            reason="provider_callback_spool_blocked",
            ok=False,
            blocked=True,
        )

    if not normalized_recipients:
        await _heartbeat(
            bridge,
            worker_id=normalized_worker,
            state="idle",
            details={"reason": "no_routable_recipients"},
            request_id_factory=factory,
            phase="heartbeat-idle",
        )
        return _empty_result(
            reason="no_routable_recipients",
            ok=True,
            blocked=False,
        )

    await _heartbeat(
        bridge,
        worker_id=normalized_worker,
        state="polling",
        details={"recipient_count": len(normalized_recipients)},
        request_id_factory=factory,
        phase="heartbeat-polling",
    )
    claims = await bridge.claim_provider_v2(
        normalized_worker,
        limit=safe_limit,
        lease_seconds=safe_lease,
        request_id=_request_id(factory, "claim", "poll", 0),
    )

    items: list[dict[str, Any]] = []
    status_counts: Counter[str] = Counter()
    sent = 0
    spooled = 0
    completed_claims = 0

    for claim in claims:
        if "reconciliation_only" in claim:
            raise ProviderV2WorkerError(
                "reconciliation-only claim cannot enter the send worker"
            )
        target_delivery_id = _safe_ref(
            claim.get("target_delivery_id"),
            field="target_delivery_id",
        )
        event_id = _safe_ref(claim.get("event_id"), field="event_id")
        attempt_no = _safe_attempt_no(claim.get("attempt_no"))
        claim_token = _safe_claim_token(claim.get("claim_token"))

        registered = await bridge.register_provider_v2_recipients(
            target_delivery_id=target_delivery_id,
            worker_id=normalized_worker,
            claim_token=claim_token,
            recipient_refs=normalized_recipients,
            previous_attempt_no=attempt_no,
            request_id=_request_id(
                factory,
                "register",
                target_delivery_id,
                attempt_no,
            ),
        )
        if registered.get("spooled"):
            spooled += 1
            await _heartbeat(
                bridge,
                worker_id=normalized_worker,
                state="blocked",
                details={"reason": "recipient_registration_spooled"},
                request_id_factory=factory,
                phase="heartbeat-registration-spooled",
            )
            return {
                "ok": False,
                "blocked": True,
                "reason": "recipient_registration_spooled",
                "claims": len(claims),
                "sent": sent,
                "spooled": spooled,
                "items": items,
                "status_counts": dict(sorted(status_counts.items())),
            }

        raw_snapshots = registered.get("recipients")
        if not isinstance(raw_snapshots, list):
            raise ProviderV2WorkerError(
                "recipient registration returned invalid recipients"
            )
        states: dict[str, str] = {}
        for snapshot in raw_snapshots:
            if not isinstance(snapshot, Mapping):
                raise ProviderV2WorkerError(
                    "recipient registration row is invalid"
                )
            ref = _safe_ref(
                snapshot.get("recipient_ref"),
                field="recipient_ref",
            )
            if ref in states:
                raise ProviderV2WorkerError(
                    "recipient registration returned duplicate recipient"
                )
            state = str(snapshot.get("state") or "").strip().casefold()
            if state not in _SUCCESS_STATES | _OPEN_STATES | {
                "skipped", "possible_duplicate", "failed_terminal", "quarantined"
            }:
                raise ProviderV2WorkerError(
                    "recipient registration returned invalid state"
                )
            states[ref] = state
        if set(states) != set(normalized_recipients):
            raise ProviderV2WorkerError(
                "recipient registration did not return requested recipients"
            )

        raw_successful = claim.get("successful_recipient_refs")
        if not isinstance(raw_successful, list):
            raise ProviderV2WorkerError(
                "claim successful recipient refs are invalid"
            )
        reported_successful = {
            _safe_ref(value, field="successful_recipient_ref")
            for value in raw_successful
        }
        conflicting_successes = {
            ref
            for ref in reported_successful.intersection(states)
            if states[ref] not in _SUCCESS_STATES
        }
        if conflicting_successes:
            raise ProviderV2WorkerError(
                "claim successful recipient state mismatch"
            )
        successful = set(reported_successful)
        successful.update(
            ref for ref, state in states.items() if state in _SUCCESS_STATES
        )
        open_recipients = tuple(
            ref
            for ref in normalized_recipients
            if ref not in successful and states[ref] in _OPEN_STATES
        )

        outcomes: list[dict[str, Any]] = []
        for recipient_ref in open_recipients:
            await bridge.renew_provider_v2_claim(
                target_delivery_id=target_delivery_id,
                worker_id=normalized_worker,
                claim_token=claim_token,
                lease_seconds=safe_lease,
                request_id=_request_id(
                    factory,
                    f"renew-{recipient_ref}",
                    target_delivery_id,
                    attempt_no,
                ),
            )
            try:
                send_result = send(claim, recipient_ref)
                if inspect.isawaitable(send_result):
                    send_result = await send_result
                if not isinstance(send_result, Mapping):
                    raise ProviderV2WorkerError(
                        "transport result must be an object"
                    )
                outcome = _normalize_send_outcome(
                    send_result,
                    recipient_ref=recipient_ref,
                )
            except Exception as exc:  # transport adapters expose heterogeneous errors.
                outcome = {
                    "recipient_ref": recipient_ref,
                    "status": "failed",
                    "reason_code": _normalize_reason(
                        f"send_error_{type(exc).__name__}",
                        default="send_error",
                    ),
                }
            outcomes.append(outcome)
            items.append(
                {
                    "event_id": event_id,
                    "target_delivery_id": target_delivery_id,
                    **outcome,
                }
            )
            status_counts[str(outcome["status"])] += 1
            sent += 1

        if outcomes:
            recorded = await bridge.record_provider_v2_recipients(
                target_delivery_id=target_delivery_id,
                worker_id=normalized_worker,
                claim_token=claim_token,
                outcomes=tuple(outcomes),
                previous_attempt_no=attempt_no,
                request_id=_request_id(
                    factory,
                    "record",
                    target_delivery_id,
                    attempt_no,
                ),
            )
            if recorded.get("spooled"):
                spooled += 1
                await _heartbeat(
                    bridge,
                    worker_id=normalized_worker,
                    state="blocked",
                    details={"reason": "recipient_callback_spooled"},
                    request_id_factory=factory,
                    phase="heartbeat-record-spooled",
                )
                return {
                    "ok": False,
                    "blocked": True,
                    "reason": "recipient_callback_spooled",
                    "claims": len(claims),
                    "sent": sent,
                    "spooled": spooled,
                    "items": items,
                    "status_counts": dict(sorted(status_counts.items())),
                }

        failed_outcomes = [outcome for outcome in outcomes if outcome["status"] == "failed"]
        if failed_outcomes:
            completion_outcome = "partial" if successful or any(
                outcome["status"] in _SUCCESS_STATES for outcome in outcomes
            ) else "failed_retryable"
        elif any(state == "possible_duplicate" for state in states.values()) or any(
            outcome["status"] == "possible_duplicate" for outcome in outcomes
        ):
            completion_outcome = "possible_duplicate"
        else:
            completion_outcome = "delivered"
        completion_error_class = next(
            (str(outcome.get("error_class") or "") for outcome in failed_outcomes if outcome.get("error_class")),
            "",
        )
        completion_retry_after = max(
            (int(outcome.get("retry_after_seconds") or 0) for outcome in failed_outcomes),
            default=0,
        )
        completed = await bridge.complete_provider_v2_claim(
            target_delivery_id=target_delivery_id,
            worker_id=normalized_worker,
            claim_token=claim_token,
            previous_attempt_no=attempt_no,
            request_id=_request_id(
                factory,
                "complete",
                target_delivery_id,
                attempt_no,
            ),
            outcome=completion_outcome,
            error_class=completion_error_class,
            retry_after_seconds=completion_retry_after,
        )
        if completed.get("spooled"):
            spooled += 1
            await _heartbeat(
                bridge,
                worker_id=normalized_worker,
                state="blocked",
                details={"reason": "completion_callback_spooled"},
                request_id_factory=factory,
                phase="heartbeat-completion-spooled",
            )
            return {
                "ok": False,
                "blocked": True,
                "reason": "completion_callback_spooled",
                "claims": len(claims),
                "sent": sent,
                "spooled": spooled,
                "items": items,
                "status_counts": dict(sorted(status_counts.items())),
            }
        completed_claims += 1

    await _heartbeat(
        bridge,
        worker_id=normalized_worker,
        state="idle",
        details={
            "claims": len(claims),
            "completed": completed_claims,
            "sent": sent,
        },
        request_id_factory=factory,
        phase="heartbeat-idle-complete",
    )
    failed = status_counts.get("failed", 0)
    return {
        "ok": failed == 0,
        "blocked": False,
        "reason": "",
        "claims": len(claims),
        "sent": sent,
        "spooled": spooled,
        "items": items,
        "status_counts": dict(sorted(status_counts.items())),
    }
