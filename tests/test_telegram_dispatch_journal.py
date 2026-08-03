from __future__ import annotations

import multiprocessing
import threading
from pathlib import Path

from TeeBotus.runtime.accounts import StaticSecretProvider, telegram_identity_key
from TeeBotus.runtime.actions import SendPhoto
from TeeBotus.runtime.engine import EngineResult
from TeeBotus.runtime.events import IncomingEvent, IncomingLocation
from TeeBotus.runtime.telegram_dispatch import (
    TelegramDispatchJournal,
    _deserialize_entry,
    _serialize_entry,
)


def _hold_journal_lock(runtime_dir: str, ready, release) -> None:
    journal = TelegramDispatchJournal("Demo", Path(runtime_dir), None)
    with journal._journal_lock():
        ready.set()
        release.wait(5)


def test_telegram_dispatch_journal_lock_serializes_separate_process(tmp_path: Path) -> None:
    context = multiprocessing.get_context("fork")
    ready = context.Event()
    release = context.Event()
    process = context.Process(target=_hold_journal_lock, args=(str(tmp_path), ready, release))
    process.start()
    entered = threading.Event()
    finished = threading.Event()
    journal = TelegramDispatchJournal("Demo", tmp_path, None)

    def acquire_lock() -> None:
        with journal._journal_lock():
            entered.set()
        finished.set()

    thread = threading.Thread(target=acquire_lock)
    try:
        assert ready.wait(5)
        thread.start()
        assert not entered.wait(0.2)
    finally:
        release.set()
        thread.join(5)
        process.join(5)
        if process.is_alive():
            process.terminate()
            process.join(5)

    assert process.exitcode == 0
    assert finished.is_set()


def test_telegram_dispatch_journal_preserves_location() -> None:
    event = IncomingEvent(
        event_id="telegram:7",
        instance="Demo",
        channel="telegram",
        adapter_slot=1,
        identity_key="telegram:user:99",
        chat_id="42",
        chat_type="private",
        sender_id="99",
        text="",
        message_ref="7",
        location=IncomingLocation(
            latitude=52.520008,
            longitude=13.404954,
            accuracy_meters=8.5,
            source="telegram_native",
        ),
    )

    restored = _deserialize_entry(_serialize_entry(event, EngineResult("", []), set()))

    assert restored.event.location == event.location


def test_telegram_dispatch_journal_round_trips_protected_photo(tmp_path: Path) -> None:
    journal = TelegramDispatchJournal(
        "WirtelprimpfBot",
        tmp_path,
        StaticSecretProvider(b"j" * 32),
    )
    event = IncomingEvent(
        event_id="telegram:callback:cb-1",
        instance="WirtelprimpfBot",
        channel="telegram",
        adapter_slot=1,
        account_id="a" * 128,
        identity_key=telegram_identity_key(42),
        chat_id="123",
        chat_type="private",
        sender_id="42",
        text="wp1:token",
        message_ref="9",
    )
    action = SendPhoto(
        "123",
        b"photo-bytes",
        filename="agent.png",
        caption="Miau",
        protect_content=True,
        has_spoiler=True,
        disable_notification=True,
        reply_to_ref="9",
    )
    journal.create("event-1", event, EngineResult(event.account_id, [action], handled=True))

    restored = journal.load("event-1")

    assert restored is not None
    assert restored.event.event_id == "telegram:callback:cb-1"
    assert restored.engine_result.actions == [action]


def test_telegram_dispatch_journal_round_trips_callback_answer(tmp_path: Path) -> None:
    from TeeBotus.runtime.actions import AnswerCallbackQuery

    journal = TelegramDispatchJournal(
        "WirtelprimpfBot",
        tmp_path,
        StaticSecretProvider(b"j" * 32),
    )
    event = IncomingEvent(
        event_id="telegram:callback:cb-1",
        instance="WirtelprimpfBot",
        channel="telegram",
        adapter_slot=1,
        account_id="a" * 128,
        identity_key=telegram_identity_key(42),
        chat_id="123",
        chat_type="private",
        sender_id="42",
        text="wp1:token",
        message_ref="9",
    )
    action = AnswerCallbackQuery("cb-1", "Schnurr")
    journal.create("event-1", event, EngineResult(event.account_id, [action], handled=True))

    restored = journal.load("event-1")

    assert restored is not None
    assert restored.engine_result.actions == [action]
