from __future__ import annotations

import asyncio
import hashlib
import json
import socketserver
import struct
import threading
from pathlib import Path
from typing import Any

import pytest

from TeeBotus.history_dispatcher_bridge import (
    PROVIDER_API_SCHEMA_VERSION,
    PROVIDER_V2_OPERATIONS,
    TEEBOTUS_CAPABILITY_V2,
    CallbackSpool,
    HistoryDispatcherBridge,
    HistoryDispatcherClient,
    HistoryDispatcherProtocolError,
    ProviderCallbackSpool,
)
from TeeBotus.runtime.accounts import StaticSecretProvider


FIXTURE = Path(__file__).parent / "fixtures" / "provider-v2" / "contract.json"


def _provider_spool(tmp_path: Path) -> ProviderCallbackSpool:
    return ProviderCallbackSpool(
        tmp_path / "provider-spool",
        secret_provider=StaticSecretProvider(b"k" * 32),
        instance_name="TeeBotus_Logger",
    )


class _RequestCaptureHandler(socketserver.StreamRequestHandler):
    requests: list[dict[str, Any]] = []

    def handle(self) -> None:
        raw_size = self.rfile.read(4)
        if len(raw_size) != 4:
            return
        size = struct.unpack("!I", raw_size)[0]
        request = json.loads(self.rfile.read(size).decode("utf-8"))
        self.__class__.requests.append(request)
        if request["operation"] == "provider.v2.claim":
            data: dict[str, Any] = {
                "ok": True,
                "schema_version": 2,
                "claims": [],
            }
        else:
            data = {"ok": True}
        response = json.dumps(
            {"ok": True, "data": data},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        self.wfile.write(struct.pack("!I", len(response)) + response)


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def _server(tmp_path: Path) -> tuple[_Server, threading.Thread, Path]:
    socket_path = tmp_path / "runtime" / "control.sock"
    socket_path.parent.mkdir(parents=True)
    _RequestCaptureHandler.requests = []
    server = _Server(str(socket_path), _RequestCaptureHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, socket_path


def test_provider_v2_fixture_matches_dispatcher_contract_and_is_secret_free() -> None:
    assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == (
        "0fdcad612e3198f68d42dbdc746dc18ac419c8a1c09de7b31dd1a2f5c542786a"
    )
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))

    assert fixture["schema_version"] == PROVIDER_API_SCHEMA_VERSION == 2
    assert tuple(fixture["operations"]) == PROVIDER_V2_OPERATIONS
    assert fixture["capability"] == TEEBOTUS_CAPABILITY_V2
    rendered = json.dumps(fixture, ensure_ascii=False, sort_keys=True)
    for forbidden in ("bot_token", "chat_id", "123456789:", "-1001234567890"):
        assert forbidden not in rendered


def _canary() -> dict[str, object]:
    return {
        "schema_version": 1,
        "suite": "wp070-canary",
        "canary_id": "sha256:" + "1" * 64,
        "recipient_id_hash": "sha256:" + "2" * 64,
        "authorization_receipt_hash": "sha256:" + "3" * 64,
    }


def test_client_preserves_explicit_provider_request_id(tmp_path: Path) -> None:
    server, thread, socket_path = _server(tmp_path)
    try:
        client = HistoryDispatcherClient(socket_path)
        response = client.request(
            "provider.v2.claim",
            {
                "target_id": "telegram",
                "provider_id": "teebotus",
                "worker_id": "teebotus-worker",
                "capability_version": TEEBOTUS_CAPABILITY_V2,
            },
            request_id="stable-claim-request",
        )

        assert response["ok"] is True
        assert _RequestCaptureHandler.requests == [
            {
                "protocol_version": 2,
                "request_id": "stable-claim-request",
                "operation": "provider.v2.claim",
                "body": {
                    "target_id": "telegram",
                    "provider_id": "teebotus",
                    "worker_id": "teebotus-worker",
                    "capability_version": TEEBOTUS_CAPABILITY_V2,
                },
            }
        ]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


class _RecordingClient:
    def __init__(self, responses: list[object]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, dict[str, Any], str | None]] = []

    async def request_async(
        self,
        operation: str,
        body: dict[str, Any] | None = None,
        *,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        self.calls.append((operation, dict(body or {}), request_id))
        if not self.responses:
            raise AssertionError("unexpected provider request")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        assert isinstance(response, dict)
        return response


def _claim_response() -> dict[str, Any]:
    return {
        "ok": True,
        "data": {
            "ok": True,
            "schema_version": 2,
            "claims": [
                {
                    "target_delivery_id": "target_0001",
                    "route_plan_id": "route_0001",
                    "event_id": "evt_0001",
                    "target_id": "telegram",
                    "provider_id": "teebotus",
                    "provider_schema_version": 1,
                    "binding": {
                        "schema_version": 1,
                        "provider": "teebotus",
                        "bridge_capability": TEEBOTUS_CAPABILITY_V2,
                    },
                    "attempt_no": 1,
                    "worker_id": "teebotus-worker",
                    "capability_version": TEEBOTUS_CAPABILITY_V2,
                    "claim_token": "token_" + "a" * 40,
                    "claim_expires_at": "2026-07-30T21:00:00Z",
                    "payload": {"text": "Visible result"},
                    "successful_recipient_refs": [],
                    "open_recipient_refs": [],
                }
            ],
        },
    }


def test_bridge_provider_v2_claim_uses_fixed_provider_capability_and_request_id(
    tmp_path: Path,
) -> None:
    client = _RecordingClient([_claim_response()])
    bridge = HistoryDispatcherBridge(
        client,  # type: ignore[arg-type]
        CallbackSpool(tmp_path / "legacy-spool"),
        provider_spool=_provider_spool(tmp_path),
    )

    claims = asyncio.run(
        bridge.claim_provider_v2(
            "teebotus-worker",
            limit=20,
            lease_seconds=120,
            request_id="claim-request-1",
        )
    )

    assert len(claims) == 1
    assert claims[0]["claim_token"].startswith("token_")
    assert client.calls == [
        (
            "provider.v2.claim",
            {
                "target_id": "telegram",
                "provider_id": "teebotus",
                "worker_id": "teebotus-worker",
                "capability_version": TEEBOTUS_CAPABILITY_V2,
                "limit": 20,
                "lease_seconds": 120,
            },
            "claim-request-1",
        )
    ]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("attempt_no", True),
        ("attempt_no", 1.0),
        ("attempt_no", "1"),
        ("provider_schema_version", True),
        ("provider_schema_version", 1.0),
        ("provider_schema_version", "1"),
    ],
)
def test_bridge_provider_v2_rejects_malformed_claim_schema_fields(
    tmp_path: Path,
    field: str,
    value: object,
) -> None:
    response = _claim_response()
    response["data"]["claims"][0][field] = value
    client = _RecordingClient([response])
    bridge = HistoryDispatcherBridge(
        client,  # type: ignore[arg-type]
        CallbackSpool(tmp_path / "legacy-spool"),
        provider_spool=_provider_spool(tmp_path),
    )

    with pytest.raises(HistoryDispatcherProtocolError, match="schema|attempt_no"):
        asyncio.run(
            bridge.claim_provider_v2(
                "teebotus-worker",
                request_id="bad-claim",
            )
        )


def test_bridge_provider_v2_rejects_malformed_binding_schema_version(
    tmp_path: Path,
) -> None:
    response = _claim_response()
    response["data"]["claims"][0]["binding"]["schema_version"] = "1"
    client = _RecordingClient([response])
    bridge = HistoryDispatcherBridge(
        client,  # type: ignore[arg-type]
        CallbackSpool(tmp_path / "legacy-spool"),
        provider_spool=_provider_spool(tmp_path),
    )

    with pytest.raises(HistoryDispatcherProtocolError, match="binding schema"):
        asyncio.run(
            bridge.claim_provider_v2(
                "teebotus-worker",
                request_id="bad-binding",
            )
        )


def test_bridge_provider_v2_claim_maps_and_validates_exact_canary(tmp_path: Path) -> None:
    response = _claim_response()
    claim = response["data"]["claims"][0]
    claim["event_id"] = "sha256:f3e5720d26218cb5ee77036cbb343519e3bbd7c556c1871129ee968a8f4aed2b"
    claim["payload"]["project_id"] = (
        "sha256:14b3611b89e7ebcf11e0131b6bcdb24c6ef27faa57f9d23f3c8338259fa4c0cd"
    )
    claim["canary"] = _canary()
    client = _RecordingClient([response])
    bridge = HistoryDispatcherBridge(
        client,  # type: ignore[arg-type]
        CallbackSpool(tmp_path / "legacy-spool"),
        provider_spool=_provider_spool(tmp_path),
    )

    claims = asyncio.run(
        bridge.claim_provider_v2(
            "teebotus-worker",
            limit=1,
            canary=_canary(),
            request_id="canary-claim-1",
        )
    )

    assert claims == [claim]
    assert client.calls[0][1] == json.loads(
        json.dumps(json.loads(FIXTURE.read_text(encoding="utf-8"))["canary_claim"]["request"])
    )


@pytest.mark.parametrize(
    "mutation",
    [
        lambda value: {**value, "extra": "forbidden"},
        lambda value: {**value, "schema_version": True},
        lambda value: {**value, "suite": "other"},
        lambda value: {**value, "recipient_id_hash": "sha256:" + "A" * 64},
    ],
)
def test_bridge_provider_v2_rejects_malformed_canary_before_claim(
    tmp_path: Path,
    mutation,
) -> None:
    client = _RecordingClient([])
    bridge = HistoryDispatcherBridge(
        client,  # type: ignore[arg-type]
        CallbackSpool(tmp_path / "legacy-spool"),
        provider_spool=_provider_spool(tmp_path),
    )

    with pytest.raises(HistoryDispatcherProtocolError, match="canary"):
        asyncio.run(
            bridge.claim_provider_v2(
                "worker",
                limit=1,
                canary=mutation(_canary()),
                request_id="bad-canary",
            )
        )

    assert client.calls == []


@pytest.mark.parametrize(
    "mutation",
    [
        lambda response: response["data"]["claims"].append(response["data"]["claims"][0].copy()),
        lambda response: response["data"]["claims"][0]["canary"].update({"extra": "forbidden"}),
        lambda response: response["data"]["claims"][0]["canary"].update(
            {"authorization_receipt_hash": "sha256:" + "4" * 64}
        ),
        lambda response: response["data"]["claims"][0].update({"event_id": "sha256:" + "5" * 64}),
        lambda response: response["data"]["claims"][0]["payload"].update(
            {"project_id": "sha256:" + "6" * 64}
        ),
        lambda response: response["data"]["claims"][0].update(
            {"open_recipient_refs": ["sha256:" + "2" * 64]}
        ),
    ],
)
def test_bridge_provider_v2_rejects_mismatched_canary_claim(
    tmp_path: Path,
    mutation,
) -> None:
    response = _claim_response()
    claim = response["data"]["claims"][0]
    claim["event_id"] = "sha256:f3e5720d26218cb5ee77036cbb343519e3bbd7c556c1871129ee968a8f4aed2b"
    claim["payload"]["project_id"] = (
        "sha256:14b3611b89e7ebcf11e0131b6bcdb24c6ef27faa57f9d23f3c8338259fa4c0cd"
    )
    claim["canary"] = _canary()
    mutation(response)
    client = _RecordingClient([response])
    bridge = HistoryDispatcherBridge(
        client,  # type: ignore[arg-type]
        CallbackSpool(tmp_path / "legacy-spool"),
        provider_spool=_provider_spool(tmp_path),
    )

    with pytest.raises(HistoryDispatcherProtocolError, match="canary"):
        asyncio.run(
            bridge.claim_provider_v2(
                "teebotus-worker",
                limit=1,
                canary=_canary(),
                request_id="mismatched-canary",
            )
        )


def test_bridge_provider_v2_rejects_wrong_schema_and_provider(tmp_path: Path) -> None:
    wrong_schema = _claim_response()
    wrong_schema["data"]["schema_version"] = 3
    wrong_provider = _claim_response()
    wrong_provider["data"]["claims"][0]["provider_id"] = "history_dispatcher"
    client = _RecordingClient([wrong_schema, wrong_provider])
    bridge = HistoryDispatcherBridge(
        client,  # type: ignore[arg-type]
        CallbackSpool(tmp_path / "legacy-spool"),
        provider_spool=_provider_spool(tmp_path),
    )

    with pytest.raises(HistoryDispatcherProtocolError, match="schema"):
        asyncio.run(bridge.claim_provider_v2("worker", request_id="wrong-schema"))
    with pytest.raises(HistoryDispatcherProtocolError, match="provider"):
        asyncio.run(bridge.claim_provider_v2("worker", request_id="wrong-provider"))


def test_bridge_provider_v2_register_record_complete_and_heartbeat(tmp_path: Path) -> None:
    client = _RecordingClient(
        [
            {"ok": True, "data": {"ok": True, "schema_version": 2, "recipients": []}},
            {"ok": True, "data": {"ok": True, "schema_version": 2, "recipients": []}},
            {"ok": True, "data": {"ok": True, "schema_version": 2, "state": "delivered"}},
            {"ok": True, "data": {"ok": True, "schema_version": 2}},
        ]
    )
    bridge = HistoryDispatcherBridge(
        client,  # type: ignore[arg-type]
        CallbackSpool(tmp_path / "legacy-spool"),
        provider_spool=_provider_spool(tmp_path),
    )
    token = "token_" + "b" * 40

    asyncio.run(
        bridge.register_provider_v2_recipients(
            target_delivery_id="target_0001",
            worker_id="worker",
            claim_token=token,
            recipient_refs=("status_admin_primary",),
            request_id="register-1",
        )
    )
    asyncio.run(
        bridge.record_provider_v2_recipients(
            target_delivery_id="target_0001",
            worker_id="worker",
            claim_token=token,
            outcomes=(
                {
                    "recipient_ref": "status_admin_primary",
                    "status": "accepted",
                },
            ),
            request_id="record-1",
        )
    )
    completed = asyncio.run(
        bridge.complete_provider_v2_claim(
            target_delivery_id="target_0001",
            worker_id="worker",
            claim_token=token,
            request_id="complete-1",
        )
    )
    asyncio.run(
        bridge.heartbeat_provider_v2(
            worker_id="worker",
            state="idle",
            details={"queue_depth": 0},
            request_id="heartbeat-1",
        )
    )

    assert completed["state"] == "delivered"
    assert [call[0] for call in client.calls] == [
        "provider.v2.register_recipients",
        "provider.v2.record_recipients",
        "provider.v2.complete",
        "provider.v2.heartbeat",
    ]
    assert client.calls[-1][1]["provider_id"] == "teebotus"
    assert client.calls[-1][1]["capability_version"] == TEEBOTUS_CAPABILITY_V2


@pytest.mark.parametrize("schema_version", [1, True, 2.0, "2"])
def test_bridge_provider_v2_rejects_wrong_mutation_response_schema(
    tmp_path: Path,
    schema_version: object,
) -> None:
    client = _RecordingClient([
        {"ok": True, "data": {"ok": True, "schema_version": schema_version}}
    ])
    bridge = HistoryDispatcherBridge(
        client,  # type: ignore[arg-type]
        CallbackSpool(tmp_path / "legacy-spool"),
        provider_spool=_provider_spool(tmp_path),
    )

    with pytest.raises(HistoryDispatcherProtocolError, match="schema mismatch"):
        asyncio.run(
            bridge.heartbeat_provider_v2(
                worker_id="worker",
                state="idle",
                details={},
                request_id="bad-response-schema",
            )
        )


def test_provider_callback_spool_is_encrypted_and_replays_exact_request(
    tmp_path: Path,
) -> None:
    unavailable = HistoryDispatcherProtocolError("temporarily unavailable")
    client = _RecordingClient(
        [
            unavailable,
            {"ok": True, "data": {"ok": True, "schema_version": 2, "recipients": []}},
        ]
    )
    provider_spool = _provider_spool(tmp_path)
    bridge = HistoryDispatcherBridge(
        client,  # type: ignore[arg-type]
        CallbackSpool(tmp_path / "legacy-spool"),
        provider_spool=provider_spool,
    )
    token = "token_" + "c" * 40

    result = asyncio.run(
        bridge.record_provider_v2_recipients(
            target_delivery_id="target_0001",
            worker_id="worker",
            claim_token=token,
            outcomes=(
                {
                    "recipient_ref": "status_admin_primary",
                    "status": "accepted",
                },
            ),
            request_id="record-stable-1",
        )
    )
    assert result["spooled"] is True
    events = provider_spool.events()
    assert len(events) == 1
    path, envelope = events[0]
    assert token.encode("utf-8") not in path.read_bytes()
    assert envelope["operation"] == "provider.v2.record_recipients"
    assert envelope["request_id"] == "record-stable-1"
    assert envelope["body"]["claim_token"] == token

    flushed = asyncio.run(bridge.flush_provider_v2_spool())

    assert flushed == {"delivered": 1, "failed": 0}
    assert provider_spool.events() == []
    assert client.calls[0] == client.calls[1]


def test_provider_callback_spool_allows_reentrant_enqueue_under_flush_lock(
    tmp_path: Path,
) -> None:
    provider_spool = _provider_spool(tmp_path)

    with provider_spool.flush_lock():
        provider_spool.enqueue({
            "operation": "provider.v2.complete",
            "request_id": "reentrant-enqueue",
            "body": {"target_delivery_id": "target", "worker_id": "worker"},
        })

    assert len(provider_spool.events()) == 1


def test_provider_callback_spool_rejects_symlinked_lock(tmp_path: Path) -> None:
    provider_spool = _provider_spool(tmp_path)
    lock_target = tmp_path / "lock-target"
    lock_target.write_text("", encoding="utf-8")
    lock_path = provider_spool.root / ".ProviderCallbackSpool.lock"
    lock_path.unlink()
    lock_path.symlink_to(lock_target)

    with pytest.raises(ValueError, match="lock is unsafe"):
        with provider_spool.flush_lock():
            pass


def test_provider_callback_spool_rejects_symlinked_root_parent(tmp_path: Path) -> None:
    real_parent = tmp_path / "real-parent"
    real_parent.mkdir()
    linked_parent = tmp_path / "linked-parent"
    linked_parent.symlink_to(real_parent, target_is_directory=True)

    with pytest.raises(ValueError, match="spool root path contains a symlink"):
        ProviderCallbackSpool(
            linked_parent / "spool",
            secret_provider=StaticSecretProvider(b"k" * 32),
            instance_name="TeeBotus_Logger",
        )


def test_provider_callback_spool_discard_rejects_paths_outside_root_and_lock(
    tmp_path: Path,
) -> None:
    provider_spool = _provider_spool(tmp_path)
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"must remain")

    with pytest.raises(ValueError, match="discard path is unsafe"):
        provider_spool.discard(outside)
    with pytest.raises(ValueError, match="discard path is unsafe"):
        provider_spool.discard(
            provider_spool.root / ".ProviderCallbackSpool.lock"
        )

    assert outside.read_bytes() == b"must remain"


def test_provider_callback_flush_stays_blocked_when_batch_limit_leaves_pending_file(tmp_path: Path) -> None:
    provider_spool = _provider_spool(tmp_path)
    token = "token_" + "d" * 40
    for index in range(101):
        provider_spool.enqueue({
            "operation": "provider.v2.complete",
            "request_id": f"complete-{index}",
            "body": {
                "target_delivery_id": f"target_{index:04d}",
                "worker_id": "worker",
                "claim_token": token,
                "retry_after_seconds": 0,
            },
        })
    client = _RecordingClient([
        {"ok": True, "data": {"ok": True, "schema_version": 2}}
        for _index in range(100)
    ])
    bridge = HistoryDispatcherBridge(
        client,  # type: ignore[arg-type]
        CallbackSpool(tmp_path / "legacy-spool"),
        provider_spool=provider_spool,
    )

    result = asyncio.run(bridge.flush_provider_v2_spool())

    assert result == {"delivered": 100, "failed": 1}
    assert len(list(provider_spool.root.glob("*.bin"))) == 1


def test_provider_callback_flush_completion_gate_does_not_use_path_glob(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider_spool = _provider_spool(tmp_path)
    provider_spool.enqueue({
        "operation": "provider.v2.complete",
        "request_id": "completion-gate",
        "body": {"target_delivery_id": "target", "worker_id": "worker"},
    })
    client = _RecordingClient([{"ok": True, "data": {"ok": True, "schema_version": 2}}])
    bridge = HistoryDispatcherBridge(
        client,  # type: ignore[arg-type]
        CallbackSpool(tmp_path / "legacy-spool"),
        provider_spool=provider_spool,
    )
    monkeypatch.setattr(
        Path,
        "glob",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("glob")
        ),
    )

    assert asyncio.run(bridge.flush_provider_v2_spool()) == {
        "delivered": 1,
        "failed": 0,
    }


def test_provider_callback_spool_scan_does_not_depend_on_unbounded_path_glob(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider_spool = _provider_spool(tmp_path)
    valid = provider_spool.enqueue({
        "operation": "provider.v2.complete",
        "request_id": "bounded-scan",
        "body": {"target_delivery_id": "target", "worker_id": "worker"},
    })
    monkeypatch.setattr(Path, "glob", lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("glob")))

    events = provider_spool.events()

    assert len(events) == 1
    assert events[0][0] == valid


def test_provider_callback_spool_reader_does_not_depend_on_unbounded_path_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider_spool = _provider_spool(tmp_path)
    valid = provider_spool.enqueue({
        "operation": "provider.v2.complete",
        "request_id": "fd-read",
        "body": {"target_delivery_id": "target", "worker_id": "worker"},
    })
    monkeypatch.setattr(
        Path,
        "read_bytes",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("read_bytes")
        ),
    )

    events = provider_spool.events()

    assert len(events) == 1
    assert events[0][0] == valid


def test_provider_callback_spool_temp_writer_does_not_use_path_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider_spool = _provider_spool(tmp_path)
    monkeypatch.setattr(
        Path,
        "open",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("Path.open")
        ),
    )

    path = provider_spool.enqueue({
        "operation": "provider.v2.complete",
        "request_id": "exclusive-write",
        "body": {"target_delivery_id": "target", "worker_id": "worker"},
    })

    assert path.exists()


def test_provider_callback_flush_stays_blocked_on_tampered_file(tmp_path: Path) -> None:
    provider_spool = _provider_spool(tmp_path)
    tampered = provider_spool.root / "tampered.bin"
    tampered.write_bytes(b"not-an-encrypted-callback")
    client = _RecordingClient([])
    bridge = HistoryDispatcherBridge(
        client,  # type: ignore[arg-type]
        CallbackSpool(tmp_path / "legacy-spool"),
        provider_spool=provider_spool,
    )

    result = asyncio.run(bridge.flush_provider_v2_spool())

    assert result == {"delivered": 0, "failed": 1}
    assert tampered.exists()


@pytest.mark.parametrize("spool_state", ["pending", "tampered"])
def test_provider_callback_spool_empty_gate_is_read_only_and_fail_closed(
    tmp_path: Path,
    spool_state: str,
) -> None:
    provider_spool = _provider_spool(tmp_path)
    if spool_state == "pending":
        provider_spool.enqueue({
            "operation": "provider.v2.complete",
            "request_id": "complete-pending",
            "body": {
                "target_delivery_id": "target_pending",
                "worker_id": "worker",
                "claim_token": "token_" + "e" * 40,
                "retry_after_seconds": 0,
            },
        })
    else:
        (provider_spool.root / "tampered.bin").write_bytes(
            b"not-an-encrypted-callback"
        )
    before = {
        path.name: path.read_bytes()
        for path in provider_spool.root.iterdir()
    }
    client = _RecordingClient([])
    bridge = HistoryDispatcherBridge(
        client,  # type: ignore[arg-type]
        CallbackSpool(tmp_path / "legacy-spool"),
        provider_spool=provider_spool,
    )

    assert asyncio.run(bridge.provider_v2_spool_is_empty()) is False
    assert {
        path.name: path.read_bytes()
        for path in provider_spool.root.iterdir()
    } == before
    assert client.calls == []
