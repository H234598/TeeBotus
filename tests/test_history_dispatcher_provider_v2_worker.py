from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Mapping
from typing import Any

import pytest

from TeeBotus.history_dispatcher_bridge import (
    CallbackSpool,
    HistoryDispatcherBridge,
)
import TeeBotus.history_dispatcher_provider_v2_worker as provider_worker
from TeeBotus.history_dispatcher_provider_v2_worker import dispatch_provider_v2_batch


def _claim() -> dict[str, Any]:
    return {
        "target_delivery_id": "target_0001",
        "route_plan_id": "route_0001",
        "event_id": "evt_0001",
        "target_id": "telegram",
        "provider_id": "teebotus",
        "provider_schema_version": 1,
        "binding": {
            "schema_version": 1,
            "provider": "teebotus",
            "bridge_capability": "history-dispatcher-telegram-v2",
        },
        "attempt_no": 2,
        "worker_id": "teebotus-worker",
        "capability_version": "history-dispatcher-telegram-v2",
        "claim_token": "token_" + "a" * 40,
        "claim_expires_at": "2026-07-30T22:00:00Z",
        "payload": {"text": "Provider-v2 payload"},
        "successful_recipient_refs": ["already_delivered"],
        "open_recipient_refs": ["open_admin"],
    }


class FakeBridge:
    def __init__(self) -> None:
        self.flush_result = {"delivered": 0, "failed": 0}
        self.claims = [_claim()]
        self.register_result = {
            "ok": True,
            "recipients": [
                {"recipient_ref": "already_delivered", "state": "delivered"},
                {"recipient_ref": "open_admin", "state": "pending"},
            ],
        }
        self.record_result: dict[str, Any] = {
            "ok": True,
            "recipients": [
                {"recipient_ref": "open_admin", "state": "accepted"}
            ],
        }
        self.complete_result: dict[str, Any] = {
            "ok": True,
            "state": "delivered",
        }
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def flush_provider_v2_spool(self) -> dict[str, int]:
        self.calls.append(("flush", {}))
        return dict(self.flush_result)

    async def heartbeat_provider_v2(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("heartbeat", dict(kwargs)))
        return {"ok": True}

    async def claim_provider_v2(self, worker_id: str, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append(("claim", {"worker_id": worker_id, **kwargs}))
        return [dict(claim) for claim in self.claims]

    async def register_provider_v2_recipients(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("register", dict(kwargs)))
        return dict(self.register_result)

    async def renew_provider_v2_claim(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("renew", dict(kwargs)))
        return {"ok": True, "claim_expires_at": "2026-07-30T22:05:00Z"}

    async def record_provider_v2_recipients(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("record", dict(kwargs)))
        return dict(self.record_result)

    async def complete_provider_v2_claim(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("complete", dict(kwargs)))
        return dict(self.complete_result)


class LegacyFlushBridge(FakeBridge):
    async def flush_spool(self) -> dict[str, int]:
        self.calls.append(("legacy-flush", {}))
        return {"delivered": 0, "failed": 0}


class FailingLegacyFlushBridge(LegacyFlushBridge):
    async def flush_spool(self) -> dict[str, int]:
        self.calls.append(("legacy-flush", {}))
        return {"delivered": 0, "failed": 1}


def _request_id(phase: str, target_delivery_id: str, attempt_no: int) -> str:
    return f"pv2-{phase}-{target_delivery_id}-{attempt_no}"


def test_provider_v2_worker_skips_claim_when_no_routable_recipient() -> None:
    bridge = FakeBridge()

    result = asyncio.run(
        dispatch_provider_v2_batch(
            bridge,  # type: ignore[arg-type]
            worker_id="teebotus-worker",
            recipient_refs=(),
            send=lambda _claim, _recipient: None,
            request_id_factory=_request_id,
        )
    )

    assert result == {
        "ok": True,
        "blocked": False,
        "reason": "no_routable_recipients",
        "claims": 0,
        "sent": 0,
        "spooled": 0,
        "items": [],
        "status_counts": {},
    }
    assert [name for name, _body in bridge.calls] == ["flush", "heartbeat"]


def test_provider_v2_worker_flushes_legacy_callback_spool_before_provider_spool() -> None:
    bridge = LegacyFlushBridge()

    result = asyncio.run(
        dispatch_provider_v2_batch(
            bridge,
            worker_id="teebotus-worker",
            recipient_refs=(),
            send=lambda _claim, _recipient: None,
            request_id_factory=_request_id,
        )
    )

    assert result["ok"] is True
    assert [name for name, _body in bridge.calls] == [
        "legacy-flush",
        "flush",
        "heartbeat",
    ]


def test_provider_v2_worker_blocks_when_legacy_callback_spool_flush_fails() -> None:
    bridge = FailingLegacyFlushBridge()
    sends: list[str] = []

    result = asyncio.run(
        dispatch_provider_v2_batch(
            bridge,
            worker_id="teebotus-worker",
            recipient_refs=("open_admin",),
            send=lambda _claim, recipient: sends.append(recipient),
            request_id_factory=_request_id,
        )
    )

    assert result["ok"] is False
    assert result["blocked"] is True
    assert result["reason"] == "legacy_callback_spool_blocked"
    assert sends == []
    assert [name for name, _body in bridge.calls] == ["legacy-flush", "heartbeat"]


def test_provider_v2_worker_flushes_legacy_events_with_real_bridge(tmp_path) -> None:
    class Client:
        def __init__(self) -> None:
            self.operations: list[str] = []

        async def request_async(
            self,
            operation: str,
            _body: object,
            *,
            request_id: str | None = None,
        ) -> dict[str, Any]:
            self.operations.append(operation)
            data = {"ok": True}
            if operation.startswith("provider.v2."):
                data["schema_version"] = 2
            return {"ok": True, "data": data}

    client = Client()
    spool = CallbackSpool(tmp_path / "legacy-spool")
    bridge = HistoryDispatcherBridge(client, spool)  # type: ignore[arg-type]
    spool.enqueue({"event_id": "legacy-event", "event_type": "delivered"})

    result = asyncio.run(
        dispatch_provider_v2_batch(
            bridge,
            worker_id="teebotus-worker",
            recipient_refs=(),
            send=lambda _claim, _recipient: None,
            request_id_factory=_request_id,
        )
    )

    assert result["ok"] is True
    assert client.operations == ["delivery.record", "provider.v2.heartbeat"]
    assert spool.events() == []


def test_provider_v2_worker_sends_only_open_recipient_and_completes() -> None:
    bridge = FakeBridge()
    sends: list[tuple[str, str]] = []

    async def send(claim: Mapping[str, Any], recipient_ref: str) -> dict[str, Any]:
        sends.append((str(claim["target_delivery_id"]), recipient_ref))
        return {
            "recipient_ref": recipient_ref,
            "status": "accepted",
            "message_ref_key": "message_open_admin",
        }

    result = asyncio.run(
        dispatch_provider_v2_batch(
            bridge,  # type: ignore[arg-type]
            worker_id="teebotus-worker",
            recipient_refs=("already_delivered", "open_admin"),
            send=send,
            lease_seconds=180,
            request_id_factory=_request_id,
        )
    )

    assert result["ok"] is True
    assert result["blocked"] is False
    assert result["claims"] == 1
    assert result["sent"] == 1
    assert result["status_counts"] == {"accepted": 1}
    assert sends == [("target_0001", "open_admin")]
    assert [name for name, _body in bridge.calls] == [
        "flush",
        "heartbeat",
        "claim",
        "register",
        "renew",
        "record",
        "complete",
        "heartbeat",
    ]
    record = next(body for name, body in bridge.calls if name == "record")
    assert record["outcomes"] == (
        {
            "recipient_ref": "open_admin",
            "status": "accepted",
            "message_ref_key": "message_open_admin",
        },
    )
    complete = next(body for name, body in bridge.calls if name == "complete")
    assert complete["claim_token"].startswith("token_")


def test_provider_v2_worker_blocks_all_new_sends_when_callback_spool_is_not_clean() -> None:
    bridge = FakeBridge()
    bridge.flush_result = {"delivered": 0, "failed": 1}
    sends: list[str] = []

    result = asyncio.run(
        dispatch_provider_v2_batch(
            bridge,  # type: ignore[arg-type]
            worker_id="teebotus-worker",
            recipient_refs=("open_admin",),
            send=lambda _claim, recipient: sends.append(recipient),
            request_id_factory=_request_id,
        )
    )

    assert result["ok"] is False
    assert result["blocked"] is True
    assert result["reason"] == "provider_callback_spool_blocked"
    assert sends == []
    assert [name for name, _body in bridge.calls] == ["flush", "heartbeat"]


def test_provider_v2_worker_rejects_invalid_claim_token_before_registration() -> None:
    bridge = FakeBridge()
    bridge.claims = [{**_claim(), "claim_token": ""}]

    with pytest.raises(provider_worker.ProviderV2WorkerError, match="claim_token is invalid"):
        asyncio.run(
            dispatch_provider_v2_batch(
                bridge,
                worker_id="teebotus-worker",
                recipient_refs=("open_admin",),
                send=lambda _claim, _recipient: {"status": "delivered"},
                request_id_factory=_request_id,
            )
        )
    assert not any(name == "register" for name, _body in bridge.calls)


@pytest.mark.parametrize("attempt_no", [0, True, "2", None])
def test_provider_v2_worker_rejects_invalid_attempt_no_before_registration(
    attempt_no: object,
) -> None:
    bridge = FakeBridge()
    bridge.claims = [{**_claim(), "attempt_no": attempt_no}]

    with pytest.raises(provider_worker.ProviderV2WorkerError, match="attempt_no is invalid"):
        asyncio.run(
            dispatch_provider_v2_batch(
                bridge,
                worker_id="teebotus-worker",
                recipient_refs=("open_admin",),
                send=lambda _claim, _recipient: {"status": "delivered"},
                request_id_factory=_request_id,
            )
        )
    assert not any(name == "register" for name, _body in bridge.calls)


def test_provider_v2_worker_does_not_complete_when_recipient_callback_was_spooled() -> None:
    bridge = FakeBridge()
    bridge.register_result = {
        "ok": True,
        "recipients": [{"recipient_ref": "open_admin", "state": "pending"}],
    }
    bridge.record_result = {
        "ok": False,
        "spooled": True,
        "event_id": "record-spooled",
    }

    async def send(_claim: Mapping[str, Any], recipient_ref: str) -> dict[str, Any]:
        return {"recipient_ref": recipient_ref, "status": "accepted"}

    result = asyncio.run(
        dispatch_provider_v2_batch(
            bridge,  # type: ignore[arg-type]
            worker_id="teebotus-worker",
            recipient_refs=("open_admin",),
            send=send,
            request_id_factory=_request_id,
        )
    )

    assert result["ok"] is False
    assert result["blocked"] is True
    assert result["reason"] == "recipient_callback_spooled"
    assert result["spooled"] == 1
    assert "complete" not in [name for name, _body in bridge.calls]


def test_provider_v2_worker_records_transport_failure_instead_of_raising() -> None:
    bridge = FakeBridge()
    bridge.register_result = {
        "ok": True,
        "recipients": [{"recipient_ref": "open_admin", "state": "pending"}],
    }

    async def send(_claim: Mapping[str, Any], _recipient_ref: str) -> dict[str, Any]:
        raise TimeoutError("transport timed out")

    result = asyncio.run(
        dispatch_provider_v2_batch(
            bridge,  # type: ignore[arg-type]
            worker_id="teebotus-worker",
            recipient_refs=("open_admin",),
            send=send,
            request_id_factory=_request_id,
        )
    )

    assert result["status_counts"] == {"failed": 1}
    record = next(body for name, body in bridge.calls if name == "record")
    assert record["outcomes"] == (
        {
            "recipient_ref": "open_admin",
            "status": "failed",
            "reason_code": "send_error_timeouterror",
        },
    )


def _canary_claim() -> dict[str, Any]:
    canary = {
        "schema_version": 1,
        "suite": "wp070-canary",
        "canary_id": "sha256:" + "1" * 64,
        "recipient_id_hash": "sha256:" + "2" * 64,
        "authorization_receipt_hash": "sha256:" + "3" * 64,
    }
    return {
        **_claim(),
        "target_delivery_id": "delivery-" + "d" * 64,
        "event_id": "sha256:f3e5720d26218cb5ee77036cbb343519e3bbd7c556c1871129ee968a8f4aed2b",
        "attempt_no": 1,
        "payload": {
            "text": "WP070 authorized Telegram canary.",
            "project_id": "sha256:14b3611b89e7ebcf11e0131b6bcdb24c6ef27faa57f9d23f3c8338259fa4c0cd",
        },
        "successful_recipient_refs": [],
        "open_recipient_refs": [],
        "canary": canary,
    }


class FakeCanaryBridge(FakeBridge):
    def __init__(self) -> None:
        super().__init__()
        self.spool_empty = True
        self.claim_batches = [[_canary_claim()], []]
        recipient_hash = "sha256:" + "2" * 64
        self.register_result = {
            "ok": True,
            "recipients": [{"recipient_ref": recipient_hash, "state": "pending"}],
        }
        self.record_result = {
            "ok": True,
            "recipients": [{"recipient_ref": recipient_hash, "state": "delivered"}],
        }

    async def provider_v2_spool_is_empty(self) -> bool:
        self.calls.append(("spool-gate", {}))
        return self.spool_empty

    async def claim_provider_v2(self, worker_id: str, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append(("claim", {"worker_id": worker_id, **kwargs}))
        if not self.claim_batches:
            raise AssertionError("unexpected canary claim")
        return self.claim_batches.pop(0)


def _canary() -> dict[str, Any]:
    return dict(_canary_claim()["canary"])


def test_provider_v2_canary_delivers_once_and_requires_terminal_second_claim() -> None:
    bridge = FakeCanaryBridge()
    raw_message_ref = "telegram-message-7788"
    sends: list[str] = []

    async def send(_claim: Mapping[str, Any], recipient_ref: str) -> str:
        sends.append(recipient_ref)
        return raw_message_ref

    result = asyncio.run(
        provider_worker.dispatch_provider_v2_canary(
            bridge,  # type: ignore[arg-type]
            worker_id="teebotus-worker",
            canary=_canary(),
            send=send,
            request_id_factory=_request_id,
        )
    )

    expected_hash = "sha256:" + hashlib.sha256(raw_message_ref.encode()).hexdigest()
    assert result == {
        "ok": True,
        "provider_call": True,
        "delivery_state": "delivered",
        "event_id": _canary_claim()["event_id"],
        "target_delivery_id": "delivery-" + "d" * 64,
        "recipient_id_hash": "sha256:" + "2" * 64,
        "external_message_ref_hash": expected_hash,
    }
    assert raw_message_ref not in json.dumps(result, sort_keys=True)
    assert sends == ["sha256:" + "2" * 64]
    assert [name for name, _body in bridge.calls] == [
        "spool-gate",
        "heartbeat",
        "claim",
        "register",
        "renew",
        "record",
        "complete",
        "claim",
    ]
    claims = [body for name, body in bridge.calls if name == "claim"]
    assert all(body["limit"] == 1 and body["canary"] == _canary() for body in claims)
    record = next(body for name, body in bridge.calls if name == "record")
    assert record["outcomes"] == (
        {
            "recipient_ref": "sha256:" + "2" * 64,
            "status": "delivered",
            "message_ref_key": raw_message_ref,
        },
    )
    complete = next(body for name, body in bridge.calls if name == "complete")
    assert complete["outcome"] == "delivered"


def test_provider_v2_canary_rejects_invalid_claim_token_before_registration() -> None:
    bridge = FakeCanaryBridge()
    bridge.claim_batches = [[{**_canary_claim(), "claim_token": ""}], []]

    with pytest.raises(provider_worker.ProviderV2WorkerError, match="claim_token is invalid"):
        asyncio.run(
            provider_worker.dispatch_provider_v2_canary(
                bridge,  # type: ignore[arg-type]
                worker_id="teebotus-worker",
                canary=_canary(),
                send=lambda _claim, _recipient: "telegram-message-7788",
                request_id_factory=_request_id,
            )
        )
    assert not any(name == "register" for name, _body in bridge.calls)


def test_provider_v2_canary_blocks_before_heartbeat_or_claim_when_spool_is_not_empty(
) -> None:
    bridge = FakeCanaryBridge()
    bridge.spool_empty = False
    sends = 0

    async def send(_claim: Mapping[str, Any], _recipient_ref: str) -> str:
        nonlocal sends
        sends += 1
        return "telegram-message-7788"

    with pytest.raises(
        provider_worker.ProviderV2WorkerError,
        match="callback spool is not empty",
    ):
        asyncio.run(
            provider_worker.dispatch_provider_v2_canary(
                bridge,  # type: ignore[arg-type]
                worker_id="teebotus-worker",
                canary=_canary(),
                send=send,
                request_id_factory=_request_id,
            )
        )

    assert sends == 0
    assert [name for name, _body in bridge.calls] == ["spool-gate"]


@pytest.mark.parametrize("send_result", [None, ""])
def test_provider_v2_canary_empty_message_ref_is_possible_duplicate(send_result: object) -> None:
    bridge = FakeCanaryBridge()
    bridge.record_result["recipients"][0]["state"] = "possible_duplicate"
    bridge.complete_result["state"] = "possible_duplicate"
    sends = 0

    async def send(_claim: Mapping[str, Any], _recipient_ref: str) -> object:
        nonlocal sends
        sends += 1
        return send_result

    result = asyncio.run(
        provider_worker.dispatch_provider_v2_canary(
            bridge,  # type: ignore[arg-type]
            worker_id="teebotus-worker",
            canary=_canary(),
            send=send,
            request_id_factory=_request_id,
        )
    )

    assert result["ok"] is False
    assert result["delivery_state"] == "possible_duplicate"
    assert result["external_message_ref_hash"] == ""
    assert sends == 1
    record = next(body for name, body in bridge.calls if name == "record")
    assert record["outcomes"] == (
        {
            "recipient_ref": "sha256:" + "2" * 64,
            "status": "possible_duplicate",
            "possible_duplicate": True,
            "reason_code": "missing_message_reference",
        },
    )


def test_provider_v2_canary_send_exception_is_recorded_without_second_send() -> None:
    bridge = FakeCanaryBridge()
    bridge.record_result["recipients"][0]["state"] = "possible_duplicate"
    bridge.complete_result["state"] = "possible_duplicate"
    sends = 0

    async def send(_claim: Mapping[str, Any], _recipient_ref: str) -> str:
        nonlocal sends
        sends += 1
        raise TimeoutError("uncertain Telegram result")

    result = asyncio.run(
        provider_worker.dispatch_provider_v2_canary(
            bridge,  # type: ignore[arg-type]
            worker_id="teebotus-worker",
            canary=_canary(),
            send=send,
            request_id_factory=_request_id,
        )
    )

    assert result["delivery_state"] == "possible_duplicate"
    assert sends == 1
    assert [name for name, _body in bridge.calls].count("renew") == 1
    assert [name for name, _body in bridge.calls].count("record") == 1
    assert [name for name, _body in bridge.calls].count("complete") == 1
