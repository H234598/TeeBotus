from __future__ import annotations

import asyncio
import json
import socketserver
import struct
import threading
import time
from pathlib import Path

import pytest

from TeeBotus.history_dispatcher_bridge import (
    CallbackSpool,
    HistoryDispatcherBridge,
    HistoryDispatcherClient,
)


class _Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        raw_size = self.rfile.read(4)
        if len(raw_size) != 4:
            return
        size = struct.unpack("!I", raw_size)[0]
        request = json.loads(self.rfile.read(size).decode("utf-8"))
        operation = request["operation"]
        if operation == "status.get":
            data = {"service": "history-dispatcher", "ok": True}
        else:
            data = {"ok": True, "event_id": request.get("body", {}).get("event_id", "")}
        response = json.dumps({"ok": True, "data": data}, separators=(",", ":")).encode("utf-8")
        self.wfile.write(struct.pack("!I", len(response)) + response)


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def _dispatcher(tmp_path: Path) -> tuple[_Server, threading.Thread]:
    path = tmp_path / "runtime/control.sock"
    path.parent.mkdir(parents=True)
    server = _Server(str(path), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    for _ in range(100):
        if path.exists():
            break
        time.sleep(0.01)
    return server, thread


def test_bridge_async_status_and_receipt_round_trip(tmp_path: Path) -> None:
    server, thread = _dispatcher(tmp_path)
    bridge = HistoryDispatcherBridge(
        HistoryDispatcherClient(tmp_path / "runtime/control.sock"),
        CallbackSpool(tmp_path / "spool"),
    )

    async def run() -> None:
        status = await bridge.status()
        assert status["service"] == "history-dispatcher"
        receipt = await bridge.record_delivery({
            "event_id": "event-1",
            "item_id": "item-1",
            "recipient_id": "recipient-1",
            "event_type": "delivered",
        })
        assert receipt["ok"] is True

    asyncio.run(run())
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


def test_bridge_spools_when_dispatcher_is_unavailable(tmp_path: Path) -> None:
    spool = CallbackSpool(tmp_path / "spool")
    bridge = HistoryDispatcherBridge(
        HistoryDispatcherClient(tmp_path / "missing.sock", timeout_seconds=0.25),
        spool,
    )

    async def run() -> None:
        result = await bridge.record_delivery({
            "event_id": "event-2",
            "item_id": "item-2",
            "recipient_id": "recipient-2",
            "event_type": "read",
        })
        assert result["spooled"] is True

    asyncio.run(run())
    assert len(spool.events()) == 1


def test_bridge_spools_application_level_dispatcher_rejection(tmp_path: Path) -> None:
    spool = CallbackSpool(tmp_path / "spool")

    class RejectingClient:
        async def request_async(self, _operation: str, _body: object) -> dict[str, object]:
            return {"ok": False, "error": "temporarily unavailable"}

    bridge = HistoryDispatcherBridge(RejectingClient(), spool)  # type: ignore[arg-type]
    result = asyncio.run(
        bridge.record_delivery({"event_id": "event-rejected", "item_id": "item", "event_type": "sent"})
    )

    assert result == {
        "ok": False,
        "spooled": True,
        "event_id": "event-rejected",
        "error": "temporarily unavailable",
    }
    assert len(spool.events()) == 1


def test_callback_spool_persists_generated_event_id(tmp_path: Path) -> None:
    spool = CallbackSpool(tmp_path / "spool")

    path = spool.enqueue({"item_id": "item-3", "recipient_id": "recipient-3", "event_type": "sent"})

    events = spool.events()
    assert len(events) == 1
    assert events[0][0] == path
    assert events[0][1]["event_id"] == path.stem


def test_callback_spool_rejects_symlinked_root(tmp_path: Path) -> None:
    real_root = tmp_path / "real-spool"
    real_root.mkdir()
    symlink_root = tmp_path / "spool"
    symlink_root.symlink_to(real_root, target_is_directory=True)

    with pytest.raises(ValueError, match="spool root must not be a symlink"):
        CallbackSpool(symlink_root)


def test_callback_spool_rejects_symlinked_root_parent(tmp_path: Path) -> None:
    real_parent = tmp_path / "real-parent"
    real_parent.mkdir()
    linked_parent = tmp_path / "linked-parent"
    linked_parent.symlink_to(real_parent, target_is_directory=True)

    with pytest.raises(ValueError, match="spool root path contains a symlink"):
        CallbackSpool(linked_parent / "spool")

    broken_parent = tmp_path / "broken-parent"
    broken_parent.symlink_to(tmp_path / "missing-parent", target_is_directory=True)
    with pytest.raises(ValueError, match="spool root path contains a symlink"):
        CallbackSpool(broken_parent / "spool")


def test_callback_spool_rejects_symlinked_lock(tmp_path: Path) -> None:
    spool = CallbackSpool(tmp_path / "spool")
    lock_target = tmp_path / "lock-target"
    lock_target.write_text("", encoding="utf-8")
    (spool.root / ".CallbackSpool.lock").symlink_to(lock_target)

    with pytest.raises(ValueError, match="lock is unsafe"):
        with spool.flush_lock():
            pass


def test_callback_spool_does_not_overwrite_conflicting_event_id(tmp_path: Path) -> None:
    spool = CallbackSpool(tmp_path / "spool")
    path = spool.enqueue({"event_id": "same-event", "event_type": "sent"})

    assert spool.enqueue({"event_id": "same-event", "event_type": "sent"}) == path
    with pytest.raises(ValueError, match="different payload"):
        spool.enqueue({"event_id": "same-event", "event_type": "delivered"})
    assert path.read_text(encoding="utf-8") == '{"event_id":"same-event","event_type":"sent"}'


def test_callback_spool_discard_rejects_paths_outside_root_and_lock(tmp_path: Path) -> None:
    spool = CallbackSpool(tmp_path / "spool")
    outside = tmp_path / "outside.json"
    outside.write_text("must remain", encoding="utf-8")

    with pytest.raises(ValueError, match="discard path is unsafe"):
        spool.discard(outside)
    with pytest.raises(ValueError, match="discard path is unsafe"):
        spool.discard(spool.root / ".CallbackSpool.lock")

    assert outside.read_text(encoding="utf-8") == "must remain"


def test_callback_spool_skips_invalid_files_without_starving_valid_batch_entries(tmp_path: Path) -> None:
    spool = CallbackSpool(tmp_path / "spool")
    for index in range(100):
        (spool.root / f"000-invalid-{index:03d}.json").write_text("{broken", encoding="utf-8")
    valid = spool.enqueue({"event_id": "999-valid", "item_id": "item", "event_type": "delivered"})

    events = spool.events(limit=100)

    assert events == [(valid, {"event_id": "999-valid", "item_id": "item", "event_type": "delivered"})]


def test_callback_spool_scan_does_not_depend_on_unbounded_path_glob(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spool = CallbackSpool(tmp_path / "spool")
    valid = spool.enqueue({"event_id": "event-bounded", "event_type": "delivered"})
    monkeypatch.setattr(Path, "glob", lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("glob")))

    assert spool.events() == [(valid, {"event_id": "event-bounded", "event_type": "delivered"})]


def test_callback_spool_reader_does_not_depend_on_unbounded_path_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spool = CallbackSpool(tmp_path / "spool")
    valid = spool.enqueue({"event_id": "event-fd-read", "event_type": "delivered"})
    monkeypatch.setattr(
        Path,
        "read_bytes",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("read_bytes")
        ),
    )
    monkeypatch.setattr(
        Path,
        "read_text",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("read_text")
        ),
    )

    assert spool.events() == [
        (valid, {"event_id": "event-fd-read", "event_type": "delivered"})
    ]


def test_callback_spool_temp_writer_does_not_use_path_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spool = CallbackSpool(tmp_path / "spool")
    monkeypatch.setattr(
        Path,
        "open",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("Path.open")
        ),
    )

    path = spool.enqueue({"event_id": "event-exclusive-write", "event_type": "sent"})

    assert path.exists()


def test_bridge_keeps_spooled_event_when_inner_dispatcher_result_fails(tmp_path: Path) -> None:
    spool = CallbackSpool(tmp_path / "spool")

    class InnerFailureClient:
        async def request_async(self, _operation: str, _body: object) -> dict[str, object]:
            return {"ok": True, "data": {"ok": False, "error": "missing item"}}

    bridge = HistoryDispatcherBridge(InnerFailureClient(), spool)  # type: ignore[arg-type]
    spool.enqueue({"event_id": "event-inner-failure", "item_id": "missing", "recipient_id": "admin", "event_type": "sent"})

    result = asyncio.run(bridge.flush_spool())

    assert result == {"delivered": 0, "failed": 1}
    assert len(spool.events()) == 1


def test_bridge_keeps_spooled_event_when_dispatcher_response_has_no_data(tmp_path: Path) -> None:
    spool = CallbackSpool(tmp_path / "spool")

    class EmptyResponseClient:
        async def request_async(self, _operation: str, _body: object) -> dict[str, object]:
            return {"ok": True, "data": None}

    bridge = HistoryDispatcherBridge(EmptyResponseClient(), spool)  # type: ignore[arg-type]
    spool.enqueue({"event_id": "event-empty-response", "item_id": "item", "recipient_id": "admin", "event_type": "sent"})

    result = asyncio.run(bridge.flush_spool())

    assert result == {"delivered": 0, "failed": 1}
    assert len(spool.events()) == 1


def test_bridge_serializes_concurrent_spool_flushes(tmp_path: Path) -> None:
    spool = CallbackSpool(tmp_path / "spool")
    spool.enqueue({"event_id": "event-concurrent", "item_id": "item", "event_type": "sent"})

    class SlowClient:
        def __init__(self) -> None:
            self.calls = 0
            self.started = threading.Event()
            self.release = threading.Event()

        async def request_async(self, _operation: str, _body: object) -> dict[str, object]:
            self.calls += 1
            self.started.set()
            await asyncio.to_thread(self.release.wait, 5)
            return {"ok": True, "data": {"ok": True}}

    client = SlowClient()
    bridge = HistoryDispatcherBridge(client, spool)  # type: ignore[arg-type]
    results: list[dict[str, int]] = []
    threads = [threading.Thread(target=lambda: results.append(asyncio.run(bridge.flush_spool()))) for _ in range(2)]
    for thread in threads:
        thread.start()
    assert client.started.wait(5)
    time.sleep(0.1)
    assert client.calls == 1
    client.release.set()
    for thread in threads:
        thread.join(5)

    assert all(not thread.is_alive() for thread in threads)
    assert sorted(results, key=lambda result: result["delivered"]) == [
        {"delivered": 0, "failed": 0},
        {"delivered": 1, "failed": 0},
    ]
