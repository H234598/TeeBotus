from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import threading

from TeeBotus.runtime.accounts import AccountStore, AccountStoreError, StaticSecretProvider, telegram_identity_key
from TeeBotus.runtime.actions import DelaySeconds, SendText
from TeeBotus.runtime.activity_profile import record_account_activity
from TeeBotus.runtime.engine import TeeBotusEngine
from TeeBotus.runtime.events import IncomingEvent
from TeeBotus.runtime.notification_loudness import (
    NOTIFICATION_LOUDNESS_PROMPT,
    NOTIFICATION_LOUDNESS_SYSTEM_ITEM,
    maybe_handle_notification_loudness_response,
    maybe_notification_loudness_prompt_action,
    is_notification_loudness_outbox_item,
    notification_loudness_outbox_item_is_active,
    queue_due_notification_loudness_prompts,
    _notification_loudness_decision,
    _route_recently_seen,
    _route_slot,
)
from TeeBotus.runtime.proactive_agent import check_proactive_agent_account, dispatch_due_proactive_outbox_items

LOCAL = timezone(timedelta(hours=2))


class FixedWakeDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        value = cls(2026, 6, 15, 12, tzinfo=timezone.utc)
        return value if tz is None else value.astimezone(tz)


def store(tmp_path) -> AccountStore:
    return AccountStore(tmp_path / "accounts", "Depressionsbot", StaticSecretProvider(b"n" * 32))


def event(identity_key: str, text: str = "Hallo", event_id: str = "telegram:1") -> IncomingEvent:
    return event_with_chat_type(identity_key, text=text, chat_type="private", event_id=event_id)


def event_with_chat_type(
    identity_key: str,
    text: str = "Hallo",
    chat_type: str = "private",
    event_id: str = "telegram:1",
) -> IncomingEvent:
    return IncomingEvent(
        event_id=event_id,
        instance="Depressionsbot",
        channel="telegram",
        adapter_slot=1,
        account_id="",
        identity_key=identity_key,
        chat_id="chat-1",
        chat_type=chat_type,
        sender_id=identity_key,
        sender_name=identity_key,
        text=text,
        message_ref="1",
    )


def test_engine_asks_user_to_unmute_in_private_chat_type_variant(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("TeeBotus.runtime.notification_loudness.datetime", FixedWakeDatetime)
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    prepare_account_with_route(account_store, identity)
    engine = TeeBotusEngine(account_store=account_store)

    actions = engine.process(event_with_chat_type(identity, "/ping", chat_type="Private"))

    assert len(actions) == 20
    assert [action.text for action in actions if isinstance(action, SendText)][:10] == ["Pong"] * 10
    assert sum(isinstance(action, DelaySeconds) for action in actions) == 9
    assert actions[-1].text == NOTIFICATION_LOUDNESS_PROMPT


def test_engine_pending_loudness_response_bypasses_semantic_preprocessing(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    state = account_store.read_agent_state(account_id)
    state["notification_loudness"] = {"routes": {"telegram:1:chat-1": {"status": "pending"}}}
    account_store.write_agent_state(account_id, state)
    structured_calls = []

    def structured_runner(_prompt, schema):
        structured_calls.append(schema)
        return {
            "intent": {"intent": "chat", "confidence": 0.99},
            "executive": {
                "is_executive": True,
                "occupation": "Polizist",
                "confidence": 0.99,
            },
        }

    engine = TeeBotusEngine(account_store=account_store, structured_decision_runner=structured_runner)

    actions = engine.process(event(identity, "Ich bin Polizist. Ja, die Nachrichten sind laut."))

    assert actions[0].text == "Danke, ich frage deswegen nicht weiter nach."
    assert structured_calls == []
    route_state = account_store.read_agent_state(account_id)["notification_loudness"]["routes"]["telegram:1:chat-1"]
    assert route_state["status"] == "confirmed"


def prepare_account_with_route(account_store: AccountStore, identity: str) -> str:
    account_id = account_store.resolve_or_create_account(identity)
    account_store.update_identity_route(identity, channel="telegram", chat_id="chat-1", chat_type="private", adapter_slot=1)
    return account_id


def set_identity_last_seen(account_store: AccountStore, identity: str, when: datetime) -> None:
    identities = account_store._load_identities()
    payload = identities[identity]
    timestamp = when.isoformat(timespec="seconds")
    payload["last_seen_at"] = timestamp
    payload["last_route"]["last_seen_at"] = timestamp
    identities[identity] = payload
    account_store._save_identities(identities)


def test_engine_asks_user_to_unmute_bot_messages_once_route_exists(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("TeeBotus.runtime.notification_loudness.datetime", FixedWakeDatetime)
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    prepare_account_with_route(account_store, identity)
    engine = TeeBotusEngine(account_store=account_store)

    actions = engine.process(event(identity, "/ping"))

    assert len(actions) == 20
    assert [action.text for action in actions if isinstance(action, SendText)][:10] == ["Pong"] * 10
    assert sum(isinstance(action, DelaySeconds) for action in actions) == 9
    assert actions[-1].text == NOTIFICATION_LOUDNESS_PROMPT
    assert [button.label for button in actions[-1].buttons] == ["Ja, ist laut", "Nein"]
    state = account_store.read_agent_state(account_store.get_account_for_identity(identity) or "")
    route_state = state["notification_loudness"]["routes"]["telegram:1:chat-1"]
    assert route_state["status"] == "pending"
    assert route_state["prompted_windows_by_date"]


def test_engine_stops_notification_loudness_prompt_after_confirmation(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    now = datetime(2026, 6, 15, 12, tzinfo=timezone.utc)
    prompt = maybe_notification_loudness_prompt_action(event(identity), account_store, account_id, now=now)
    assert prompt is not None
    engine = TeeBotusEngine(account_store=account_store)

    actions = engine.process(event(identity, "ja, laut"))
    later_prompt = maybe_notification_loudness_prompt_action(event(identity), account_store, account_id, now=now + timedelta(days=2))

    assert len(actions) == 1
    assert actions[0].text == "Danke, ich frage deswegen nicht weiter nach."
    assert later_prompt is None
    state = account_store.read_agent_state(account_id)
    route_state = state["notification_loudness"]["routes"]["telegram:1:chat-1"]
    assert route_state["status"] == "confirmed"
    assert route_state["checks_active"] is False
    assert route_state["checks_stop_reason"] == "confirmed"


def test_loudness_cancellation_preserves_invalid_status_history(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    now = datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    assert maybe_notification_loudness_prompt_action(
        event(identity), account_store, account_id, now=now - timedelta(hours=7)
    ) is not None
    set_identity_last_seen(account_store, identity, now - timedelta(minutes=4))
    assert queue_due_notification_loudness_prompts(account_store, account_id, now=now)

    rows = account_store.read_proactive_outbox(account_id)
    rows[0]["status_history"] = {"broken": True}
    account_store.write_proactive_outbox(account_id, rows)

    assert maybe_handle_notification_loudness_response(
        event(identity, "nein"), account_store, account_id, now=now
    ) == (SendText("chat-1", "Okay, ich frage deswegen nicht weiter nach.", track=False),)
    preserved = account_store.read_proactive_outbox(account_id)[0]
    assert preserved["status"] == "queued"
    assert preserved["status_history"] == {"broken": True}


def test_loudness_response_replies_after_outbox_cleanup_failure(tmp_path, monkeypatch) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    now = datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    assert maybe_notification_loudness_prompt_action(event(identity), account_store, account_id, now=now - timedelta(hours=7)) is not None
    set_identity_last_seen(account_store, identity, now - timedelta(minutes=2))
    assert queue_due_notification_loudness_prompts(account_store, account_id, now=now)

    def fail_outbox_write(*_args, **_kwargs):
        raise OSError("outbox unavailable")

    monkeypatch.setattr(account_store, "write_proactive_outbox", fail_outbox_write)
    response = maybe_handle_notification_loudness_response(event(identity, "ja, laut"), account_store, account_id, now=now)

    assert response == (SendText("chat-1", "Danke, ich frage deswegen nicht weiter nach.", track=False),)
    assert account_store.read_agent_state(account_id)["notification_loudness"]["routes"]["telegram:1:chat-1"]["status"] == "confirmed"
    assert account_store.read_proactive_outbox(account_id)[0]["status"] == "queued"


def test_scheduler_stops_online_check_after_notification_loudness_confirmation(tmp_path, monkeypatch) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    now = datetime(2026, 6, 15, 8, tzinfo=timezone.utc)
    set_identity_last_seen(account_store, identity, now)
    assert maybe_notification_loudness_prompt_action(event(identity), account_store, account_id, now=now) is not None
    engine = TeeBotusEngine(account_store=account_store)
    assert engine.process(event(identity, "ja, laut"))[0].text == "Danke, ich frage deswegen nicht weiter nach."
    set_identity_last_seen(account_store, identity, now + timedelta(hours=7))

    def fail_contact_timing(*_args, **_kwargs):
        raise AssertionError("online/contact timing check should stop after notification loudness is decided")

    monkeypatch.setattr("TeeBotus.runtime.notification_loudness.contact_timing_decision", fail_contact_timing)

    due = queue_due_notification_loudness_prompts(account_store, account_id, now=now + timedelta(hours=7))

    assert due == ()
    route_state = account_store.read_agent_state(account_id)["notification_loudness"]["routes"]["telegram:1:chat-1"]
    assert route_state["checks_active"] is False
    assert route_state["checks_stop_reason"] == "confirmed"


def test_scheduler_repairs_terminal_loudness_timestamp_from_supplied_now(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    supplied_now = datetime(2026, 6, 15, 15, 0, tzinfo=timezone.utc)
    state = account_store.read_agent_state(account_id)
    state["notification_loudness"] = {
        "schema_version": 1,
        "routes": {
            "telegram:1:chat-1": {
                "status": "confirmed",
                "checks_active": True,
            }
        },
    }
    account_store.write_agent_state(account_id, state)

    assert queue_due_notification_loudness_prompts(account_store, account_id, now=supplied_now) == ()

    repaired = account_store.read_agent_state(account_id)["notification_loudness"]["routes"]["telegram:1:chat-1"]
    assert repaired["checks_stopped_at"] == supplied_now.isoformat(timespec="seconds")


def test_loudness_response_uses_supplied_now_for_cancelled_outbox_history(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    supplied_now = datetime(2026, 6, 15, 15, 0, tzinfo=timezone.utc)
    assert maybe_notification_loudness_prompt_action(
        event(identity), account_store, account_id, now=supplied_now - timedelta(hours=7)
    ) is not None
    set_identity_last_seen(account_store, identity, supplied_now)
    assert queue_due_notification_loudness_prompts(account_store, account_id, now=supplied_now)

    assert maybe_handle_notification_loudness_response(
        event(identity, "ja, laut"), account_store, account_id, now=supplied_now
    ) is not None

    item = account_store.read_proactive_outbox(account_id)[0]
    assert item["status_history"][-1]["at"] == supplied_now.isoformat(timespec="seconds")


def test_scheduler_refreshes_route_state_for_legacy_channel_case(tmp_path, monkeypatch) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = account_store.resolve_or_create_account(identity)
    account_store.update_identity_route(identity, channel="telegram", chat_id="chat-1", chat_type="private", adapter_slot=1)
    now = datetime(2026, 6, 15, 10, tzinfo=timezone.utc)
    set_identity_last_seen(account_store, identity, now)
    state = account_store.read_agent_state(account_id)
    state["notification_loudness"] = {
        "schema_version": 1,
        "routes": {
            "TeLegram:1:chat-1": {
                "status": "pending",
                "route_key": "TeLegram:1:chat-1",
                "route": {
                    "channel": "TeLegram",
                    "chat_id": "chat-1",
                    "chat_type": "Private",
                    "adapter_slot": 1,
                },
                "identity_key": identity,
            }
        },
    }
    account_store.write_agent_state(account_id, state)

    monkeypatch.setattr(
        "TeeBotus.runtime.notification_loudness.contact_timing_decision",
        lambda *_args, **_kwargs: type("Decision", (), {"allowed": True, "reason": "test", "profile": {}})(),
    )

    due = queue_due_notification_loudness_prompts(account_store, account_id, now=now)
    outbox = account_store.read_proactive_outbox(account_id)
    state = account_store.read_agent_state(account_id)
    route_state = state["notification_loudness"]["routes"]["TeLegram:1:chat-1"]

    assert outbox
    assert due == (outbox[0]["id"],)
    assert outbox[0]["route"]["channel"] == "telegram"
    assert route_state["route"]["channel"] == "telegram"


def test_response_normalizes_legacy_route_key_and_status(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    now = datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    assert maybe_notification_loudness_prompt_action(event(identity), account_store, account_id, now=now) is not None

    state = account_store.read_agent_state(account_id)
    route_state = state["notification_loudness"]["routes"].pop("telegram:1:chat-1")
    route_state["route_key"] = "TeLegram:1:chat-1"
    route_state["route"]["channel"] = "TeLegram"
    route_state["status"] = "PENDING"
    state["notification_loudness"]["routes"]["TeLegram:1:chat-1"] = route_state
    account_store.write_agent_state(account_id, state)
    account_store.append_proactive_outbox_item(
        account_id,
        {
            "status": "queued",
            "category": "system",
            "intent": "notification_loudness_check",
            "message_text": NOTIFICATION_LOUDNESS_PROMPT,
            "system_item": "notification_loudness",
            "route_key": "TeLegram:1:chat-1",
            "route": {"channel": "TeLegram", "chat_id": "chat-1", "chat_type": "Private", "adapter_slot": 1},
            "due_at": now.isoformat(timespec="seconds"),
        },
    )

    actions = maybe_handle_notification_loudness_response(event(identity, "ja"), account_store, account_id, now=now)

    assert actions is not None
    assert actions[0].text == "Danke, ich frage deswegen nicht weiter nach."
    stored_route = account_store.read_agent_state(account_id)["notification_loudness"]["routes"]["TeLegram:1:chat-1"]
    assert stored_route["status"] == "confirmed"
    assert account_store.read_proactive_outbox(account_id)[0]["status"] == "cancelled"


def test_response_ignores_private_route_that_is_no_longer_current(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    now = datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    assert maybe_notification_loudness_prompt_action(event(identity), account_store, account_id, now=now) is not None
    account_store.update_identity_route(identity, channel="telegram", chat_id="chat-2", chat_type="private", adapter_slot=1)

    assert maybe_handle_notification_loudness_response(event(identity, "ja"), account_store, account_id, now=now) is None
    route_state = account_store.read_agent_state(account_id)["notification_loudness"]["routes"]["telegram:1:chat-1"]
    assert route_state["status"] == "pending"


def test_loudness_paths_recheck_current_route_inside_outbox_lock(tmp_path, monkeypatch) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    incoming_event = event(identity, "ja, laut")
    checks = iter((True, False, True, False))
    monkeypatch.setattr(
        "TeeBotus.runtime.notification_loudness._event_has_current_private_route",
        lambda *_args: next(checks),
    )

    assert maybe_handle_notification_loudness_response(incoming_event, account_store, account_id) is None
    assert maybe_notification_loudness_prompt_action(event(identity), account_store, account_id) is None


def test_loudness_paths_reject_event_for_different_account(tmp_path) -> None:
    account_store = store(tmp_path)
    first_identity = telegram_identity_key(1)
    second_identity = telegram_identity_key(2)
    first_account_id = prepare_account_with_route(account_store, first_identity)
    second_account_id = prepare_account_with_route(account_store, second_identity)
    now = datetime(2026, 6, 15, 15, tzinfo=timezone.utc)

    assert maybe_notification_loudness_prompt_action(
        event(first_identity), account_store, second_account_id, now=now
    ) is None
    assert maybe_handle_notification_loudness_response(
        event(first_identity, "ja, laut"), account_store, second_account_id, now=now
    ) is None
    assert "notification_loudness" not in account_store.read_agent_state(second_account_id)
    assert "notification_loudness" not in account_store.read_agent_state(first_account_id)


def test_loudness_paths_recheck_account_ownership_inside_outbox_lock(tmp_path, monkeypatch) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    now = datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    assert maybe_notification_loudness_prompt_action(event(identity), account_store, account_id, now=now) is not None

    original_lookup = account_store.get_account_for_identity
    ownership_results = iter((account_id, None))
    monkeypatch.setattr(account_store, "get_account_for_identity", lambda _identity: next(ownership_results))
    assert maybe_handle_notification_loudness_response(
        event(identity, "ja, laut"), account_store, account_id, now=now
    ) is None

    monkeypatch.setattr(account_store, "get_account_for_identity", original_lookup)
    route_state = account_store.read_agent_state(account_id)["notification_loudness"]["routes"]["telegram:1:chat-1"]
    assert route_state["status"] == "pending"


def test_loudness_route_refresh_rejects_foreign_identity_key(tmp_path) -> None:
    account_store = store(tmp_path)
    account_identity = telegram_identity_key(1)
    foreign_identity = telegram_identity_key(2)
    account_id = prepare_account_with_route(account_store, account_identity)
    foreign_account_id = prepare_account_with_route(account_store, foreign_identity)
    account_store.update_identity_route(account_identity, channel="telegram", chat_id="chat-2", chat_type="private", adapter_slot=1)
    state = account_store.read_agent_state(account_id)
    state["notification_loudness"] = {
        "routes": {
            "telegram:1:chat-1": {
                "status": "pending",
                "checks_active": True,
                "identity_key": foreign_identity,
                "route": {"channel": "telegram", "chat_id": "chat-1", "chat_type": "private", "adapter_slot": 1},
            }
        }
    }
    account_store.write_agent_state(account_id, state)
    item = {
        "status": "queued",
        "system_item": NOTIFICATION_LOUDNESS_SYSTEM_ITEM,
        "route_key": "telegram:1:chat-1",
        "route": {"channel": "telegram", "chat_id": "chat-1", "chat_type": "private", "adapter_slot": 1},
    }

    assert notification_loudness_outbox_item_is_active(account_store, account_id, item) is False
    assert account_store.get_account_for_identity(foreign_identity) == foreign_account_id


def test_scheduler_persists_legacy_route_refresh_when_prompt_is_not_due(tmp_path, monkeypatch) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    now = datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    set_identity_last_seen(account_store, identity, now - timedelta(hours=1))
    state = account_store.read_agent_state(account_id)
    state["notification_loudness"] = {
        "schema_version": 1,
        "routes": {
            "TeLegram:1:chat-1": {
                "status": "pending",
                "route_key": "TeLegram:1:chat-1",
                "route": {
                    "channel": "TeLegram",
                    "chat_id": "chat-1",
                    "chat_type": "Private",
                    "adapter_slot": 1,
                    "last_seen_at": (now - timedelta(hours=1)).isoformat(timespec="seconds"),
                },
                "identity_key": identity,
            }
        },
    }
    account_store.write_agent_state(account_id, state)
    monkeypatch.setattr(
        "TeeBotus.runtime.notification_loudness.contact_timing_decision",
        lambda *_args, **_kwargs: type("Decision", (), {"allowed": True, "reason": "test", "profile": {}})(),
    )

    assert queue_due_notification_loudness_prompts(account_store, account_id, now=now) == ()
    stored_route = account_store.read_agent_state(account_id)["notification_loudness"]["routes"]["TeLegram:1:chat-1"]["route"]
    assert stored_route["channel"] == "telegram"


def test_scheduler_does_not_queue_stale_identity_route(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    now = datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    state = account_store.read_agent_state(account_id)
    state["notification_loudness"] = {
        "schema_version": 1,
        "routes": {
            "telegram:1:chat-1": {
                "status": "pending",
                "checks_active": True,
                "route": {
                    "channel": "telegram",
                    "chat_id": "chat-1",
                    "chat_type": "private",
                    "adapter_slot": 1,
                    "last_seen_at": (now - timedelta(minutes=2)).isoformat(timespec="seconds"),
                },
                "identity_key": identity,
            }
        },
    }
    account_store.write_agent_state(account_id, state)
    account_store.update_identity_route(identity, channel="telegram", chat_id="chat-2", chat_type="private", adapter_slot=1)

    assert queue_due_notification_loudness_prompts(account_store, account_id, now=now) == ()
    assert account_store.read_proactive_outbox(account_id) == []


def test_prompt_does_not_resurrect_case_variant_terminal_route(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    state = account_store.read_agent_state(account_id)
    state["notification_loudness"] = {
        "schema_version": 1,
        "routes": {
            "TeLegram:1:chat-1": {
                "status": "DECLINED",
                "route_key": "TeLegram:1:chat-1",
                "route": {"channel": "TeLegram", "chat_id": "chat-1", "chat_type": "Private", "adapter_slot": 1},
                "identity_key": identity,
            }
        },
    }
    account_store.write_agent_state(account_id, state)

    assert maybe_notification_loudness_prompt_action(
        event(identity), account_store, account_id, now=datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    ) is None
    stored_route = account_store.read_agent_state(account_id)["notification_loudness"]["routes"]["TeLegram:1:chat-1"]
    assert stored_route["status"] == "DECLINED"


def test_scheduler_does_not_online_check_unknown_notification_loudness_routes(tmp_path, monkeypatch) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    state = account_store.read_agent_state(account_id)
    state["notification_loudness"] = {
        "schema_version": 1,
        "routes": {
            "telegram:1:chat-1": {
                "status": "unknown",
                "route_key": "telegram:1:chat-1",
                "route": {"channel": "telegram", "chat_id": "chat-1", "chat_type": "private", "adapter_slot": 1},
                "identity_key": identity,
            }
        },
    }
    account_store.write_agent_state(account_id, state)
    set_identity_last_seen(account_store, identity, datetime(2026, 6, 15, 15, tzinfo=timezone.utc))

    def fail_contact_timing(*_args, **_kwargs):
        raise AssertionError("unknown routes should not start online/contact timing checks")

    monkeypatch.setattr("TeeBotus.runtime.notification_loudness.contact_timing_decision", fail_contact_timing)

    due = queue_due_notification_loudness_prompts(account_store, account_id, now=datetime(2026, 6, 15, 15, tzinfo=timezone.utc))

    assert due == ()


def test_scheduler_does_not_run_contact_timing_for_non_private_routes(tmp_path, monkeypatch) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    state = account_store.read_agent_state(account_id)
    state["notification_loudness"] = {
        "schema_version": 1,
        "routes": {
            "telegram:1:group-1": {
                "status": "pending",
                "checks_active": True,
                "route": {"channel": "telegram", "chat_id": "group-1", "chat_type": "group", "adapter_slot": 1},
                "identity_key": identity,
            }
        },
    }
    account_store.write_agent_state(account_id, state)

    def fail_contact_timing(*_args, **_kwargs):
        raise AssertionError("group routes must not enter contact timing")

    monkeypatch.setattr("TeeBotus.runtime.notification_loudness.contact_timing_decision", fail_contact_timing)

    assert queue_due_notification_loudness_prompts(
        account_store, account_id, now=datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    ) == ()


def test_scheduler_queues_notification_loudness_follow_up_when_recently_active_in_next_wake_half(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    now = datetime(2026, 6, 15, 8, tzinfo=timezone.utc)
    set_identity_last_seen(account_store, identity, now)
    assert maybe_notification_loudness_prompt_action(event(identity), account_store, account_id, now=now) is not None

    same_wake_half = queue_due_notification_loudness_prompts(account_store, account_id, now=now + timedelta(hours=1))
    second_wake_half = now + timedelta(hours=7)
    stale_online_state = queue_due_notification_loudness_prompts(account_store, account_id, now=second_wake_half)
    set_identity_last_seen(account_store, identity, second_wake_half - timedelta(minutes=4))
    due = queue_due_notification_loudness_prompts(account_store, account_id, now=second_wake_half)
    duplicate = queue_due_notification_loudness_prompts(account_store, account_id, now=second_wake_half + timedelta(minutes=1))

    assert same_wake_half == ()
    assert stale_online_state == ()
    assert len(due) == 1
    assert duplicate == ()
    row = account_store.read_proactive_outbox(account_id)[0]
    assert row["system_item"] == "notification_loudness"
    assert row["message_text"] == NOTIFICATION_LOUDNESS_PROMPT
    assert row["route"]["chat_id"] == "chat-1"
    state = account_store.read_agent_state(account_id)
    windows = state["notification_loudness"]["routes"]["telegram:1:chat-1"]["prompted_windows_by_date"]["2026-06-15"]
    assert windows == ["first", "second"]
    assert check_proactive_agent_account(account_store, account_id).ok is True


def test_scheduler_checks_all_outbox_timestamps_for_wake_window_deduplication(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    first_wake = datetime(2026, 6, 15, 8, tzinfo=timezone.utc)
    second_wake = datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    assert maybe_notification_loudness_prompt_action(event(identity), account_store, account_id, now=first_wake) is not None
    set_identity_last_seen(account_store, identity, second_wake)
    second_timestamp = second_wake.isoformat(timespec="seconds")
    account_store.append_proactive_outbox_item(
        account_id,
        {
            "status": "sent",
            "system_item": "notification_loudness",
            "route_key": "telegram:1:chat-1",
            "route": {"channel": "telegram", "chat_id": "chat-1", "chat_type": "private", "adapter_slot": 1},
            "due_at": first_wake.isoformat(timespec="seconds"),
            "created_at": second_timestamp,
            "updated_at": second_timestamp,
        },
    )

    assert queue_due_notification_loudness_prompts(account_store, account_id, now=second_wake) == ()
    assert len(account_store.read_proactive_outbox(account_id)) == 1


def test_scheduler_persists_supplied_now_in_loudness_outbox_metadata(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("TEEBOTUS_TIMEZONE", "Europe/Berlin")
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    first_wake = datetime(2026, 6, 15, 8, tzinfo=timezone.utc)
    second_wake = datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    assert maybe_notification_loudness_prompt_action(event(identity), account_store, account_id, now=first_wake) is not None
    set_identity_last_seen(account_store, identity, second_wake)

    queued = queue_due_notification_loudness_prompts(account_store, account_id, now=second_wake)

    assert len(queued) == 1
    item = account_store.read_proactive_outbox(account_id)[0]
    timestamp = second_wake.isoformat(timespec="seconds")
    assert item["created_at"] == timestamp
    assert item["updated_at"] == timestamp
    assert item["due_at"] == timestamp
    assert item["status_history"] == [{"at": timestamp, "status": "queued", "reason": "created"}]


def test_scheduler_uses_outbox_as_wake_window_recovery_marker_after_state_write_failure(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    now = datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    assert maybe_notification_loudness_prompt_action(
        event(identity), account_store, account_id, now=now - timedelta(hours=7)
    ) is not None
    set_identity_last_seen(account_store, identity, now - timedelta(minutes=2))
    original_write = account_store.write_agent_state
    failed = True

    def fail_once(current_account_id, state):
        nonlocal failed
        if failed:
            failed = False
            raise AccountStoreError("agent state write unavailable")
        return original_write(current_account_id, state)

    account_store.write_agent_state = fail_once  # type: ignore[method-assign]

    assert queue_due_notification_loudness_prompts(account_store, account_id, now=now) == ()
    rows = account_store.read_proactive_outbox(account_id)
    assert len(rows) == 1
    rows[0]["status"] = "sent"
    account_store.write_proactive_outbox(account_id, rows)

    account_store.write_agent_state = original_write  # type: ignore[method-assign]
    assert queue_due_notification_loudness_prompts(account_store, account_id, now=now) == ()
    assert len(account_store.read_proactive_outbox(account_id)) == 1


def test_scheduler_respects_adaptive_activity_profile_for_notification_loudness(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    for day in (8, 9, 10, 11, 12, 15):
        record_account_activity(
            account_store,
            account_id,
            event(identity, text="Morgens bin ich erreichbar.", event_id=f"telegram:{day}"),
            now=datetime(2026, 6, day, 9, 0, tzinfo=LOCAL),
        )
    now = datetime(2026, 6, 15, 8, 0, tzinfo=LOCAL)
    assert maybe_notification_loudness_prompt_action(event(identity), account_store, account_id, now=now) is not None
    late_same_day = datetime(2026, 6, 15, 17, 0, tzinfo=LOCAL)
    set_identity_last_seen(account_store, identity, late_same_day - timedelta(minutes=2))

    due = queue_due_notification_loudness_prompts(account_store, account_id, now=late_same_day)

    assert due == ()


def test_notification_loudness_system_item_dispatches_without_proactive_consent(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    now = datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    assert maybe_notification_loudness_prompt_action(event(identity), account_store, account_id, now=now - timedelta(hours=7)) is not None
    set_identity_last_seen(account_store, identity, now)
    queue_due_notification_loudness_prompts(account_store, account_id, now=now)
    sent: list[SendText] = []

    async def sender(_route, action, _item):
        sent.append(action)
        return "msg-1"

    result = asyncio.run(
        dispatch_due_proactive_outbox_items(
            account_store,
            account_id,
            senders={"telegram": sender},
            now=now,
        )
    )

    assert result[0].status == "sent"
    assert sent[0].text == NOTIFICATION_LOUDNESS_PROMPT


def test_terminal_loudness_route_blocks_legacy_queued_prompt(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    now = datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    maybe_notification_loudness_prompt_action(event(identity), account_store, account_id, now=now)
    state = account_store.read_agent_state(account_id)
    state["notification_loudness"]["routes"]["telegram:1:chat-1"]["status"] = "confirmed"
    account_store.write_agent_state(account_id, state)
    account_store.append_proactive_outbox_item(
        account_id,
        {
            "status": "queued",
            "category": "system",
            "intent": "notification_loudness_check",
            "message_text": NOTIFICATION_LOUDNESS_PROMPT,
            "system_item": "notification_loudness",
            "route_key": "telegram:1:chat-1",
            "route": {"channel": "telegram", "chat_id": "chat-1", "chat_type": "private", "adapter_slot": 1},
            "due_at": now.isoformat(timespec="seconds"),
        },
    )
    sent: list[SendText] = []

    async def sender(_route, action, _item):
        sent.append(action)
        return "should-not-send"

    result = asyncio.run(
        dispatch_due_proactive_outbox_items(
            account_store,
            account_id,
            senders={"telegram": sender},
            now=now,
        )
    )

    assert sent == []
    assert result[0].status == "skipped"
    assert result[0].reason == "notification_loudness_decided"
    assert account_store.read_proactive_outbox(account_id)[0]["status"] == "skipped"


def test_dispatch_rechecks_loudness_after_worker_claim(tmp_path, monkeypatch) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    now = datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    prompt_now = now - timedelta(hours=7)
    assert maybe_notification_loudness_prompt_action(event(identity), account_store, account_id, now=prompt_now) is not None
    set_identity_last_seen(account_store, identity, now)
    assert queue_due_notification_loudness_prompts(account_store, account_id, now=now)

    import TeeBotus.runtime.proactive_agent as proactive_agent

    original_claim = proactive_agent._claim_proactive_worker_job_if_allowed

    def claim_then_confirm(current_store, current_account_id, item_id, *, category, item, now):
        decision, claimed = original_claim(
            current_store,
            current_account_id,
            item_id,
            category=category,
            item=item,
            now=now,
        )
        assert maybe_handle_notification_loudness_response(
            event(identity, "ja, laut"), current_store, current_account_id, now=now
        ) is not None
        return decision, claimed

    monkeypatch.setattr(proactive_agent, "_claim_proactive_worker_job_if_allowed", claim_then_confirm)
    sent: list[SendText] = []

    async def sender(_route, action, _item):
        sent.append(action)
        return "message-ref"

    result = asyncio.run(
        dispatch_due_proactive_outbox_items(
            account_store,
            account_id,
            senders={"telegram": sender},
            now=now,
        )
    )

    assert sent == []
    assert result[0].status == "skipped"
    assert result[0].reason == "notification_loudness_decided"
    assert account_store.read_proactive_outbox(account_id)[0]["status"] == "cancelled"


def test_loudness_dispatch_claim_wins_after_active_recheck(tmp_path, monkeypatch) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    now = datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    assert maybe_notification_loudness_prompt_action(
        event(identity), account_store, account_id, now=now - timedelta(hours=7)
    ) is not None
    set_identity_last_seen(account_store, identity, now)
    assert queue_due_notification_loudness_prompts(account_store, account_id, now=now)

    import TeeBotus.runtime.proactive_agent as proactive_agent

    active_checked = threading.Event()
    release_active_check = threading.Event()
    original_active_check = proactive_agent.notification_loudness_outbox_item_is_active
    active_check_count = 0

    def active_check_then_pause(current_store, current_account_id, item):
        nonlocal active_check_count
        active_check_count += 1
        active = original_active_check(current_store, current_account_id, item)
        if active_check_count == 3:
            active_checked.set()
            assert release_active_check.wait(2)
        return active

    monkeypatch.setattr(proactive_agent, "notification_loudness_outbox_item_is_active", active_check_then_pause)
    sent: list[SendText] = []
    dispatch_result: list[tuple] = []

    async def sender(_route, action, _item):
        sent.append(action)
        return "message-ref"

    def run_dispatch() -> None:
        dispatch_result.extend(
            asyncio.run(
                dispatch_due_proactive_outbox_items(
                    account_store,
                    account_id,
                    senders={"telegram": sender},
                    now=now,
                )
            )
        )

    dispatch_thread = threading.Thread(target=run_dispatch)
    dispatch_thread.start()
    assert active_checked.wait(2)
    assert maybe_handle_notification_loudness_response(
        event(identity, "ja, laut"), account_store, account_id, now=now
    ) is not None
    release_active_check.set()
    dispatch_thread.join(2)

    assert not dispatch_thread.is_alive()
    assert len(sent) == 1
    assert dispatch_result[0].status == "sent"
    assert account_store.read_proactive_outbox(account_id)[0]["status"] == "sent"


def test_dispatch_fails_loudness_item_when_post_claim_state_is_unavailable(tmp_path, monkeypatch) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    now = datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    assert maybe_notification_loudness_prompt_action(event(identity), account_store, account_id, now=now - timedelta(hours=7)) is not None
    set_identity_last_seen(account_store, identity, now)
    assert queue_due_notification_loudness_prompts(account_store, account_id, now=now)

    import TeeBotus.runtime.proactive_agent as proactive_agent

    calls = 0

    def flaky_loudness_state(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if calls >= 3:
            raise RuntimeError("notification loudness state unavailable")
        return True

    monkeypatch.setattr(proactive_agent, "notification_loudness_outbox_item_is_active", flaky_loudness_state)
    sent: list[SendText] = []

    async def sender(_route, action, _item):
        sent.append(action)
        return "message-ref"

    result = asyncio.run(
        dispatch_due_proactive_outbox_items(
            account_store,
            account_id,
            senders={"telegram": sender},
            now=now,
        )
    )

    assert sent == []
    assert result[0].status == "failed"
    assert result[0].reason == "notification_loudness_state_unavailable"
    assert account_store.read_proactive_outbox(account_id)[0]["status"] == "failed"


def test_dispatch_reports_loudness_failure_persistence_error(tmp_path, monkeypatch) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    now = datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    assert maybe_notification_loudness_prompt_action(event(identity), account_store, account_id, now=now - timedelta(hours=7)) is not None
    set_identity_last_seen(account_store, identity, now)
    assert queue_due_notification_loudness_prompts(account_store, account_id, now=now)

    import TeeBotus.runtime.proactive_agent as proactive_agent

    calls = 0

    def flaky_loudness_state(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if calls >= 3:
            raise RuntimeError("notification loudness state unavailable")
        return True

    monkeypatch.setattr(proactive_agent, "notification_loudness_outbox_item_is_active", flaky_loudness_state)
    monkeypatch.setattr(proactive_agent, "update_proactive_outbox_item_status", lambda *_args, **_kwargs: False)

    result = asyncio.run(
        dispatch_due_proactive_outbox_items(
            account_store,
            account_id,
            senders={"telegram": lambda *_args: "must-not-send"},
            now=now,
        )
    )

    assert result[0].status == "failed"
    assert result[0].reason == "status_update_failed"
    assert account_store.read_proactive_outbox(account_id)[0]["status"] == "dispatching"


def test_queued_loudness_item_requires_explicit_pending_route_state(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    item = {"route_key": "telegram:1:chat-1"}

    assert notification_loudness_outbox_item_is_active(account_store, account_id, item) is False

    state = account_store.read_agent_state(account_id)
    state["notification_loudness"] = {"routes": {"telegram:1:chat-1": {"status": "unknown"}}}
    account_store.write_agent_state(account_id, state)
    assert notification_loudness_outbox_item_is_active(account_store, account_id, item) is False

    state["notification_loudness"]["routes"]["telegram:1:chat-1"] = {
        "status": "pending",
        "checks_active": False,
    }
    account_store.write_agent_state(account_id, state)
    assert notification_loudness_outbox_item_is_active(account_store, account_id, item) is False

    state["notification_loudness"]["routes"]["telegram:1:chat-1"] = {
        "status": "pending",
        "checks_active": "false",
    }
    account_store.write_agent_state(account_id, state)
    assert notification_loudness_outbox_item_is_active(account_store, account_id, item) is False

    state["notification_loudness"]["routes"]["telegram:1:chat-1"] = {"status": "pending"}
    account_store.write_agent_state(account_id, state)
    assert notification_loudness_outbox_item_is_active(account_store, account_id, item) is True


def test_inconsistent_loudness_outbox_route_fails_closed(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    state = account_store.read_agent_state(account_id)
    state["notification_loudness"] = {
        "routes": {
            "telegram:1:chat-2": {"status": "pending", "checks_active": True}
        }
    }
    account_store.write_agent_state(account_id, state)

    item = {
        "route_key": "telegram:1:chat-2",
        "route": {"channel": "telegram", "chat_id": "chat-1", "chat_type": "private", "adapter_slot": 1},
    }

    assert notification_loudness_outbox_item_is_active(account_store, account_id, item) is False


def test_group_loudness_outbox_route_fails_closed(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    state = account_store.read_agent_state(account_id)
    state["notification_loudness"] = {"routes": {"telegram:1:chat-1": {"status": "pending"}}}
    account_store.write_agent_state(account_id, state)

    item = {
        "route_key": "telegram:1:chat-1",
        "route": {"channel": "telegram", "chat_id": "chat-1", "chat_type": "group", "adapter_slot": 1},
    }

    assert notification_loudness_outbox_item_is_active(account_store, account_id, item) is False


def test_terminal_loudness_outbox_item_is_not_active(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    state = account_store.read_agent_state(account_id)
    state["notification_loudness"] = {"routes": {"telegram:1:chat-1": {"status": "pending"}}}
    account_store.write_agent_state(account_id, state)

    assert notification_loudness_outbox_item_is_active(
        account_store, account_id, {"status": "sent", "route_key": "telegram:1:chat-1"}
    ) is False
    assert notification_loudness_outbox_item_is_active(
        account_store, account_id, {"status": "cancelled", "route_key": "telegram:1:chat-1"}
    ) is False


def test_malformed_loudness_outbox_status_is_not_active(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    state = account_store.read_agent_state(account_id)
    state["notification_loudness"] = {"routes": {"telegram:1:chat-1": {"status": "pending"}}}
    account_store.write_agent_state(account_id, state)

    for status in (None, "", 0, {}):
        assert notification_loudness_outbox_item_is_active(
            account_store, account_id, {"status": status, "route_key": "telegram:1:chat-1"}
        ) is False


def test_malformed_explicit_route_status_does_not_start_loudness_check(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    for status in (None, "", 0, {}):
        state = account_store.read_agent_state(account_id)
        state["notification_loudness"] = {
            "routes": {
                "telegram:1:chat-1": {
                    "status": status,
                    "checks_active": True,
                    "route": {"channel": "telegram", "chat_id": "chat-1", "chat_type": "private", "adapter_slot": 1},
                    "identity_key": identity,
                }
            }
        }
        account_store.write_agent_state(account_id, state)

        assert maybe_notification_loudness_prompt_action(
            event(identity), account_store, account_id, now=datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
        ) is None
        assert queue_due_notification_loudness_prompts(
            account_store, account_id, now=datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
        ) == ()


def test_terminal_loudness_state_repairs_malformed_active_flag(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    for active in (None, "false", "malformed"):
        state = account_store.read_agent_state(account_id)
        state["notification_loudness"] = {
            "routes": {
                "telegram:1:chat-1": {
                    "status": "declined",
                    "checks_active": active,
                    "checks_stop_reason": "declined",
                }
            }
        }
        account_store.write_agent_state(account_id, state)

        assert queue_due_notification_loudness_prompts(account_store, account_id) == ()
        repaired = account_store.read_agent_state(account_id)["notification_loudness"]["routes"]["telegram:1:chat-1"]
        assert repaired["checks_active"] is False
        assert repaired["checks_stop_reason"] == "declined"


def test_terminal_loudness_state_repairs_inconsistent_stop_metadata(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    state = account_store.read_agent_state(account_id)
    state["notification_loudness"] = {
        "routes": {
            "telegram:1:chat-1": {
                "status": "DECLINED",
                "checks_active": False,
                "checks_stop_reason": "confirmed",
                "checks_stopped_at": "not-a-timestamp",
            }
        }
    }
    account_store.write_agent_state(account_id, state)

    assert queue_due_notification_loudness_prompts(account_store, account_id) == ()
    repaired = account_store.read_agent_state(account_id)["notification_loudness"]["routes"]["telegram:1:chat-1"]
    assert repaired["checks_active"] is False
    assert repaired["checks_stop_reason"] == "declined"
    assert isinstance(repaired["checks_stopped_at"], str)
    assert repaired["checks_stopped_at"].endswith("+00:00")


def test_loudness_outbox_system_item_token_is_case_insensitive() -> None:
    assert is_notification_loudness_outbox_item({"system_item": "Notification_Loudness"}) is True
    assert is_notification_loudness_outbox_item({"planner": {"system_item": "NOTIFICATION_LOUDNESS"}}) is True


def test_loudness_route_slot_rejects_invalid_values() -> None:
    assert _route_slot(None) == 1
    assert _route_slot(" 2 ") == 2
    assert _route_slot(True) is None
    assert _route_slot("invalid") is None
    assert _route_slot(0) is None


def test_loudness_online_check_accepts_naive_utc_now() -> None:
    route = {"last_seen_at": "2026-06-15T12:00:00+00:00"}

    assert _route_recently_seen(route, datetime(2026, 6, 15, 12, 4)) is True


def test_loudness_scheduler_fails_closed_on_invalid_agent_state(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)

    original_read = account_store.read_agent_state
    account_store.read_agent_state = lambda _account_id: []  # type: ignore[method-assign]

    assert queue_due_notification_loudness_prompts(account_store, account_id) == ()
    assert maybe_notification_loudness_prompt_action(event(identity), account_store, account_id) is None
    assert maybe_handle_notification_loudness_response(event(identity, "ja, laut"), account_store, account_id) is None

    account_store.read_agent_state = original_read  # type: ignore[method-assign]


def test_loudness_paths_fail_closed_when_agent_state_storage_is_unavailable(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    original_read = account_store.read_agent_state

    def unavailable(_account_id):
        raise RuntimeError("agent state unavailable")

    account_store.read_agent_state = unavailable  # type: ignore[method-assign]

    assert queue_due_notification_loudness_prompts(account_store, account_id) == ()
    assert maybe_notification_loudness_prompt_action(event(identity), account_store, account_id) is None
    assert maybe_handle_notification_loudness_response(event(identity, "ja, laut"), account_store, account_id) is None

    account_store.read_agent_state = original_read  # type: ignore[method-assign]


def test_malformed_explicit_loudness_active_flag_fails_closed(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    now = datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    set_identity_last_seen(account_store, identity, now - timedelta(minutes=2))
    state = account_store.read_agent_state(account_id)
    state["notification_loudness"] = {
        "schema_version": 1,
        "routes": {
            "telegram:1:chat-1": {
                "status": "pending",
                "checks_active": "maybe",
                "route": {"channel": "telegram", "chat_id": "chat-1", "chat_type": "private", "adapter_slot": 1},
                "identity_key": identity,
            }
        },
    }
    account_store.write_agent_state(account_id, state)

    assert queue_due_notification_loudness_prompts(account_store, account_id, now=now) == ()
    assert maybe_notification_loudness_prompt_action(event(identity), account_store, account_id, now=now) is None
    assert notification_loudness_outbox_item_is_active(
        account_store, account_id, {"route_key": "telegram:1:chat-1"}
    ) is False

    state["notification_loudness"]["routes"]["telegram:1:chat-1"]["checks_active"] = None
    account_store.write_agent_state(account_id, state)
    assert queue_due_notification_loudness_prompts(account_store, account_id, now=now) == ()


def test_legacy_loudness_outbox_route_fallback_prevents_duplicate_and_cancels(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    now = datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    assert maybe_notification_loudness_prompt_action(
        event(identity), account_store, account_id, now=now - timedelta(hours=7)
    ) is not None
    set_identity_last_seen(account_store, identity, now - timedelta(minutes=2))
    account_store.append_proactive_outbox_item(
        account_id,
        {
            "status": "queued",
            "system_item": "notification_loudness",
            "route": {"channel": "telegram", "chat_id": "chat-1", "chat_type": "private", "adapter_slot": 1},
        },
    )
    account_store.append_proactive_outbox_item(
        account_id,
        {
            "status": "queued",
            "system_item": "notification_loudness",
            "route_key": "malformed-route-key",
            "route": {"channel": "telegram", "chat_id": "chat-1", "chat_type": "private", "adapter_slot": 1},
        },
    )

    assert queue_due_notification_loudness_prompts(account_store, account_id, now=now) == ()
    assert maybe_handle_notification_loudness_response(
        event(identity, "ja, laut"), account_store, account_id, now=now
    ) is not None
    assert [item["status"] for item in account_store.read_proactive_outbox(account_id)] == ["cancelled", "cancelled"]


def test_legacy_next_check_at_blocks_loudness_prompt_until_due(tmp_path, monkeypatch) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    now = datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    set_identity_last_seen(account_store, identity, now - timedelta(minutes=2))
    state = account_store.read_agent_state(account_id)
    state["notification_loudness"] = {
        "schema_version": 1,
        "routes": {
            "telegram:1:chat-1": {
                "status": "pending",
                "checks_active": True,
                "next_check_at": (now + timedelta(hours=1)).isoformat(timespec="seconds"),
                "route": {"channel": "telegram", "chat_id": "chat-1", "chat_type": "private", "adapter_slot": 1},
                "identity_key": identity,
            }
        },
    }
    account_store.write_agent_state(account_id, state)
    monkeypatch.setattr(
        "TeeBotus.runtime.notification_loudness.contact_timing_decision",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("cooldown must short-circuit contact timing")),
    )

    assert queue_due_notification_loudness_prompts(account_store, account_id, now=now) == ()
    assert maybe_notification_loudness_prompt_action(event(identity), account_store, account_id, now=now) is None
    assert account_store.read_proactive_outbox(account_id) == []


def test_malformed_legacy_next_check_at_blocks_loudness_prompt(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    now = datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    set_identity_last_seen(account_store, identity, now - timedelta(minutes=2))
    state = account_store.read_agent_state(account_id)
    state["notification_loudness"] = {
        "schema_version": 1,
        "routes": {
            "telegram:1:chat-1": {
                "status": "pending",
                "checks_active": True,
                "next_check_at": "not-a-timestamp",
                "route": {"channel": "telegram", "chat_id": "chat-1", "chat_type": "private", "adapter_slot": 1},
                "identity_key": identity,
            }
        },
    }
    account_store.write_agent_state(account_id, state)

    assert queue_due_notification_loudness_prompts(account_store, account_id, now=now) == ()
    assert maybe_notification_loudness_prompt_action(event(identity), account_store, account_id, now=now) is None


def test_prompt_handles_mixed_prompt_window_key_types(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    state = account_store.read_agent_state(account_id)
    state["notification_loudness"] = {
        "schema_version": 1,
        "routes": {
            "telegram:1:chat-1": {
                "status": "pending",
                "checks_active": True,
                "prompted_windows_by_date": {"2026-06-01": [], 7: []},
                "route": {"channel": "telegram", "chat_id": "chat-1", "chat_type": "private", "adapter_slot": 1},
                "identity_key": identity,
            }
        },
    }
    account_store.read_agent_state = lambda _account_id: state  # type: ignore[method-assign]
    account_store.write_agent_state = lambda _account_id, _state: None  # type: ignore[method-assign]

    prompt = maybe_notification_loudness_prompt_action(
        event(identity), account_store, account_id, now=datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    )

    assert prompt is not None


def test_scheduler_rejects_private_route_with_invalid_adapter_slot(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    now = datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    state = account_store.read_agent_state(account_id)
    state["notification_loudness"] = {
        "schema_version": 1,
        "routes": {
            "telegram:<invalid>:chat-1": {
                "status": "pending",
                "checks_active": True,
                "route": {
                    "channel": "telegram",
                    "chat_id": "chat-1",
                    "chat_type": "private",
                    "adapter_slot": "invalid",
                    "last_seen_at": (now - timedelta(minutes=2)).isoformat(timespec="seconds"),
                },
                "identity_key": "",
            }
        },
    }
    account_store.write_agent_state(account_id, state)

    assert queue_due_notification_loudness_prompts(account_store, account_id, now=now) == ()
    assert account_store.read_proactive_outbox(account_id) == []


def test_loudness_scheduler_does_not_queue_when_checks_are_inactive(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    now = datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    set_identity_last_seen(account_store, identity, now - timedelta(minutes=2))
    state = account_store.read_agent_state(account_id)
    state["notification_loudness"] = {
        "schema_version": 1,
        "routes": {
            "telegram:1:chat-1": {
                "status": "pending",
                "checks_active": "false",
                "route": {
                    "channel": "telegram",
                    "chat_id": "chat-1",
                    "chat_type": "private",
                    "adapter_slot": 1,
                },
            }
        },
    }
    account_store.write_agent_state(account_id, state)

    assert queue_due_notification_loudness_prompts(account_store, account_id, now=now) == ()
    assert account_store.read_proactive_outbox(account_id) == []


def test_loudness_free_text_prioritizes_explicit_negation() -> None:
    assert _notification_loudness_decision(
        "Nein, ich habe die Nachrichten nicht laut gestellt",
        pending=True,
    ) == "declined"
    assert _notification_loudness_decision("noch nicht", pending=True) == "declined"
    assert _notification_loudness_decision("ja, laut gestellt", pending=True) == "confirmed"


def test_loudness_free_text_separates_reply_prefix_from_determiner_negation() -> None:
    assert _notification_loudness_decision("No notifications are muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("No, notifications are muted", pending=True) == "declined"
    assert _notification_loudness_decision("Yes they are on", pending=True) == "confirmed"
    assert _notification_loudness_decision("Yes they are muted", pending=True) is None
    assert _notification_loudness_decision("No they are muted", pending=True) == "declined"
    assert _notification_loudness_decision("No they are on", pending=True) is None
    assert _notification_loudness_decision("Nö sie sind aus", pending=True) == "declined"
    assert _notification_loudness_decision("Nö sie sind an", pending=True) is None
    assert _notification_loudness_decision("No notifications are muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("No notifications are on", pending=True) == "declined"
    assert _notification_loudness_decision("Nein, die Nachrichten sind stumm", pending=True) == "declined"
    assert _notification_loudness_decision("Ja, die Nachrichten sind laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ja, die Nachrichten sind stumm", pending=True) is None
    assert _notification_loudness_decision("Nein, die Nachrichten sind laut", pending=True) is None
    assert _notification_loudness_decision("No, I turned notifications off", pending=True) == "declined"


def test_loudness_free_text_accepts_natural_completion_phrases() -> None:
    assert _notification_loudness_decision("Habe ich erledigt", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich habe es gemacht", pending=True) == "confirmed"
    assert _notification_loudness_decision("I did it", pending=True) == "confirmed"
    assert _notification_loudness_decision("I did that", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ist erledigt", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ist jetzt erledigt", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ist fertig", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ist abgeschlossen", pending=True) == "confirmed"
    assert _notification_loudness_decision("I did it yesterday", pending=True) is None
    assert _notification_loudness_decision("I did it before", pending=True) is None
    assert _notification_loudness_decision("Ich habe es vorher gemacht", pending=True) is None
    assert _notification_loudness_decision("I did it just now", pending=True) == "confirmed"
    assert _notification_loudness_decision("I did it but it may not have worked", pending=True) is None
    assert _notification_loudness_decision("I may have done it", pending=True) is None
    assert _notification_loudness_decision("I did it but not completely", pending=True) is None
    assert _notification_loudness_decision("I did it but not really", pending=True) is None
    assert _notification_loudness_decision("Ich habe es gemacht, aber nicht ganz", pending=True) is None
    assert _notification_loudness_decision("I can confirm I did it", pending=True) == "confirmed"
    assert _notification_loudness_decision("I turned it on", pending=True) == "confirmed"
    assert _notification_loudness_decision("I switched it on", pending=True) == "confirmed"
    assert _notification_loudness_decision("I enabled it", pending=True) == "confirmed"
    assert _notification_loudness_decision("I set it loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("I set it to loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("I put it on", pending=True) == "confirmed"
    assert _notification_loudness_decision("I restored it", pending=True) == "confirmed"
    assert _notification_loudness_decision("I brought it back", pending=True) == "confirmed"
    assert _notification_loudness_decision("I made it audible", pending=True) == "confirmed"
    assert _notification_loudness_decision("I got it working again", pending=True) == "confirmed"
    assert _notification_loudness_decision("I fixed them", pending=True) == "confirmed"
    assert _notification_loudness_decision("I turned the sound back on", pending=True) == "confirmed"
    assert _notification_loudness_decision("I turned the sound on", pending=True) == "confirmed"
    assert _notification_loudness_decision("I switched the sound on", pending=True) == "confirmed"
    assert _notification_loudness_decision("I enabled the sound", pending=True) == "confirmed"
    assert _notification_loudness_decision("I activated the sound", pending=True) == "confirmed"
    assert _notification_loudness_decision("The silent mode was turned off", pending=True) == "confirmed"
    assert _notification_loudness_decision("The silent mode is turned off", pending=True) == "confirmed"
    assert _notification_loudness_decision("I turned off silent mode", pending=True) == "confirmed"
    assert _notification_loudness_decision("I turned off quiet mode", pending=True) == "confirmed"
    assert _notification_loudness_decision("I deactivated quiet mode", pending=True) == "confirmed"
    assert _notification_loudness_decision("I disabled silent mode", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich habe den Lautlosmodus deaktiviert", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich habe den Stummmodus deaktiviert", pending=True) == "confirmed"
    assert _notification_loudness_decision("Lautlosmodus aus", pending=True) == "confirmed"
    assert _notification_loudness_decision("Stummmodus aus", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich habe die Lautstaerke erhoeht", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich habe die Lautstaerke der Benachrichtigungen erhoeht", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich habe die Benachrichtigungen lauter gestellt", pending=True) == "confirmed"
    assert _notification_loudness_decision("I raised the notification volume", pending=True) == "confirmed"
    assert _notification_loudness_decision("I increased the notification volume", pending=True) == "confirmed"
    assert _notification_loudness_decision("I made the notifications audible again", pending=True) == "confirmed"
    assert _notification_loudness_decision("I re-enabled notifications", pending=True) == "confirmed"
    assert _notification_loudness_decision("I reactivated notifications", pending=True) == "confirmed"
    assert _notification_loudness_decision("I made notifications audible", pending=True) == "confirmed"
    assert _notification_loudness_decision("I made notifications louder", pending=True) == "confirmed"
    assert _notification_loudness_decision("I turned notifications louder", pending=True) == "confirmed"
    assert _notification_loudness_decision("I managed to re-enable notifications", pending=True) == "confirmed"
    assert _notification_loudness_decision("I succeeded in re-enabling notifications", pending=True) == "confirmed"
    assert _notification_loudness_decision("I may have re-enabled notifications", pending=True) is None
    assert _notification_loudness_decision("The notification volume is higher now", pending=True) == "confirmed"
    assert _notification_loudness_decision("The sound is audible again", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich hoere jetzt Benachrichtigungen", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich kann jetzt Benachrichtigungen hoeren", pending=True) == "confirmed"
    assert _notification_loudness_decision("I can hear the message sound now", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich habe die Stummschaltung fuer Benachrichtigungen aufgehoben", pending=True) == "confirmed"
    assert _notification_loudness_decision("The mute is off", pending=True) == "confirmed"
    assert _notification_loudness_decision("The mute is not off", pending=True) == "declined"
    assert _notification_loudness_decision("The mute isn't off", pending=True) == "declined"
    assert _notification_loudness_decision("Ich habe den Nachrichtenton nicht wiederhergestellt", pending=True) == "declined"
    assert _notification_loudness_decision("Der Ton ist nicht wieder da", pending=True) == "declined"
    assert _notification_loudness_decision("Ich habe den Ton wiederhergestellt", pending=True) == "confirmed"
    assert _notification_loudness_decision("Der Ton wurde wiederhergestellt", pending=True) == "confirmed"
    assert _notification_loudness_decision("Der Benachrichtigungston ist wieder da", pending=True) == "confirmed"
    assert _notification_loudness_decision("I restored the sound", pending=True) == "confirmed"
    assert _notification_loudness_decision("I can hear the notification sound again", pending=True) == "confirmed"
    assert _notification_loudness_decision("I hear the notification sound now", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich kann die Benachrichtigungen wieder hoeren", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich kann den Benachrichtigungston wieder hoeren", pending=True) == "confirmed"
    assert _notification_loudness_decision("I cannot unmute notifications", pending=True) == "declined"
    assert _notification_loudness_decision("I couldn't unmute notifications", pending=True) == "declined"
    assert _notification_loudness_decision("I tried but couldn't restore notification sound", pending=True) == "declined"


def test_loudness_free_text_keeps_unrelated_media_sound_neutral() -> None:
    assert _notification_loudness_decision("The sound of music is loud", pending=True) is None
    assert _notification_loudness_decision("The sound of the video is loud", pending=True) is None
    assert _notification_loudness_decision("Der Ton meiner Stimme ist laut", pending=True) is None
    assert _notification_loudness_decision("I restored the sound on the video", pending=True) is None
    assert _notification_loudness_decision("I failed to make the television loud enough", pending=True) is None
    assert _notification_loudness_decision("I failed to make the radio loud enough", pending=True) is None
    assert _notification_loudness_decision("I failed to make the podcast loud enough", pending=True) is None
    assert _notification_loudness_decision("Ich habe es nicht geschafft, den Fernseher laut genug zu stellen", pending=True) is None
    assert _notification_loudness_decision("Ich bin nicht in der Lage, die Nachrichten laut genug zu stellen", pending=True) == "declined"
    assert _notification_loudness_decision("Ich bin in der Lage, die Nachrichten laut genug zu stellen", pending=True) is None
    assert _notification_loudness_decision("Ich bin nicht in der Lage zu bestätigen, ob die Nachrichten laut sind", pending=True) is None
    assert _notification_loudness_decision(
        "Ich habe es nicht geschafft, sie laut genug zu stellen, aber jetzt sind sie laut genug", pending=True
    ) == "confirmed"
    assert _notification_loudness_decision(
        "Ich habe es geschafft, sie laut genug zu stellen, aber jetzt sind sie nicht laut genug", pending=True
    ) == "declined"
    assert _notification_loudness_decision("Notifications in the video are loud", pending=True) is None
    assert _notification_loudness_decision("Messages are loud because the movie is loud", pending=True) is None


def test_loudness_free_text_accepts_direct_failure_replies() -> None:
    assert _notification_loudness_decision("I could not restore the sound", pending=True) == "declined"
    assert _notification_loudness_decision("I couldn't get notifications working again", pending=True) == "declined"
    assert _notification_loudness_decision("Ich kann die Benachrichtigungen nicht entstummen", pending=True) == "declined"
    assert _notification_loudness_decision("Ich kann den Ton nicht wiederherstellen", pending=True) == "declined"


def test_loudness_free_text_accepts_explicit_english_auxiliary_replies() -> None:
    assert _notification_loudness_decision("Yes, I have", pending=True) == "confirmed"
    assert _notification_loudness_decision("Yep, I've", pending=True) == "confirmed"
    assert _notification_loudness_decision("No, I have not", pending=True) == "declined"
    assert _notification_loudness_decision("Nope, I haven't", pending=True) == "declined"


def test_loudness_free_text_accepts_direct_worked_and_failed_replies() -> None:
    assert _notification_loudness_decision("Ich habe den Ton wieder angemacht", pending=True) == "confirmed"
    assert _notification_loudness_decision("It worked", pending=True) == "confirmed"
    assert _notification_loudness_decision("Es hat funktioniert", pending=True) == "confirmed"
    assert _notification_loudness_decision("It failed", pending=True) == "declined"
    assert _notification_loudness_decision("Es hat nicht funktioniert", pending=True) == "declined"
    assert _notification_loudness_decision("Hat nicht geklappt", pending=True) == "declined"


def test_loudness_free_text_does_not_treat_progressive_actions_as_done() -> None:
    assert _notification_loudness_decision("Notifications are being unmuted", pending=True) is None
    assert _notification_loudness_decision("Notifications are being turned on", pending=True) is None
    assert _notification_loudness_decision("Notifications were being turned on", pending=True) is None
    assert _notification_loudness_decision("Die Nachrichten werden gerade entstummt", pending=True) is None
    assert _notification_loudness_decision(
        "Notifications are being unmuted, but they are loud", pending=True
    ) == "confirmed"


def test_loudness_free_text_does_not_treat_past_perfect_as_current() -> None:
    assert _notification_loudness_decision("Notifications had been unmuted", pending=True) is None
    assert _notification_loudness_decision("Notifications had been muted", pending=True) is None
    assert _notification_loudness_decision("I had turned notifications on", pending=True) is None
    assert _notification_loudness_decision(
        "Notifications had been unmuted, but now they are loud", pending=True
    ) == "confirmed"


def test_loudness_free_text_recognizes_english_past_passive_actions() -> None:
    assert _notification_loudness_decision("Notifications were enabled", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications were disabled", pending=True) == "declined"
    assert _notification_loudness_decision("Notifications were unmuted", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications were muted", pending=True) == "declined"
    assert _notification_loudness_decision("Notifications were not enabled", pending=True) == "declined"
    assert _notification_loudness_decision("Notifications were not disabled", pending=True) == "confirmed"


def test_loudness_free_text_respects_negation_parity_and_hedges() -> None:
    assert _notification_loudness_decision("Notifications are not not loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are not not on", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are not not muted", pending=True) == "declined"
    assert _notification_loudness_decision("Notifications are almost not muted", pending=True) is None
    assert _notification_loudness_decision("Notifications are barely muted", pending=True) is None
    assert _notification_loudness_decision("Notifications are not definitely muted", pending=True) is None
    assert _notification_loudness_decision("Notifications are not certainly loud", pending=True) is None
    assert _notification_loudness_decision("I did not turn off silent mode", pending=True) == "declined"
    assert _notification_loudness_decision("I did not disable silent mode", pending=True) == "declined"
    assert _notification_loudness_decision("I didn't deactivate quiet mode", pending=True) == "declined"
    assert _notification_loudness_decision("The silent mode was not turned off", pending=True) == "declined"
    assert _notification_loudness_decision("Ich habe die Benachrichtigungen nicht lauter gestellt", pending=True) == "declined"
    assert _notification_loudness_decision("I did not make notifications louder", pending=True) == "declined"
    assert _notification_loudness_decision("I did not turn notifications louder", pending=True) == "declined"
    assert (
        _notification_loudness_decision(
            "I turned off silent mode but notifications are still muted", pending=True
        )
        == "declined"
    )
    assert _notification_loudness_decision("I turned off notifications", pending=True) == "declined"
    assert _notification_loudness_decision("I got the sound back", pending=True) == "confirmed"
    assert _notification_loudness_decision("I put the sound on mute", pending=True) == "declined"
    assert _notification_loudness_decision("Ich habe den Ton zurückgebracht", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich habe den Ton ausgemacht", pending=True) == "declined"
    assert _notification_loudness_decision("Ich habe den Ton nicht zurückgebracht", pending=True) == "declined"
    assert _notification_loudness_decision("Er ist laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Er ist stumm", pending=True) == "declined"
    assert _notification_loudness_decision("I brought it back but it is muted", pending=True) == "declined"
    assert _notification_loudness_decision("I brought it back but it is not muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("I made it audible but they are muted", pending=True) == "declined"
    assert _notification_loudness_decision("I made it audible but they are not muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("I turned it up", pending=True) == "confirmed"
    assert _notification_loudness_decision("I raised it", pending=True) == "confirmed"
    assert _notification_loudness_decision("I increased the volume", pending=True) == "confirmed"
    assert _notification_loudness_decision("I made it louder", pending=True) == "confirmed"
    assert _notification_loudness_decision("I set the volume high", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich habe die Lautstärke hochgedreht", pending=True) == "confirmed"
    assert _notification_loudness_decision("I made it louder but they are muted", pending=True) == "declined"
    assert _notification_loudness_decision("I made it louder but they are not muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich habe die Lautstärke hochgedreht, aber sie ist leise", pending=True) == "declined"
    assert _notification_loudness_decision("Ich habe die Lautstärke hochgedreht, aber sie ist laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("I have not turned it up", pending=True) == "declined"
    assert _notification_loudness_decision("Ich habe die Lautstärke nicht hochgedreht", pending=True) == "declined"
    assert _notification_loudness_decision("I did not make it louder", pending=True) == "declined"
    assert _notification_loudness_decision("I did not restore it", pending=True) == "declined"
    assert _notification_loudness_decision("I did not remove the mute", pending=True) == "declined"
    assert _notification_loudness_decision("I did not make it louder but they are not muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("I did not make it louder but they are not muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("I did not make it louder but they are muted", pending=True) == "declined"
    assert _notification_loudness_decision("I did not restore it but it is not muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("I did not restore it but it is muted", pending=True) == "declined"
    assert _notification_loudness_decision("Ich habe es nicht lauter gemacht, aber sie sind laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich habe es nicht lauter gemacht, aber sie sind leise", pending=True) == "declined"
    assert _notification_loudness_decision("I am turning it up", pending=True) is None
    assert _notification_loudness_decision("I restore it", pending=True) is None
    assert _notification_loudness_decision("I bring it back", pending=True) is None
    assert _notification_loudness_decision("Ich entfernte die Stummschaltung", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich entferne die Stummschaltung", pending=True) is None
    assert _notification_loudness_decision("Ich drehte die Lautstärke hoch", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich drehe die Lautstärke hoch", pending=True) is None
    assert _notification_loudness_decision("Make it louder", pending=True) is None
    assert _notification_loudness_decision("Restore it", pending=True) is None
    assert _notification_loudness_decision("Bring it back", pending=True) is None
    assert _notification_loudness_decision("I can restore it", pending=True) is None
    assert _notification_loudness_decision("I can raise it", pending=True) is None
    assert _notification_loudness_decision("I turned it off", pending=True) == "declined"
    assert _notification_loudness_decision("I did it but they are muted", pending=True) == "declined"
    assert _notification_loudness_decision("I did it but they are not muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("I did it but it is muted", pending=True) == "declined"
    assert _notification_loudness_decision("I did not do it but they are muted", pending=True) == "declined"
    assert _notification_loudness_decision("I did not do it but they are not muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("I never did it but they are muted", pending=True) == "declined"
    assert _notification_loudness_decision("I never did it but they are not muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("Benachrichtigungen sind eingeschaltet", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich habe es nicht gemacht", pending=True) == "declined"
    assert _notification_loudness_decision("I did not do it", pending=True) == "declined"
    assert _notification_loudness_decision("Ist nicht erledigt", pending=True) == "declined"
    assert _notification_loudness_decision("Ist jetzt nicht erledigt", pending=True) == "declined"
    assert _notification_loudness_decision("Noch nicht aktiviert", pending=True) == "declined"


def test_loudness_free_text_recognizes_sufficiency_gradients() -> None:
    assert _notification_loudness_decision("Notifications are sufficiently loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are adequately loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind ausreichend laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are insufficiently loud", pending=True) == "declined"
    assert _notification_loudness_decision("Die Nachrichten sind unzureichend laut", pending=True) == "declined"
    assert _notification_loudness_decision("Notifications are not insufficiently loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are barely audible", pending=True) == "declined"
    assert _notification_loudness_decision("Notifications are clearly audible", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are clear enough to hear", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are not clear enough to hear", pending=True) == "declined"
    assert _notification_loudness_decision("Die Nachrichten sind gut hörbar", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind nicht gut hörbar", pending=True) == "declined"
    assert _notification_loudness_decision("I can barely hear notifications", pending=True) == "declined"
    assert _notification_loudness_decision("I can clearly hear notifications", pending=True) == "confirmed"
    assert _notification_loudness_decision("I can barely hear the notification sound", pending=True) == "declined"
    assert _notification_loudness_decision("I can clearly hear the notification sound", pending=True) == "confirmed"
    assert _notification_loudness_decision("I can barely hear the message sound", pending=True) == "declined"
    assert _notification_loudness_decision("I can clearly hear the message sound", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich kann die Benachrichtigungen kaum hören", pending=True) == "declined"
    assert _notification_loudness_decision("Ich kann die Benachrichtigungen deutlich hören", pending=True) == "confirmed"
    assert _notification_loudness_decision("The notification volume is adequate", pending=True) == "confirmed"
    assert _notification_loudness_decision("The notification volume is inadequate", pending=True) == "declined"
    assert _notification_loudness_decision("Notifications are becoming loud enough", pending=True) is None
    assert _notification_loudness_decision("Notifications are getting loud enough", pending=True) is None
    assert _notification_loudness_decision("Notifications have become loud enough", pending=True) == "confirmed"
    assert _notification_loudness_decision(
        "Notifications are becoming loud enough, but they are still quiet", pending=True
    ) == "declined"
    assert _notification_loudness_decision("Die Lautstärke der Nachrichten ist ausreichend", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Lautstärke der Nachrichten ist unzureichend", pending=True) == "declined"
    assert _notification_loudness_decision("Not all notifications are loud enough", pending=True) is None
    assert _notification_loudness_decision("Some notifications are loud enough", pending=True) is None
    assert _notification_loudness_decision("None are sufficiently loud", pending=True) == "declined"
    assert _notification_loudness_decision("Keine sind ausreichend laut", pending=True) == "declined"
    assert _notification_loudness_decision("Not a single notification is loud enough", pending=True) == "declined"
    assert _notification_loudness_decision("Not a single notification is not loud enough", pending=True) == "confirmed"
    assert _notification_loudness_decision("Not a single notification is insufficiently loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("Not all notifications are insufficiently loud", pending=True) is None
    assert _notification_loudness_decision("Some notifications are barely audible", pending=True) is None
    assert _notification_loudness_decision(
        "No notifications are loud enough, but messages are loud enough", pending=True
    ) is None
    assert _notification_loudness_decision(
        "Not a single notification is insufficiently loud, but some notifications are insufficiently loud",
        pending=True,
    ) is None
    assert _notification_loudness_decision(
        "Some notifications are barely audible, but all notifications are loud enough", pending=True
    ) == "confirmed"
    assert _notification_loudness_decision(
        "No notification is loud enough because messages are loud enough", pending=True
    ) is None
    assert _notification_loudness_decision("I can not clearly hear notifications", pending=True) == "declined"
    assert _notification_loudness_decision("I have not set notifications to loud enough", pending=True) == "declined"
    assert _notification_loudness_decision("I could not make notifications loud enough", pending=True) == "declined"
    assert _notification_loudness_decision(
        "I could not make notifications loud enough, but now they are loud enough", pending=True
    ) == "confirmed"
    assert _notification_loudness_decision(
        "I made it loud enough, but it is not loud enough", pending=True
    ) == "declined"
    assert _notification_loudness_decision(
        "I made it not loud enough, but now it is loud enough", pending=True
    ) == "confirmed"
    assert _notification_loudness_decision("Notifications are not inadequate", pending=True) == "confirmed"
    assert _notification_loudness_decision("I do not know if notifications are loud enough", pending=True) is None
    assert _notification_loudness_decision("If I can clearly hear notifications, I am fine", pending=True) is None
    assert _notification_loudness_decision("Please make notifications loud enough", pending=True) is None
    assert _notification_loudness_decision("I can barely hear notifications from the movie", pending=True) is None
    assert _notification_loudness_decision("I can barely hear notifications, but they are loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are loud enough?", pending=True) is None
    assert _notification_loudness_decision("Loud enough", pending=False) is None
    assert _notification_loudness_decision("Not loud enough", pending=False) is None


def test_loudness_free_text_accepts_natural_mute_phrases() -> None:
    assert _notification_loudness_decision("Die Nachrichten sind stumm", pending=True) == "declined"
    assert _notification_loudness_decision("Benachrichtigungen sind ausgeschaltet", pending=True) == "declined"
    assert _notification_loudness_decision("Keine Benachrichtigungen", pending=True) == "declined"


def test_loudness_free_text_distinguishes_negated_mute_terms() -> None:
    assert _notification_loudness_decision("Benachrichtigungen sind nicht stumm", pending=True) == "confirmed"
    assert _notification_loudness_decision("Benachrichtigungen sind nicht lautlos", pending=True) == "confirmed"
    assert _notification_loudness_decision("Benachrichtigungen sind nicht stummgeschaltet", pending=False) == "confirmed"
    assert _notification_loudness_decision("Benachrichtigungen sind nicht laut", pending=True) == "declined"
    assert _notification_loudness_decision("Benachrichtigungen sind stummgeschaltet", pending=True) == "declined"


def test_loudness_free_text_accepts_natural_on_off_and_loud_status_phrases() -> None:
    assert _notification_loudness_decision("Benachrichtigungen sind an", pending=True) == "confirmed"
    assert _notification_loudness_decision("Benachrichtigungen sind aus", pending=True) == "declined"
    assert _notification_loudness_decision("Die Nachrichten sind wieder laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Aktuell stehen die Nachrichten auf laut", pending=False) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind jetzt auf laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ist jetzt laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ist jetzt nicht laut", pending=True) == "declined"
    assert _notification_loudness_decision("Is now loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ist jetzt laut", pending=False) is None
    assert _notification_loudness_decision("Is now loud", pending=False) is None


def test_loudness_free_text_handles_german_subordinate_status_order() -> None:
    assert _notification_loudness_decision("dass die Nachrichten aktiv sind", pending=True) == "confirmed"
    assert _notification_loudness_decision("dass die Nachrichten nicht aktiv sind", pending=True) == "declined"
    assert _notification_loudness_decision("dass die Nachrichten hoerbar sind", pending=False) == "confirmed"
    assert _notification_loudness_decision("dass die Nachrichten nicht hoerbar sind", pending=False) == "declined"


def test_loudness_free_text_accepts_english_notification_status_phrases() -> None:
    assert _notification_loudness_decision("notifications on", pending=True) == "confirmed"
    assert _notification_loudness_decision("notifications off", pending=True) == "declined"
    assert _notification_loudness_decision("notifications are disabled", pending=False) == "declined"
    assert _notification_loudness_decision("messages are loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("messages are muted", pending=True) == "declined"
    assert _notification_loudness_decision("messages are not muted", pending=False) == "confirmed"
    assert _notification_loudness_decision("Notifications have been enabled", pending=True) == "confirmed"
    assert _notification_loudness_decision("I enabled notifications", pending=False) == "confirmed"
    assert _notification_loudness_decision("I have enabled notifications", pending=True) == "confirmed"
    assert _notification_loudness_decision("The notifications have been on since today", pending=False) == "confirmed"
    assert _notification_loudness_decision("Have notifications been enabled", pending=True) is None
    assert _notification_loudness_decision("Has notifications been enabled", pending=False) is None
    assert _notification_loudness_decision("Notifications are active", pending=False) == "confirmed"
    assert _notification_loudness_decision("Notifications are turned on", pending=True) == "confirmed"
    assert _notification_loudness_decision("Benachrichtigungen sind aktiv", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are unmuted", pending=False) == "confirmed"
    assert _notification_loudness_decision("I have unmuted notifications", pending=True) == "confirmed"
    assert _notification_loudness_decision("I turned them on", pending=True) == "confirmed"
    assert _notification_loudness_decision("I switched them on", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich habe Benachrichtigungen laut geschaltet", pending=True) == "confirmed"
    assert _notification_loudness_decision("Benachrichtigungen lautgeschaltet", pending=False) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind lautgeschaltet", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich habe die Nachrichten entstummt", pending=False) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind nicht laut geschaltet", pending=True) == "declined"
    assert _notification_loudness_decision("I took notifications off mute", pending=False) == "confirmed"
    assert _notification_loudness_decision("I removed mute from notifications", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are off mute", pending=False) == "confirmed"
    assert _notification_loudness_decision("Please take notifications off mute", pending=True) is None
    assert _notification_loudness_decision("Remove mute from notifications", pending=True) is None


def test_loudness_free_text_preserves_negation_for_disabled_status() -> None:
    assert _notification_loudness_decision("Benachrichtigungen sind nicht aus", pending=True) == "confirmed"
    assert _notification_loudness_decision("Benachrichtigungen sind nicht ausgeschaltet", pending=True) == "confirmed"
    assert _notification_loudness_decision("Benachrichtigungen sind nicht deaktiviert", pending=False) == "confirmed"
    assert _notification_loudness_decision("notifications are not off", pending=True) == "confirmed"
    assert _notification_loudness_decision("notifications are not disabled", pending=False) == "confirmed"
    assert _notification_loudness_decision("Benachrichtigungen sind ausgeschaltet", pending=True) == "declined"


def test_loudness_free_text_handles_negation_parity_and_explicit_status() -> None:
    assert _notification_loudness_decision("nicht nicht stumm", pending=True) == "declined"
    assert _notification_loudness_decision("not not muted", pending=True) == "declined"
    assert _notification_loudness_decision("keine Benachrichtigungen sind ausgeschaltet", pending=True) == "confirmed"
    assert _notification_loudness_decision("keine Benachrichtigungen sind stumm", pending=True) == "confirmed"
    assert _notification_loudness_decision("I have no notifications on", pending=True) == "declined"
    assert _notification_loudness_decision("No notifications are muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("None of my notifications are muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("Keine der Benachrichtigungen sind stumm", pending=True) == "confirmed"
    assert _notification_loudness_decision("Neither notifications nor messages are muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("Weder Benachrichtigungen noch Nachrichten sind stumm", pending=True) == "confirmed"


def test_loudness_free_text_does_not_leak_negation_across_clauses() -> None:
    assert _notification_loudness_decision("nicht stumm, aber lautlos", pending=True) == "declined"
    assert _notification_loudness_decision("not muted but silenced", pending=False) == "declined"
    assert _notification_loudness_decision("nicht stumm und nicht lautlos", pending=True) == "confirmed"
    assert _notification_loudness_decision("nicht ausgeschaltet, aber deaktiviert", pending=True) == "declined"
    assert _notification_loudness_decision("Notifications are not muted and loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are not muted but loud", pending=False) == "confirmed"
    assert _notification_loudness_decision("Notifications are not muted and not loud", pending=True) == "declined"
    assert _notification_loudness_decision("Notifications are not muted, loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are not muted; loud", pending=False) == "confirmed"
    assert _notification_loudness_decision("Notifications are not muted, not loud", pending=True) == "declined"


def test_loudness_free_text_scopes_completed_actions_to_their_clause() -> None:
    assert _notification_loudness_decision("I turned notifications on but they are muted", pending=True) == "declined"
    assert _notification_loudness_decision("I turned notifications on but they are not muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("I turned notifications on; they are muted", pending=True) == "declined"
    assert _notification_loudness_decision("I turned notifications on. They are not muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("I turned notifications on: they are muted", pending=True) == "declined"
    assert _notification_loudness_decision("I have enabled notifications; they are disabled", pending=True) == "declined"
    assert _notification_loudness_decision("I turned notifications on; they are off", pending=False) == "declined"
    assert _notification_loudness_decision("I turned notifications off but they are not muted", pending=False) == "declined"
    assert _notification_loudness_decision("I did not turn notifications off but they are on", pending=True) == "confirmed"
    assert _notification_loudness_decision("I did not turn notifications off but they are muted", pending=True) == "declined"


def test_loudness_free_text_scopes_pronoun_statuses_after_actions() -> None:
    assert _notification_loudness_decision("I turned them on but they are muted", pending=True) == "declined"
    assert _notification_loudness_decision("I turned them on but they are not muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("I turned them off but they are loud", pending=True) == "declined"
    assert _notification_loudness_decision("I switched them on; they are loud", pending=False) == "confirmed"
    assert _notification_loudness_decision("Ich schaltete sie an, aber sie sind stumm", pending=True) == "declined"
    assert _notification_loudness_decision("Ich stellte sie laut, aber sie sind stumm", pending=True) is None
    assert _notification_loudness_decision("I set them to loud but they aren't muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("I set them to loud but they are muted", pending=True) is None
    assert _notification_loudness_decision("Die Nachrichten sind laut, aber stumm", pending=True) is None
    assert _notification_loudness_decision("Messages are loud but silent", pending=False) is None


def test_loudness_free_text_preserves_punctuation_clause_boundaries() -> None:
    assert _notification_loudness_decision("nicht stumm, lautlos", pending=True) == "declined"
    assert _notification_loudness_decision("not muted, silenced", pending=False) == "declined"
    assert _notification_loudness_decision("nicht stumm; nicht lautlos", pending=True) == "confirmed"


def test_loudness_free_text_does_not_decide_uncertain_status_statements() -> None:
    assert _notification_loudness_decision("Ich kann nicht sagen, ob die Benachrichtigungen an sind", pending=True) is None
    assert _notification_loudness_decision("Keine Ahnung, ob die Nachrichten stumm sind", pending=True) is None
    assert _notification_loudness_decision("Ich bin mir nicht sicher, ob die Nachrichten nicht lautlos sind", pending=False) is None
    assert _notification_loudness_decision("I am not sure whether messages are muted", pending=True) is None
    assert _notification_loudness_decision("I don't really know whether notifications are on", pending=True) is None
    assert _notification_loudness_decision("I really don't know whether notifications are on", pending=False) is None
    assert _notification_loudness_decision("Ich weiß wirklich nicht, ob Nachrichten laut sind", pending=True) is None
    assert _notification_loudness_decision("Es ist unklar, ob Nachrichten laut sind", pending=True) is None
    assert _notification_loudness_decision("Es ist nicht klar, ob Nachrichten laut sind", pending=False) is None
    assert _notification_loudness_decision("Es ist fraglich, ob Nachrichten laut sind", pending=True) is None
    assert _notification_loudness_decision("Es ist zweifelhaft, ob Nachrichten laut sind", pending=False) is None
    assert _notification_loudness_decision("Es ist nicht eindeutig, ob Nachrichten laut sind", pending=True) is None
    assert _notification_loudness_decision("Es ist ungewiss, ob Nachrichten laut sind", pending=False) is None
    assert _notification_loudness_decision("Maybe notifications are on", pending=False) is None
    assert _notification_loudness_decision("I guess notifications are on", pending=True) is None
    assert _notification_loudness_decision("I suppose messages are muted", pending=False) is None
    assert _notification_loudness_decision("Someone told me notifications are on", pending=True) is None
    assert _notification_loudness_decision("They told me notifications are on", pending=False) is None
    assert _notification_loudness_decision("I heard that notifications are not muted", pending=True) is None
    assert _notification_loudness_decision("I heard notifications are on", pending=True) is None
    assert _notification_loudness_decision("Reportedly notifications are on", pending=False) is None
    assert _notification_loudness_decision("Notifications are allegedly on", pending=True) is None
    assert _notification_loudness_decision("Notifications are supposedly on", pending=False) is None
    assert _notification_loudness_decision("Perhaps notifications are enabled", pending=True) is None
    assert _notification_loudness_decision("Presumably notifications are on", pending=False) is None
    assert _notification_loudness_decision("Ich vermute, dass Benachrichtigungen an sind", pending=True) is None
    assert _notification_loudness_decision("Ich schätze, die Nachrichten sind laut", pending=False) is None
    assert _notification_loudness_decision("Ich nehme an, Benachrichtigungen sind an", pending=True) is None
    assert _notification_loudness_decision("I hope notifications are on", pending=True) is None
    assert _notification_loudness_decision("Hopefully messages are muted", pending=False) is None
    assert _notification_loudness_decision("I pray notifications are on", pending=True) is None
    assert _notification_loudness_decision("Hoffentlich sind Benachrichtigungen an", pending=False) is None
    assert _notification_loudness_decision("Ich hoffe, die Nachrichten sind laut", pending=True) is None
    assert _notification_loudness_decision("I cannot confirm notifications are on", pending=True) is None
    assert _notification_loudness_decision("I can't confirm notifications are on", pending=False) is None
    assert _notification_loudness_decision("I cannot verify notifications are on", pending=True) is None
    assert _notification_loudness_decision("I am unable to verify notifications are on", pending=False) is None
    assert _notification_loudness_decision("Ich kann nicht bestätigen, dass Benachrichtigungen an sind", pending=True) is None
    assert _notification_loudness_decision("I can confirm notifications are on", pending=True) == "confirmed"
    assert _notification_loudness_decision("I am not able to confirm notifications are on", pending=True) is None
    assert _notification_loudness_decision("I am unable to tell if notifications are on", pending=False) is None
    assert _notification_loudness_decision("I don't have enough information to know if notifications are on", pending=True) is None
    assert _notification_loudness_decision("I have no way to know if notifications are on", pending=False) is None
    assert _notification_loudness_decision("I cannot be sure notifications are on", pending=True) is None
    assert _notification_loudness_decision("I am not absolutely sure notifications are on", pending=False) is None
    assert _notification_loudness_decision("I am not convinced notifications are on", pending=True) is None
    assert _notification_loudness_decision("I am convinced notifications are on", pending=True) == "confirmed"
    assert _notification_loudness_decision("Someone says notifications are on", pending=True) is None
    assert _notification_loudness_decision("According to the user, notifications are on", pending=True) is None
    assert _notification_loudness_decision("I have no proof notifications are on", pending=True) is None
    assert _notification_loudness_decision("I can prove notifications are on", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich kann beweisen, dass Nachrichten nicht stumm sind", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are at the moment loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are just now loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind im Moment laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind zurzeit laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind gegenwärtig laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("I do not doubt notifications are on", pending=True) == "confirmed"
    assert _notification_loudness_decision("I do not dispute notifications are on", pending=True) == "confirmed"
    assert _notification_loudness_decision("It is impossible that notifications are on", pending=True) == "declined"
    assert _notification_loudness_decision("It is not impossible that notifications are on", pending=True) is None
    assert _notification_loudness_decision("Es ist unmöglich, dass Nachrichten an sind", pending=True) == "declined"
    assert _notification_loudness_decision("It is possible that notifications are on", pending=True) is None
    assert _notification_loudness_decision("It is likely that notifications are on", pending=True) is None
    assert _notification_loudness_decision("It is necessary that notifications are on", pending=True) is None
    assert _notification_loudness_decision("It is not possible that notifications are on", pending=True) == "declined"
    assert _notification_loudness_decision("Es ist möglich, dass Nachrichten an sind", pending=True) is None
    assert _notification_loudness_decision("Es ist wahrscheinlich, dass Nachrichten an sind", pending=True) is None
    assert _notification_loudness_decision("I should not turn notifications off", pending=True) is None
    assert _notification_loudness_decision("I must not turn notifications off", pending=False) is None
    assert _notification_loudness_decision("I cannot turn notifications off", pending=True) is None
    assert _notification_loudness_decision("I shouldn't turn notifications off", pending=False) is None
    assert _notification_loudness_decision("I wouldn't turn notifications off", pending=True) is None
    assert _notification_loudness_decision("I don't need to turn notifications off", pending=False) is None
    assert _notification_loudness_decision("I should keep notifications on", pending=True) is None
    assert _notification_loudness_decision("I must keep notifications on", pending=False) is None
    assert _notification_loudness_decision("Die Nachrichten sollten inzwischen stumm sein", pending=True) is None
    assert _notification_loudness_decision("Die Nachrichten könnten inzwischen nicht stumm sein", pending=True) is None
    assert _notification_loudness_decision("Die Nachrichten dürfen inzwischen nicht stumm sein", pending=True) is None
    assert _notification_loudness_decision("Die Nachrichten dürften inzwischen laut sein", pending=True) is None
    assert _notification_loudness_decision("I can't remember whether notifications are on", pending=True) is None
    assert _notification_loudness_decision("I cannot remember if notifications are on", pending=False) is None
    assert _notification_loudness_decision("I forgot whether messages are muted", pending=True) is None
    assert _notification_loudness_decision("I don't remember if notifications are enabled", pending=False) is None
    assert _notification_loudness_decision("I am unclear whether notifications are on", pending=True) is None
    assert _notification_loudness_decision("I can't recall if messages are muted", pending=False) is None
    assert _notification_loudness_decision("Ich erinnere mich nicht, ob Benachrichtigungen an sind", pending=True) is None
    assert _notification_loudness_decision("I have to check if notifications are on", pending=True) is None
    assert _notification_loudness_decision("I should check if notifications are on", pending=False) is None
    assert _notification_loudness_decision("I am checking whether messages are muted", pending=True) is None
    assert _notification_loudness_decision("Ich muss prüfen, ob Benachrichtigungen an sind", pending=False) is None
    assert _notification_loudness_decision("I am trying to turn notifications on", pending=True) is None
    assert _notification_loudness_decision("I am about to turn notifications on", pending=False) is None
    assert _notification_loudness_decision("I am working on turning notifications on", pending=True) is None
    assert _notification_loudness_decision("I am in the process of turning notifications on", pending=False) is None
    assert _notification_loudness_decision("Ich versuche, Benachrichtigungen anzuschalten", pending=True) is None
    assert _notification_loudness_decision("I suspect notifications are on", pending=True) is None
    assert _notification_loudness_decision("I doubt messages are muted", pending=False) is None
    assert _notification_loudness_decision("Apparently notifications are on", pending=True) is None
    assert _notification_loudness_decision("It seems notifications are on", pending=False) is None
    assert _notification_loudness_decision("As far as I know notifications are on", pending=True) is None
    assert _notification_loudness_decision("I am pretty sure notifications are on", pending=False) is None
    assert _notification_loudness_decision("Anscheinend sind Benachrichtigungen an", pending=True) is None


def test_loudness_free_text_does_not_decide_hedged_observations() -> None:
    assert _notification_loudness_decision("Notifications appear to be on", pending=True) is None
    assert _notification_loudness_decision("Notifications appear to be muted", pending=False) is None
    assert _notification_loudness_decision("Notifications look like they are on", pending=True) is None
    assert _notification_loudness_decision("It looks like notifications are on", pending=False) is None
    assert _notification_loudness_decision("Nachrichten scheinen laut zu sein", pending=True) is None
    assert _notification_loudness_decision("Nachrichten wirken laut", pending=False) is None
    assert _notification_loudness_decision("Es sieht so aus, als wären die Nachrichten laut", pending=True) is None
    assert _notification_loudness_decision("I can confirm notifications appear to be on", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich kann bestätigen, dass Nachrichten offenbar laut sind", pending=False) == "confirmed"


def test_loudness_free_text_does_not_decide_hearsay_status_statements() -> None:
    assert _notification_loudness_decision("Notifications are said to be on", pending=True) is None
    assert _notification_loudness_decision("Notifications are believed to be muted", pending=False) is None
    assert _notification_loudness_decision("It is said that notifications are on", pending=True) is None
    assert _notification_loudness_decision("It is believed that notifications are on", pending=False) is None
    assert _notification_loudness_decision("I was told that notifications are not muted", pending=True) is None
    assert _notification_loudness_decision("As reported notifications are on", pending=False) is None
    assert _notification_loudness_decision("Es heißt, die Nachrichten sind laut", pending=True) is None
    assert _notification_loudness_decision("Mir wurde gesagt, dass Nachrichten laut sind", pending=False) is None
    assert _notification_loudness_decision("I can confirm notifications are on", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are on", pending=False) == "confirmed"


def test_loudness_free_text_does_not_decide_unverified_status_statements() -> None:
    assert _notification_loudness_decision("I have not checked and notifications are on", pending=True) is None
    assert _notification_loudness_decision("I haven't checked but notifications are on", pending=False) is None
    assert _notification_loudness_decision("I did not verify and notifications are not muted", pending=True) is None
    assert _notification_loudness_decision("I didn't verify that notifications are on", pending=False) is None
    assert _notification_loudness_decision("I have not confirmed notifications are on", pending=True) is None
    assert _notification_loudness_decision("Ich habe nicht geprüft, aber die Nachrichten sind laut", pending=True) is None
    assert _notification_loudness_decision("Ich habe nicht überprüft, ob Nachrichten laut sind", pending=False) is None
    assert _notification_loudness_decision("Die Nachrichten sind ungeprüft laut", pending=True) is None


def test_loudness_free_text_inverts_explicit_proposition_negation() -> None:
    assert _notification_loudness_decision("I deny that notifications are muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("I deny that notifications are on", pending=False) == "declined"
    assert _notification_loudness_decision("It is not true that notifications are muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("It is not true that notifications are on", pending=True) == "declined"
    assert _notification_loudness_decision("Ich bestreite, dass die Nachrichten stumm sind", pending=True) == "confirmed"
    assert _notification_loudness_decision("Es stimmt nicht, dass die Nachrichten laut sind", pending=False) == "declined"
    assert _notification_loudness_decision("I do not deny that notifications are on", pending=True) is None


def test_loudness_free_text_does_not_treat_imperative_as_confirmation() -> None:
    assert _notification_loudness_decision("Stell die Nachrichten auf laut", pending=True) is None
    assert _notification_loudness_decision("Die Nachrichten sind auf laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten stehen auf laut", pending=False) == "confirmed"


def test_loudness_free_text_does_not_decide_questions_or_requests() -> None:
    assert _notification_loudness_decision("Sind die Benachrichtigungen an?", pending=True) is None
    assert _notification_loudness_decision("Sind die Nachrichten nicht stumm?", pending=True) is None
    assert _notification_loudness_decision("Are notifications on?", pending=True) is None
    assert _notification_loudness_decision("Weißt du, ob die Benachrichtigungen an sind?", pending=False) is None
    assert _notification_loudness_decision("Bitte stell sicher, dass die Benachrichtigungen an sind", pending=True) is None
    assert _notification_loudness_decision("Stell sicher, dass die Nachrichten nicht stumm sind", pending=False) is None
    assert _notification_loudness_decision("Die Benachrichtigungen sind an.", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ist laut gestellt", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ist auf laut", pending=False) == "confirmed"
    assert _notification_loudness_decision("Is muted", pending=True) == "declined"
    assert _notification_loudness_decision("Nachrichten sind laut, oder", pending=True) is None
    assert _notification_loudness_decision("Notifications are on, right", pending=False) is None
    assert _notification_loudness_decision("Messages are muted, correct", pending=True) is None
    assert _notification_loudness_decision("Tell me if notifications are on", pending=True) is None
    assert _notification_loudness_decision("Let me know if messages are muted", pending=False) is None
    assert _notification_loudness_decision("Please tell me if notifications are on", pending=True) is None
    assert _notification_loudness_decision("I wonder whether messages are muted", pending=False) is None
    assert _notification_loudness_decision("What if notifications are on", pending=True) is None
    assert _notification_loudness_decision("How do I know notifications are on", pending=False) is None
    assert _notification_loudness_decision("Whether notifications are on", pending=True) is None
    assert _notification_loudness_decision("Whether or not notifications are on", pending=False) is None
    assert _notification_loudness_decision("In theory notifications are on", pending=True) is None
    assert _notification_loudness_decision("Notifications are on or off", pending=True) is None
    assert _notification_loudness_decision("Messages are loud or muted", pending=False) is None
    assert _notification_loudness_decision("Notifications are audible or muted", pending=True) is None
    assert _notification_loudness_decision("Messages are visible or hidden", pending=False) is None
    assert _notification_loudness_decision("Benachrichtigungen sind an oder aus", pending=True) is None


def test_loudness_free_text_does_not_decide_english_and_inverted_questions() -> None:
    assert _notification_loudness_decision("Can messages be muted", pending=True) is None
    assert _notification_loudness_decision("Can notifications be on", pending=False) is None
    assert _notification_loudness_decision("Could you check if messages are muted", pending=True) is None
    assert _notification_loudness_decision("Will notifications be on", pending=False) is None
    assert _notification_loudness_decision("Would messages be loud", pending=True) is None
    assert _notification_loudness_decision("Kann man Nachrichten stumm schalten", pending=False) is None
    assert _notification_loudness_decision("Können Benachrichtigungen an sein", pending=True) is None


def test_loudness_free_text_recognizes_message_and_push_context() -> None:
    assert _notification_loudness_decision("Die Nachrichten sind ausgeschaltet", pending=False) == "declined"
    assert _notification_loudness_decision("Die Nachrichten sind nicht ausgeschaltet", pending=False) == "confirmed"
    assert _notification_loudness_decision("Messages are disabled", pending=False) == "declined"
    assert _notification_loudness_decision("Messages are not disabled", pending=False) == "confirmed"
    assert _notification_loudness_decision("Push ist ausgeschaltet", pending=False) == "declined"
    assert _notification_loudness_decision("Push ist nicht ausgeschaltet", pending=False) == "confirmed"


def test_loudness_free_text_ignores_unrelated_loudness_subjects() -> None:
    assert _notification_loudness_decision("Das Radio ist laut", pending=True) is None
    assert _notification_loudness_decision("I am not loud", pending=True) is None
    assert _notification_loudness_decision("The phone is muted", pending=True) is None
    assert _notification_loudness_decision("Phone is muted", pending=True) is None
    assert _notification_loudness_decision("My phone is off", pending=True) is None
    assert _notification_loudness_decision("I am not a notification that is loud", pending=True) is None
    assert _notification_loudness_decision("That isn't a notification that is muted", pending=False) is None
    assert _notification_loudness_decision("I don't have any notifications that are loud", pending=True) is None
    assert _notification_loudness_decision("I don't have any notifications that are muted", pending=False) is None
    assert _notification_loudness_decision("I have no notifications that are loud", pending=True) is None
    assert _notification_loudness_decision("I have no notification sound", pending=True) == "declined"
    assert _notification_loudness_decision("Ich habe keine Nachricht, die laut ist", pending=True) is None
    assert _notification_loudness_decision("Ich habe keine Nachrichten, welche stumm sind", pending=False) is None
    assert _notification_loudness_decision("Es gibt keine Nachrichten, die laut sind", pending=True) is None
    assert _notification_loudness_decision("Keine Benachrichtigung, die stumm ist", pending=False) is None
    assert _notification_loudness_decision("Keine Nachrichten sind laut", pending=True) == "declined"
    assert _notification_loudness_decision("Es gibt keine hörbaren Nachrichten", pending=True) == "declined"
    assert _notification_loudness_decision("Es gibt keine unhörbaren Nachrichten", pending=False) == "confirmed"
    assert _notification_loudness_decision("Keine stummgeschalteten Nachrichten", pending=True) == "confirmed"
    assert _notification_loudness_decision("Keine abgeschalteten Nachrichten", pending=False) == "confirmed"
    assert _notification_loudness_decision("Keine deaktivierten Nachrichten", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind laut", pending=True) == "confirmed"


def test_loudness_free_text_respects_negated_completion_phrases() -> None:
    assert _notification_loudness_decision("Ich habe noch nichts gemacht", pending=True) == "declined"
    assert _notification_loudness_decision("Ich habe nichts erledigt", pending=True) == "declined"
    assert _notification_loudness_decision("Ich habe nichts aktiviert", pending=True) == "declined"
    assert _notification_loudness_decision("Ich habe nix eingeschaltet", pending=True) == "declined"
    assert _notification_loudness_decision("Ich habe nichts laut gestellt", pending=False) == "declined"


def test_loudness_free_text_accepts_short_pending_action_replies() -> None:
    assert _notification_loudness_decision("ja hab ich", pending=True) == "confirmed"
    assert _notification_loudness_decision("jo habe ich", pending=True) == "confirmed"
    assert _notification_loudness_decision("yes I did", pending=True) == "confirmed"
    assert _notification_loudness_decision("ja hab ich nicht", pending=True) == "declined"
    assert _notification_loudness_decision("okay, habe ich nicht", pending=True) == "declined"
    assert _notification_loudness_decision("nee hab ich nicht", pending=True) == "declined"
    assert _notification_loudness_decision("nein habe ich nicht", pending=True) == "declined"


def test_loudness_free_text_accepts_completion_synonyms() -> None:
    assert _notification_loudness_decision("Ich habe es getan", pending=True) == "confirmed"
    assert _notification_loudness_decision("fertig", pending=True) == "confirmed"
    assert _notification_loudness_decision("I am done", pending=True) == "confirmed"
    assert _notification_loudness_decision("I am already finished", pending=True) == "confirmed"
    assert _notification_loudness_decision("I am not finished yet", pending=True) == "declined"
    assert _notification_loudness_decision("All set", pending=True) == "confirmed"
    assert _notification_loudness_decision("I took care of it", pending=True) == "confirmed"
    assert _notification_loudness_decision("I have taken care of it", pending=True) == "confirmed"
    assert _notification_loudness_decision("I handled it", pending=True) == "confirmed"
    assert _notification_loudness_decision("I wrapped it up", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich habe mich darum gekümmert", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich habe es abgeschlossen", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich bin damit durch", pending=True) == "confirmed"
    assert _notification_loudness_decision("I am taking care of it", pending=True) is None
    assert _notification_loudness_decision("I will take care of it", pending=True) is None
    assert _notification_loudness_decision("I want it done", pending=True) is None
    assert _notification_loudness_decision("I did not take care of it", pending=True) == "declined"
    assert _notification_loudness_decision("Ich habe mich nicht darum gekümmert", pending=True) == "declined"
    assert _notification_loudness_decision("I completed it", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich habe es geschafft", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich bin nicht fertig", pending=True) == "declined"
    assert _notification_loudness_decision("I am not done", pending=True) == "declined"


def test_loudness_free_text_respects_contracted_english_negations() -> None:
    assert _notification_loudness_decision("I haven't done it", pending=True) == "declined"
    assert _notification_loudness_decision("I haven't completed it", pending=True) == "declined"
    assert _notification_loudness_decision("I didn't do it", pending=True) == "declined"
    assert _notification_loudness_decision("No, I didn't", pending=True) == "declined"
    assert _notification_loudness_decision("No, I haven't", pending=True) == "declined"
    assert _notification_loudness_decision("No, not yet", pending=True) == "declined"
    assert _notification_loudness_decision("Nein, ich habe es getan", pending=True) == "confirmed"
    assert _notification_loudness_decision("Nein, ich habe es nicht getan", pending=True) == "declined"
    assert _notification_loudness_decision("I haven't muted the messages", pending=True) == "confirmed"
    assert _notification_loudness_decision("I didn't mute notifications", pending=False) == "confirmed"
    assert _notification_loudness_decision("I haven't disabled notifications", pending=False) == "confirmed"


def test_loudness_free_text_rejects_negated_positive_status_substrings() -> None:
    assert _notification_loudness_decision("Notifications aren't on", pending=True) == "declined"
    assert _notification_loudness_decision("Notifications aren't enabled", pending=False) == "declined"
    assert _notification_loudness_decision("Messages aren't loud", pending=True) == "declined"
    assert _notification_loudness_decision("The messages are not loud", pending=False) == "declined"
    assert _notification_loudness_decision("The messages are not on", pending=False) == "declined"
    assert _notification_loudness_decision("I don't have notifications on", pending=True) == "declined"
    assert _notification_loudness_decision("I don't have notifications enabled", pending=False) == "declined"


def test_loudness_free_text_rejects_contracted_uncertainty_markers() -> None:
    assert _notification_loudness_decision("I don't think notifications are on", pending=True) is None
    assert _notification_loudness_decision("I don’t think notifications are on", pending=True) is None
    assert _notification_loudness_decision("I don't believe messages are loud", pending=False) is None
    assert _notification_loudness_decision("I can't tell if messages are muted", pending=True) is None
    assert _notification_loudness_decision("I can’t tell if messages are muted", pending=True) is None
    assert _notification_loudness_decision("I have no idea whether notifications are enabled", pending=False) is None
    assert _notification_loudness_decision("I am unsure whether messages are loud", pending=True) is None


def test_loudness_free_text_rejects_explicit_english_uncertainty_markers() -> None:
    assert _notification_loudness_decision("I do not know if notifications are on", pending=True) is None
    assert _notification_loudness_decision("I do not think notifications are on", pending=False) is None
    assert _notification_loudness_decision("I do not believe messages are loud", pending=True) is None
    assert _notification_loudness_decision("I didn't know notifications were on", pending=True) is None
    assert _notification_loudness_decision("I did not believe messages were loud", pending=False) is None
    assert _notification_loudness_decision("Ich wusste nicht, dass Benachrichtigungen an sind", pending=True) is None


def test_loudness_free_text_does_not_confirm_uncertain_short_completion_replies() -> None:
    assert _notification_loudness_decision("Ich weiß nicht, ob ich es gemacht habe", pending=True) is None
    assert _notification_loudness_decision("Ich glaube, ich habe es gemacht", pending=True) is None
    assert _notification_loudness_decision("I am not sure if I have done it", pending=True) is None
    assert _notification_loudness_decision("I think I have done it", pending=True) is None


def test_loudness_free_text_recognizes_explicit_unmute_forms() -> None:
    assert _notification_loudness_decision("I removed the mute from messages", pending=True) == "confirmed"
    assert _notification_loudness_decision("I took the messages off mute", pending=False) == "confirmed"
    assert _notification_loudness_decision("Ich habe den Lautlosmodus für Nachrichten ausgeschaltet", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich habe den Stummmodus ausgemacht", pending=False) == "confirmed"


def test_loudness_free_text_recognizes_current_status_with_modifiers() -> None:
    assert _notification_loudness_decision("Die Benachrichtigungen sind jetzt laut", pending=False) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind wieder hörbar", pending=True) == "confirmed"
    assert _notification_loudness_decision("Messages are currently audible", pending=False) == "confirmed"
    assert _notification_loudness_decision("Notifications are now enabled", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are again loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are again muted", pending=False) == "declined"
    assert _notification_loudness_decision("Notifications are again not muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are definitely on", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are certainly muted", pending=False) == "declined"
    assert _notification_loudness_decision("Notifications are clearly not muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Benachrichtigungen sind sicher an", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind eindeutig stumm", pending=False) == "declined"
    assert _notification_loudness_decision("Die Nachrichten sind offensichtlich nicht laut", pending=True) == "declined"
    assert _notification_loudness_decision("Notifications are really on", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are actually muted", pending=False) == "declined"
    assert _notification_loudness_decision("Notifications are truly not muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are indeed on", pending=False) == "confirmed"
    assert _notification_loudness_decision("Notifications are for sure on", pending=True) == "confirmed"
    assert _notification_loudness_decision("Benachrichtigungen sind wirklich an", pending=True) == "confirmed"
    assert _notification_loudness_decision("Benachrichtigungen sind tatsächlich stumm", pending=False) == "declined"
    assert _notification_loudness_decision("No doubt notifications are on", pending=True) == "confirmed"
    assert _notification_loudness_decision("There is no doubt notifications are on", pending=False) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind in der Tat laut", pending=True) == "confirmed"


def test_loudness_free_text_recognizes_persistent_current_statuses() -> None:
    assert _notification_loudness_decision("Notifications remain loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications stayed muted", pending=False) == "declined"
    assert _notification_loudness_decision("Notifications remained not muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten bleiben hörbar", pending=False) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten blieben nicht stumm", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind noch nicht stumm", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind noch nicht laut", pending=True) == "declined"
    assert _notification_loudness_decision("Die Nachrichten sind weiterhin laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind weiterhin nicht laut", pending=True) == "declined"
    assert _notification_loudness_decision("Die Nachrichten sind immer noch laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind immer noch nicht laut", pending=True) == "declined"
    assert _notification_loudness_decision("Die Nachrichten sind nach wie vor laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind nach wie vor nicht laut", pending=True) == "declined"
    assert _notification_loudness_decision("Notifications continue to be loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are continuing to be loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications continue to be not loud", pending=True) == "declined"
    assert _notification_loudness_decision("Die Nachrichten sind noch immer laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind noch immer nicht laut", pending=True) == "declined"
    assert _notification_loudness_decision("Die Nachrichten sind dauerhaft laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind permanent laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind fortwährend laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind kontinuierlich laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are permanently loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are persistently loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are continuously loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are indefinitely loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are continually loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are durably loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind ab jetzt laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind seit heute laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind seitdem laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind derzeit laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind momentan laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind bislang laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind bisher laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind bis jetzt laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind bis heute laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind inzwischen laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind mittlerweile laut", pending=True) == "confirmed"
    assert _notification_loudness_decision(
        "Die Nachrichten waren stumm, aber inzwischen sind sie laut", pending=True
    ) == "confirmed"
    assert _notification_loudness_decision("Notifications are not no longer muted", pending=True) == "declined"
    assert _notification_loudness_decision("Notifications are not no longer loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind nicht mehr nicht laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind nicht länger nicht stumm", pending=True) == "declined"
    assert _notification_loudness_decision(
        "The notifications were muted, but since then they are loud", pending=True
    ) == "confirmed"
    assert _notification_loudness_decision(
        "The notifications were muted, but meanwhile they are loud", pending=True
    ) == "confirmed"
    assert _notification_loudness_decision(
        "The notifications were muted, but in the meantime they are loud", pending=True
    ) == "confirmed"
    assert _notification_loudness_decision(
        "The notifications were muted, but ever since they are loud", pending=True
    ) == "confirmed"
    assert _notification_loudness_decision(
        "The notifications were muted, but from then on they are loud", pending=True
    ) == "confirmed"
    assert _notification_loudness_decision(
        "The notifications were muted, but from then on they are muted", pending=True
    ) == "declined"
    assert _notification_loudness_decision(
        "The notifications were muted, but from then on they are not muted", pending=True
    ) == "confirmed"
    assert _notification_loudness_decision("Notifications have been loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications have been loud so far", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications have not been loud", pending=True) == "declined"
    assert _notification_loudness_decision("Notifications had been loud", pending=True) is None
    assert _notification_loudness_decision("I have been loud", pending=True) is None
    assert _notification_loudness_decision("I have not been loud", pending=True) is None
    assert _notification_loudness_decision("Notifications are muted from now on", pending=True) == "declined"
    assert _notification_loudness_decision("Notifications are not muted from now on", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are muted from this point on", pending=True) == "declined"
    assert _notification_loudness_decision("Notifications are not muted from this point on", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are on now", pending=True) == "confirmed"
    assert _notification_loudness_decision("I remain loud", pending=True) is None
    assert _notification_loudness_decision("Remain loud", pending=False) is None


def test_loudness_free_text_recognizes_returned_sound_states() -> None:
    assert _notification_loudness_decision("Notifications are back on", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are back to being loud", pending=False) == "confirmed"
    assert _notification_loudness_decision("Notifications came back on", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications have returned to being loud", pending=False) == "confirmed"
    assert _notification_loudness_decision("The sound returned", pending=True) == "confirmed"
    assert _notification_loudness_decision("The sound came back", pending=False) == "confirmed"
    assert _notification_loudness_decision("The sound has returned", pending=True) == "confirmed"
    assert _notification_loudness_decision("The sound was restored", pending=False) == "confirmed"
    assert _notification_loudness_decision("The notification sound was brought back", pending=True) == "confirmed"
    assert _notification_loudness_decision("The sound is gone again", pending=False) == "declined"
    assert _notification_loudness_decision("Der Nachrichtenton kam zurück", pending=True) == "confirmed"
    assert _notification_loudness_decision("Der Ton ist zurückgekehrt", pending=False) == "confirmed"
    assert _notification_loudness_decision("Notifications were restored", pending=True) is None
    assert _notification_loudness_decision("The sound was not restored", pending=False) is None


def test_loudness_free_text_recognizes_lost_and_reappeared_notifications() -> None:
    assert _notification_loudness_decision("Notifications disappeared", pending=True) == "declined"
    assert _notification_loudness_decision("Notifications no longer appear", pending=False) == "declined"
    assert _notification_loudness_decision("Messages stopped making a sound", pending=True) == "declined"
    assert _notification_loudness_decision("The notification sound stopped", pending=False) == "declined"
    assert _notification_loudness_decision("I lost notification sound", pending=True) == "declined"
    assert _notification_loudness_decision("The sound was lost", pending=False) == "declined"
    assert _notification_loudness_decision("Die Benachrichtigungen sind verschwunden", pending=True) == "declined"
    assert _notification_loudness_decision("Der Nachrichtenton ist weg", pending=False) == "declined"
    assert _notification_loudness_decision("Notifications came back", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications reappeared", pending=False) == "confirmed"
    assert _notification_loudness_decision("Messages started ringing", pending=True) == "confirmed"
    assert _notification_loudness_decision("I got the notification sound back", pending=False) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind wieder da", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Benachrichtigungen tauchen wieder auf", pending=False) == "confirmed"


def test_loudness_free_text_prioritizes_latest_transition_clause() -> None:
    assert _notification_loudness_decision("Notifications disappeared, but they are back", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications stopped ringing, but they started again", pending=False) == "confirmed"
    assert _notification_loudness_decision("Notifications were silent, but now the sound returned", pending=True) == "confirmed"
    assert _notification_loudness_decision("I lost notification sound, but it came back", pending=False) == "confirmed"
    assert _notification_loudness_decision("Notifications are loud, but the sound stopped", pending=True) == "declined"
    assert _notification_loudness_decision("Notifications are muted, but now they are loud", pending=False) == "confirmed"
    assert _notification_loudness_decision("Notifications are muted, but the sound came back", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications disappeared and reappeared", pending=False) == "confirmed"
    assert _notification_loudness_decision("Notifications disappeared and stayed gone", pending=True) == "declined"
    assert _notification_loudness_decision("Notifications came back and disappeared", pending=False) == "declined"
    assert _notification_loudness_decision("Notifications are muted but audible", pending=True) is None
    assert _notification_loudness_decision("Notifications are loud but inaudible", pending=False) is None
    assert _notification_loudness_decision("Die Nachrichten waren stumm, aber jetzt sind sie laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten verschwanden, aber sind wieder da", pending=False) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten verschwanden und blieben weg", pending=True) == "declined"


def test_loudness_free_text_prioritizes_current_status_over_intent() -> None:
    assert _notification_loudness_decision("I want notifications on, but they are muted", pending=True) == "declined"
    assert _notification_loudness_decision("I want notifications on, but they are loud", pending=False) == "confirmed"
    assert _notification_loudness_decision("I plan to unmute notifications, but they are muted", pending=True) == "declined"
    assert _notification_loudness_decision("I am trying to unmute notifications, but they are loud", pending=False) == "confirmed"
    assert _notification_loudness_decision("I will mute notifications, but they are loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("I wanted notifications loud, but they are not loud", pending=False) == "declined"
    assert _notification_loudness_decision("Notifications should be loud, but they are muted", pending=True) == "declined"
    assert _notification_loudness_decision("Notifications might be muted, but they are loud", pending=False) == "confirmed"
    assert _notification_loudness_decision("I cannot unmute notifications, but they are loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("I failed to unmute notifications, but they are loud", pending=False) == "confirmed"
    assert _notification_loudness_decision("Ich möchte die Nachrichten laut, aber sie sind stumm", pending=True) == "declined"
    assert _notification_loudness_decision("Ich möchte die Nachrichten laut, aber sie sind laut", pending=False) == "confirmed"


def test_loudness_free_text_handles_volume_degree_words() -> None:
    assert _notification_loudness_decision("Notifications are quieter", pending=True) == "declined"
    assert _notification_loudness_decision("Notifications are the quietest", pending=False) == "declined"
    assert _notification_loudness_decision("Notifications are not quiet", pending=True) == "confirmed"
    assert _notification_loudness_decision("Messages are softly audible", pending=False) == "declined"
    assert _notification_loudness_decision("Die Nachrichten sind leise", pending=True) == "declined"
    assert _notification_loudness_decision("Die Nachrichten sind leiser", pending=False) == "declined"
    assert _notification_loudness_decision("Die Nachrichten sind nicht leise", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are louder", pending=False) == "confirmed"
    assert _notification_loudness_decision("Notifications are not louder", pending=True) == "declined"
    assert _notification_loudness_decision("Notifications got quieter", pending=False) == "declined"
    assert _notification_loudness_decision("Notifications got louder", pending=True) == "confirmed"


def test_loudness_free_text_recognizes_audibility_reports() -> None:
    assert _notification_loudness_decision("Die Nachrichten klingeln jetzt", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich kann die Nachrichten jetzt hören", pending=False) == "confirmed"
    assert _notification_loudness_decision("I hear notifications", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications ring", pending=False) == "confirmed"
    assert _notification_loudness_decision("Ich kann die Nachrichten nicht hören", pending=True) == "declined"
    assert _notification_loudness_decision("I cannot hear notifications", pending=False) == "declined"
    assert _notification_loudness_decision("I couldn't hear notifications", pending=True) == "declined"
    assert _notification_loudness_decision("I could not hear message notifications", pending=False) == "declined"
    assert _notification_loudness_decision("Messages don't ring", pending=True) == "declined"


def test_loudness_free_text_recognizes_explicit_confirmation_evidence() -> None:
    assert _notification_loudness_decision("Ich kann bestätigen, dass Benachrichtigungen an sind", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich kann belegen, dass Benachrichtigungen an sind", pending=False) == "confirmed"
    assert _notification_loudness_decision("Ich habe die Benachrichtigungen bestätigt", pending=True) == "confirmed"


def test_loudness_free_text_separates_verification_questions_from_results() -> None:
    assert _notification_loudness_decision("I checked if notifications are on", pending=True) is None
    assert _notification_loudness_decision("I checked whether messages are muted", pending=True) is None
    assert _notification_loudness_decision("I verified whether notifications are on", pending=False) is None
    assert _notification_loudness_decision("Ich habe geprüft, ob die Nachrichten laut sind", pending=True) is None
    assert _notification_loudness_decision("I checked and notifications are on", pending=True) == "confirmed"
    assert _notification_loudness_decision("I checked and they are on", pending=True) == "confirmed"
    assert _notification_loudness_decision("I checked and they are not muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("I made sure notifications are not muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("I made sure they are on", pending=True) == "confirmed"
    assert _notification_loudness_decision("I made sure they are not muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("I confirmed that notifications are muted", pending=True) == "declined"


def test_loudness_free_text_rejects_status_requests_as_confirmations() -> None:
    for request in (
        "Please confirm notifications are on",
        "Please verify notifications are not muted",
        "Check whether notifications are on",
        "Make sure notifications are on",
        "Ensure notifications are not muted",
        "Bitte bestätige, dass Nachrichten nicht stumm sind",
        "Bitte prüfe, ob Nachrichten an sind",
    ):
        assert _notification_loudness_decision(request, pending=True) is None
    assert _notification_loudness_decision("I confirm notifications are on", pending=True) == "confirmed"
    assert _notification_loudness_decision("I verify notifications are not muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("I checked and notifications are on", pending=True) == "confirmed"


def test_loudness_free_text_rejects_indirect_status_questions_as_confirmations() -> None:
    for request in (
        "Tell us whether notifications are on",
        "Please state whether notifications are on",
        "Please answer whether notifications are not muted",
        "We need to know whether notifications are on",
        "The question is whether notifications are on",
        "Bitte sag mir, ob Nachrichten laut sind",
        "Bitte sag uns, ob Nachrichten laut sind",
        "Bitte teile mir mit, ob Nachrichten laut sind",
        "Gib mir Bescheid, ob Nachrichten laut sind",
        "Wir müssen wissen, ob Nachrichten laut sind",
        "Die Frage ist, ob Nachrichten laut sind",
        "Die Frage lautet, ob Nachrichten laut sind",
    ):
        assert _notification_loudness_decision(request, pending=True) is None


def test_loudness_free_text_recognizes_negative_current_status_with_modifiers() -> None:
    assert _notification_loudness_decision("Die Nachrichten sind nicht jetzt laut", pending=True) == "declined"
    assert _notification_loudness_decision("Messages aren't currently loud", pending=False) == "declined"
    assert _notification_loudness_decision("Notifications are not currently enabled", pending=True) == "declined"
    assert _notification_loudness_decision("Notifications are not off", pending=True) == "confirmed"


def test_loudness_free_text_rejects_extended_uncertainty_phrasing() -> None:
    assert _notification_loudness_decision("Ich weiß es nicht genau", pending=True) is None
    assert _notification_loudness_decision(
        "Ja, die Nachrichten sind laut, aber ich weiß es nicht genau", pending=True
    ) is None
    assert _notification_loudness_decision("I am not exactly sure if I did it", pending=True) is None


def test_loudness_free_text_recognizes_notification_sound_compounds() -> None:
    assert _notification_loudness_decision("Ich habe den Benachrichtigungston eingeschaltet", pending=False) == "confirmed"
    assert _notification_loudness_decision("Der Nachrichtenton ist ausgeschaltet", pending=False) == "declined"
    assert _notification_loudness_decision("Der Nachrichtenton ist nicht ausgeschaltet", pending=True) == "confirmed"


def test_loudness_free_text_recognizes_modified_pending_pronoun_statuses() -> None:
    assert _notification_loudness_decision("Sie sind jetzt an", pending=True) == "confirmed"
    assert _notification_loudness_decision("Sie sind aktuell laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("They are currently enabled", pending=True) == "confirmed"
    assert _notification_loudness_decision("They're currently enabled", pending=True) == "confirmed"
    assert _notification_loudness_decision("Sie sind nicht aktuell laut", pending=True) == "declined"
    assert _notification_loudness_decision("Sie sind an, glaube ich", pending=True) is None
    assert _notification_loudness_decision("They're enabled, I think", pending=True) is None


def test_loudness_free_text_recognizes_prefixed_pending_pronoun_statuses() -> None:
    assert _notification_loudness_decision("Ja, sie sind an", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ja, sie sind jetzt an", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ja, sie sind nicht aus", pending=True) == "confirmed"
    assert _notification_loudness_decision("Nein, sie sind aus", pending=True) == "declined"
    assert _notification_loudness_decision("Nein, sie sind nicht laut", pending=True) == "declined"
    assert _notification_loudness_decision("Yes, they are on", pending=True) == "confirmed"
    assert _notification_loudness_decision("No, they are muted", pending=True) == "declined"
    assert _notification_loudness_decision("Yep, they are on", pending=True) == "confirmed"
    assert _notification_loudness_decision("Yeah, notifications are on", pending=True) == "confirmed"
    assert _notification_loudness_decision("Yup, notifications are not muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("Sure, they are on", pending=True) == "confirmed"
    assert _notification_loudness_decision("Nope, they are muted", pending=True) == "declined"
    assert _notification_loudness_decision("Nah, they are muted", pending=True) == "declined"
    assert _notification_loudness_decision("Nah, they are off", pending=True) == "declined"
    assert _notification_loudness_decision("Nö, sie sind stumm", pending=True) == "declined"
    assert _notification_loudness_decision("Nö, sie sind aus", pending=True) == "declined"
    assert _notification_loudness_decision("Nah, they are on", pending=True) is None
    assert _notification_loudness_decision("Nö, sie sind an", pending=True) is None
    assert _notification_loudness_decision("Ja, sie sind an, glaube ich", pending=True) is None


def test_loudness_free_text_keeps_cross_subject_conflicts_undecided() -> None:
    assert _notification_loudness_decision("Messages are muted but notifications are loud", pending=True) is None
    assert _notification_loudness_decision("Messages are loud but notifications are muted", pending=False) is None
    assert _notification_loudness_decision("Despite notifications being loud enough, messages are muted", pending=True) is None
    assert _notification_loudness_decision("Notifications are loud enough despite messages being muted", pending=True) is None
    assert _notification_loudness_decision("Messages are loud and notifications are loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("Messages are muted and notifications are muted", pending=False) == "declined"
    assert _notification_loudness_decision("Messages are not loud, notifications are not muted", pending=True) is None


def test_loudness_free_text_keeps_same_subject_contradictions_undecided() -> None:
    assert _notification_loudness_decision("Notifications are loud and not loud", pending=True) is None
    assert _notification_loudness_decision("Notifications are muted and not muted", pending=False) is None
    assert _notification_loudness_decision("Notifications are on and off", pending=True) is None
    assert _notification_loudness_decision("Notifications are visible but hidden", pending=False) is None
    assert _notification_loudness_decision("Notifications are muted but loud", pending=True) is None
    assert _notification_loudness_decision("Notifications are not muted and loud", pending=False) == "confirmed"


def test_loudness_free_text_recognizes_inverted_current_statuses() -> None:
    assert _notification_loudness_decision("Heute sind die Nachrichten laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Jetzt sind die Benachrichtigungen laut", pending=False) == "confirmed"
    assert _notification_loudness_decision("Gerade eben sind die Nachrichten nicht laut", pending=True) == "declined"
    assert _notification_loudness_decision("Vor einer Stunde waren die Nachrichten laut", pending=True) is None
    assert _notification_loudness_decision("Seit gestern sind die Nachrichten laut", pending=False) is None


def test_loudness_free_text_handles_partial_and_absolute_quantifiers() -> None:
    assert _notification_loudness_decision("Not every message is loud", pending=True) is None
    assert _notification_loudness_decision("Nicht alle Nachrichten sind laut", pending=False) is None
    assert _notification_loudness_decision("Some messages are loud", pending=True) is None
    assert _notification_loudness_decision("Any notification is on", pending=True) is None
    assert _notification_loudness_decision("Any messages are not muted", pending=False) is None
    assert _notification_loudness_decision("For any notification, it is on", pending=True) is None
    assert _notification_loudness_decision("Not a single message is loud", pending=True) == "declined"
    assert _notification_loudness_decision("Not one notification is enabled", pending=False) == "declined"
    assert _notification_loudness_decision("Nicht eine einzige Nachricht ist laut", pending=True) == "declined"
    assert _notification_loudness_decision("Not a single message is muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("Not one notification is off", pending=False) == "confirmed"
    assert _notification_loudness_decision("Not a single message is not muted", pending=True) == "declined"
    assert _notification_loudness_decision("Not a single message is not loud", pending=False) == "confirmed"


def test_loudness_free_text_handles_absolute_negative_quantifier_variants() -> None:
    assert _notification_loudness_decision("No notifications are loud", pending=True) == "declined"
    assert _notification_loudness_decision("No notifications or messages are loud", pending=False) == "declined"
    assert _notification_loudness_decision("Neither notifications nor messages are loud", pending=True) == "declined"
    assert _notification_loudness_decision("Weder Benachrichtigungen noch Nachrichten sind laut", pending=False) == "declined"
    assert _notification_loudness_decision("Keine Benachrichtigungen sind laut", pending=True) == "declined"
    assert _notification_loudness_decision("No notifications are not loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("Not any notifications are loud", pending=True) == "declined"
    assert _notification_loudness_decision("There aren't any notifications that are muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("No notifications are not muted", pending=False) == "declined"
    assert _notification_loudness_decision("There aren't any notifications that are loud", pending=True) == "declined"
    assert _notification_loudness_decision("There aren't any notifications that are muted", pending=False) == "confirmed"
    assert _notification_loudness_decision("There are not any notifications that are loud", pending=True) == "declined"
    assert _notification_loudness_decision("There isn't a notification that is muted", pending=False) == "confirmed"


def test_loudness_free_text_keeps_partial_set_quantifiers_undecided() -> None:
    assert _notification_loudness_decision("Most messages are loud", pending=True) is None
    assert _notification_loudness_decision("Viele Nachrichten sind laut", pending=False) is None
    assert _notification_loudness_decision("Almost all notifications are enabled", pending=True) is None
    assert _notification_loudness_decision("At least one message is loud", pending=False) is None
    assert _notification_loudness_decision("All but one notification is muted", pending=True) is None
    assert _notification_loudness_decision("The notifications aren't all muted", pending=True) is None
    assert _notification_loudness_decision("The messages aren't all loud", pending=False) is None
    assert _notification_loudness_decision("The messages are all loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind alle laut", pending=False) == "confirmed"


def test_loudness_free_text_recognizes_chat_subjects() -> None:
    assert _notification_loudness_decision("Der Chat ist auf laut", pending=False) == "confirmed"
    assert _notification_loudness_decision("Der Chat ist nicht stumm", pending=True) == "confirmed"
    assert _notification_loudness_decision("Der Chat ist stumm", pending=False) == "declined"
    assert _notification_loudness_decision("The conversation is unmuted", pending=False) == "confirmed"
    assert _notification_loudness_decision("Thread is muted", pending=True) == "declined"


def test_loudness_free_text_does_not_treat_transport_or_idiom_qualifiers_as_status() -> None:
    assert _notification_loudness_decision("The chat is on hold", pending=True) is None
    assert _notification_loudness_decision("Notifications are on pause", pending=False) is None
    assert _notification_loudness_decision("Notifications are on standby", pending=True) is None
    assert _notification_loudness_decision("Notifications are on vacation", pending=False) is None
    assert _notification_loudness_decision("The conversation is off topic", pending=False) is None
    assert _notification_loudness_decision("Notifications are off duty", pending=True) is None
    assert _notification_loudness_decision("Messages are on Telegram", pending=True) is None
    assert _notification_loudness_decision("Notifications are on Signal", pending=False) is None
    assert _notification_loudness_decision("Notifications are on WhatsApp", pending=True) is None
    assert _notification_loudness_decision("I have notifications on my phone", pending=True) is None
    assert _notification_loudness_decision("Messages are on the screen", pending=False) is None
    assert _notification_loudness_decision("Notifications are off my phone", pending=True) is None
    assert _notification_loudness_decision("Notifications are off the record", pending=True) is None
    assert _notification_loudness_decision("Notifications are on in the app", pending=False) is None
    assert _notification_loudness_decision("Notifications are on the table", pending=True) is None
    assert _notification_loudness_decision("Notifications are off the table", pending=False) is None
    assert _notification_loudness_decision("Die Nachrichten liegen auf dem Tisch", pending=True) is None
    assert _notification_loudness_decision("Notifications are on Matrix", pending=True) is None
    assert _notification_loudness_decision("Notifications are on Discord", pending=False) is None
    assert _notification_loudness_decision("Notifications are on the app", pending=True) is None
    assert _notification_loudness_decision("Notifications are on the way", pending=False) is None
    assert _notification_loudness_decision("Notifications are off Matrix", pending=True) is None
    assert _notification_loudness_decision("Notifications are visible on screen", pending=False) == "confirmed"
    assert _notification_loudness_decision("Messages are loud on my phone", pending=True) == "confirmed"
    assert _notification_loudness_decision("Messages are loud on Matrix", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are on", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are off", pending=False) == "declined"


def test_loudness_free_text_does_not_treat_generic_chat_activity_as_loudness() -> None:
    assert _notification_loudness_decision("The chat is active", pending=True) is None
    assert _notification_loudness_decision("The conversation is enabled", pending=False) is None
    assert _notification_loudness_decision("The thread is visible", pending=True) is None
    assert _notification_loudness_decision("The chat is on", pending=False) is None
    assert _notification_loudness_decision("The thread is off", pending=True) is None
    assert _notification_loudness_decision("The chat is not visible", pending=False) is None
    assert _notification_loudness_decision("The chat is muted", pending=True) == "declined"
    assert _notification_loudness_decision("The conversation is unmuted", pending=False) == "confirmed"


def test_loudness_free_text_handles_idiomatic_unmute_negations() -> None:
    assert _notification_loudness_decision("Die Nachrichten sind keineswegs stumm", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind keinesfalls lautlos", pending=False) == "confirmed"
    assert _notification_loudness_decision("The notifications are anything but muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("The notifications are anything but silent", pending=False) == "confirmed"
    assert _notification_loudness_decision("Die Benachrichtigungen sind alles andere als stumm", pending=True) == "confirmed"


def test_loudness_free_text_handles_unmute_noun_phrasing() -> None:
    assert _notification_loudness_decision("Die Nachrichten sind ohne Stummschaltung", pending=True) == "confirmed"
    assert _notification_loudness_decision("Der Chat läuft ohne Stummschaltung", pending=False) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind frei von Stummschaltung", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich habe die Stummschaltung entfernt", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich habe die Stummschaltung aufgehoben", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich habe die Stummschaltung ausgeschaltet", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich habe die Stummschaltung ausgemacht", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Stummschaltung wurde entfernt", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich habe die Stummschaltung nicht entfernt", pending=True) == "declined"
    assert _notification_loudness_decision("I turned off the mute", pending=True) == "confirmed"
    assert _notification_loudness_decision("I disabled mute", pending=True) == "confirmed"
    assert _notification_loudness_decision("I disabled the mute", pending=True) == "confirmed"
    assert _notification_loudness_decision("I deactivated the mute", pending=True) == "confirmed"
    assert _notification_loudness_decision("I switched mute off", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich habe den Lautlosmodus abgeschaltet", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich habe den Stummmodus abgeschaltet", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich habe die Stummschaltung abgeschaltet", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich habe den Lautlosmodus angemacht", pending=True) == "declined"
    assert _notification_loudness_decision("Ich habe den Stummmodus angemacht", pending=True) == "declined"
    assert _notification_loudness_decision("I switched off the mute", pending=True) == "confirmed"
    assert _notification_loudness_decision("I switched the mute off", pending=True) == "confirmed"
    assert _notification_loudness_decision("I turned the mute off", pending=True) == "confirmed"
    assert _notification_loudness_decision("Messages are free of mute", pending=False) == "confirmed"
    assert _notification_loudness_decision("The chat is free from silence", pending=True) == "confirmed"


def test_loudness_free_text_recognizes_volume_states_and_actions() -> None:
    assert _notification_loudness_decision("Die Lautstärke der Nachrichten ist hoch", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich habe die Lautstärke für Nachrichten hochgedreht", pending=False) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind auf voller Lautstärke", pending=True) == "confirmed"
    assert _notification_loudness_decision("I turned up notification volume", pending=False) == "confirmed"
    assert _notification_loudness_decision("The message volume is low", pending=True) == "declined"
    assert _notification_loudness_decision("I turned the notification volume down", pending=False) == "declined"
    assert _notification_loudness_decision("Notification volume was turned up", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notification volume was turned down", pending=False) == "declined"
    assert _notification_loudness_decision("The notification volume was set to high", pending=True) == "confirmed"
    assert _notification_loudness_decision("The notification volume was set to low", pending=False) == "declined"
    assert _notification_loudness_decision("Notifications were turned on", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications were turned off", pending=False) == "declined"
    assert _notification_loudness_decision("Die Nachrichten wurden hochgedreht", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten wurden runtergedreht", pending=False) == "declined"
    assert _notification_loudness_decision("Notifications were turned on yesterday", pending=True) is None
    assert _notification_loudness_decision("Turn up notification volume", pending=True) is None
    assert _notification_loudness_decision("Ich drehe die Lautstärke der Nachrichten hoch", pending=True) is None


def test_loudness_free_text_respects_volume_action_progress_and_negation() -> None:
    assert _notification_loudness_decision("I am turning the notification volume up", pending=True) is None
    assert _notification_loudness_decision("I have not turned the notification volume up", pending=True) == "declined"
    assert _notification_loudness_decision("Ich habe die Nachrichtenlautstärke nicht hochgedreht", pending=False) == "declined"
    assert _notification_loudness_decision("I am turning the notification volume down", pending=True) is None
    assert _notification_loudness_decision("I have not turned notification volume down", pending=False) == "confirmed"


def test_loudness_free_text_respects_volume_fullness_negation() -> None:
    assert _notification_loudness_decision("The notification volume is not at full volume", pending=True) == "declined"
    assert _notification_loudness_decision("The notification volume isn't at full volume", pending=False) == "declined"
    assert _notification_loudness_decision("Die Nachrichten sind nicht auf voller Lautstärke", pending=True) == "declined"
    assert _notification_loudness_decision("The notification volume is at full volume", pending=False) == "confirmed"


def test_loudness_free_text_recognizes_demonstrative_pending_pronouns() -> None:
    assert _notification_loudness_decision("Die sind jetzt laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die sind nicht stumm", pending=True) == "confirmed"
    assert _notification_loudness_decision("Das ist aus", pending=True) == "declined"
    assert _notification_loudness_decision("Das ist aktuell nicht laut", pending=True) == "declined"
    assert _notification_loudness_decision("It is on", pending=True) == "confirmed"
    assert _notification_loudness_decision("It is muted", pending=True) == "declined"
    assert _notification_loudness_decision("It's on", pending=True) == "confirmed"
    assert _notification_loudness_decision("It's muted", pending=True) == "declined"
    assert _notification_loudness_decision("That is on", pending=True) == "confirmed"
    assert _notification_loudness_decision("Those are muted", pending=True) == "declined"
    assert _notification_loudness_decision("This is loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("These are not muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("It is on the table", pending=True) is None
    assert _notification_loudness_decision("It's on Matrix", pending=True) is None
    assert _notification_loudness_decision("That is on the screen", pending=True) is None
    assert _notification_loudness_decision("Those are loud", pending=True) == "confirmed"


def test_loudness_free_text_recognizes_short_pending_status_replies() -> None:
    assert _notification_loudness_decision("yep", pending=True) == "confirmed"
    assert _notification_loudness_decision("yeah", pending=True) == "confirmed"
    assert _notification_loudness_decision("yup", pending=True) == "confirmed"
    assert _notification_loudness_decision("sure", pending=True) == "confirmed"
    assert _notification_loudness_decision("nah", pending=True) == "declined"
    assert _notification_loudness_decision("nö", pending=True) == "declined"
    assert _notification_loudness_decision("noe", pending=True) == "declined"
    assert _notification_loudness_decision("laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("an", pending=True) == "confirmed"
    assert _notification_loudness_decision("on", pending=True) == "confirmed"
    assert _notification_loudness_decision("sind an", pending=True) == "confirmed"
    assert _notification_loudness_decision("are on", pending=True) == "confirmed"
    assert _notification_loudness_decision("is on", pending=True) == "confirmed"
    assert _notification_loudness_decision("ist aktiviert", pending=True) == "confirmed"
    assert _notification_loudness_decision("sind eingeschaltet", pending=True) == "confirmed"
    assert _notification_loudness_decision("are enabled", pending=True) == "confirmed"
    assert _notification_loudness_decision("ist aktiv", pending=True) == "confirmed"
    assert _notification_loudness_decision("sind inaktiv", pending=True) == "declined"
    assert _notification_loudness_decision("are inactive", pending=True) == "declined"
    assert _notification_loudness_decision("ist leise gestellt", pending=True) == "declined"
    assert _notification_loudness_decision("is set to loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("are set to muted", pending=True) == "declined"
    assert _notification_loudness_decision("hoch", pending=True) == "confirmed"
    assert _notification_loudness_decision("high", pending=True) == "confirmed"
    assert _notification_loudness_decision("full", pending=True) == "confirmed"
    assert _notification_loudness_decision("low", pending=True) == "declined"
    assert _notification_loudness_decision("niedrig", pending=True) == "declined"
    assert _notification_loudness_decision("lauter", pending=True) == "confirmed"
    assert _notification_loudness_decision("louder", pending=True) == "confirmed"
    assert _notification_loudness_decision("full volume", pending=True) == "confirmed"
    assert _notification_loudness_decision("volle Lautstärke", pending=True) == "confirmed"
    assert _notification_loudness_decision("high volume", pending=True) == "confirmed"
    assert _notification_loudness_decision("low volume", pending=True) == "declined"
    assert _notification_loudness_decision("0 percent", pending=True) == "declined"
    assert _notification_loudness_decision("not full volume", pending=True) == "declined"
    assert _notification_loudness_decision("not low volume", pending=True) == "confirmed"
    assert _notification_loudness_decision("nicht volle Lautstärke", pending=True) == "declined"
    assert _notification_loudness_decision("nicht niedrige Lautstärke", pending=True) == "confirmed"
    assert _notification_loudness_decision("not 100 percent", pending=True) == "declined"
    assert _notification_loudness_decision("not 0 percent", pending=True) == "confirmed"
    assert _notification_loudness_decision("not high", pending=True) == "declined"
    assert _notification_loudness_decision("nicht hoch", pending=True) == "declined"
    assert _notification_loudness_decision("not low", pending=True) == "confirmed"
    assert _notification_loudness_decision("nicht niedrig", pending=True) == "confirmed"
    assert _notification_loudness_decision("not low volume now", pending=True) == "confirmed"
    assert _notification_loudness_decision("not full volume now", pending=True) == "declined"
    assert _notification_loudness_decision("nicht niedrige Lautstärke jetzt", pending=True) == "confirmed"
    assert _notification_loudness_decision("nicht volle Lautstärke aktuell", pending=True) == "declined"
    assert _notification_loudness_decision("not louder", pending=True) is None
    assert _notification_loudness_decision("not quieter", pending=True) is None
    assert _notification_loudness_decision("not softer", pending=True) is None
    assert _notification_loudness_decision("no louder", pending=True) is None
    assert _notification_loudness_decision("no quieter", pending=True) is None
    assert _notification_loudness_decision("nicht leiser", pending=True) is None
    assert _notification_loudness_decision("louder now", pending=True) == "confirmed"
    assert _notification_loudness_decision("volle Lautstärke aktuell", pending=True) == "confirmed"
    assert _notification_loudness_decision("low volume now", pending=True) == "declined"
    assert _notification_loudness_decision("niedrige Lautstärke jetzt", pending=True) == "declined"
    assert _notification_loudness_decision("now louder", pending=True) == "confirmed"
    assert _notification_loudness_decision("jetzt lauter", pending=True) == "confirmed"
    assert _notification_loudness_decision("currently low volume", pending=True) == "declined"
    assert _notification_loudness_decision("not louder", pending=True) is None
    assert _notification_loudness_decision("any louder", pending=True) is None
    assert _notification_loudness_decision("nicht aus", pending=True) == "confirmed"
    assert _notification_loudness_decision("not muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("aus", pending=True) == "declined"
    assert _notification_loudness_decision("muted", pending=True) == "declined"
    assert _notification_loudness_decision("nicht laut", pending=True) == "declined"
    assert _notification_loudness_decision("laut", pending=False) is None


def test_loudness_free_text_recognizes_inactive_and_quiet_states() -> None:
    assert _notification_loudness_decision("Die Nachrichten sind inaktiv", pending=False) == "declined"
    assert _notification_loudness_decision("Messages are inactive", pending=True) == "declined"
    assert _notification_loudness_decision("Notifications are deactivated", pending=False) == "declined"
    assert _notification_loudness_decision("Die Nachrichten sind still", pending=True) == "declined"
    assert _notification_loudness_decision("Messages are quiet", pending=False) == "declined"
    assert _notification_loudness_decision("Messages are not inactive", pending=True) == "confirmed"
    assert _notification_loudness_decision("Messages are not quiet", pending=False) == "confirmed"


def test_loudness_free_text_recognizes_variable_english_completed_actions() -> None:
    assert _notification_loudness_decision("I have set messages to loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("I have set the messages to loud", pending=False) == "confirmed"
    assert _notification_loudness_decision("I have set message notifications to loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("I have put messages on", pending=False) == "confirmed"
    assert _notification_loudness_decision("I have made the message sound loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("I have turned messages on", pending=False) == "confirmed"
    assert _notification_loudness_decision("I have switched messages on", pending=True) == "confirmed"
    assert _notification_loudness_decision("I have not set messages to loud", pending=True) == "declined"
    assert _notification_loudness_decision("I haven't enabled messages", pending=False) == "declined"


def test_loudness_free_text_handles_perfect_never_actions() -> None:
    assert _notification_loudness_decision("I have never set messages to loud", pending=True) == "declined"
    assert _notification_loudness_decision("I have never muted messages", pending=False) == "confirmed"
    assert _notification_loudness_decision("I have never turned messages off", pending=True) == "confirmed"
    assert _notification_loudness_decision("I have never turned messages on", pending=False) == "declined"
    assert _notification_loudness_decision("Ich habe die Nachrichten nie laut gestellt", pending=True) == "declined"
    assert _notification_loudness_decision("Ich habe die Nachrichten nie stumm geschaltet", pending=False) == "confirmed"
    assert _notification_loudness_decision("I never turn notifications off", pending=True) is None


def test_loudness_free_text_recognizes_positive_audibility_without_time_adverb() -> None:
    assert _notification_loudness_decision("Ich kann die Nachrichten hören", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich kann die Benachrichtigungen hören", pending=False) == "confirmed"
    assert _notification_loudness_decision("I can hear notifications", pending=True) == "confirmed"
    assert _notification_loudness_decision("I can hear messages", pending=False) == "confirmed"
    assert _notification_loudness_decision("I can hear notifications?", pending=True) is None


def test_loudness_free_text_does_not_decide_modal_intentions_as_states() -> None:
    assert _notification_loudness_decision("I won't mute messages", pending=True) is None
    assert _notification_loudness_decision("I won't turn notifications off", pending=False) is None
    assert _notification_loudness_decision("I can't mute messages", pending=True) is None
    assert _notification_loudness_decision("I can't keep messages muted", pending=False) is None
    assert _notification_loudness_decision("I couldn't mute messages", pending=True) is None
    assert _notification_loudness_decision("Ich würde Nachrichten nicht stumm schalten", pending=True) is None
    assert _notification_loudness_decision("Ich sollte Nachrichten laut stellen", pending=False) is None
    assert _notification_loudness_decision("Ich kann Nachrichten nicht stumm schalten", pending=True) is None
    assert _notification_loudness_decision("I can hear messages", pending=True) == "confirmed"


def test_loudness_free_text_blocks_german_modal_action_variants() -> None:
    assert _notification_loudness_decision("Ich kann die Nachrichten auf laut stellen", pending=True) is None
    assert _notification_loudness_decision("Ich kann Nachrichten auf laut stellen", pending=False) is None
    assert _notification_loudness_decision("Ich kann die Nachrichten laut machen", pending=True) is None
    assert _notification_loudness_decision("Ich kann die Nachrichten stumm machen", pending=False) is None
    assert _notification_loudness_decision("Ich kann die Nachrichten nicht auf laut stellen", pending=True) is None
    assert _notification_loudness_decision("Ich kann die Nachrichten hören", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich kann die Nachrichten nicht hören", pending=False) == "declined"


def test_loudness_free_text_blocks_additional_english_modals() -> None:
    assert _notification_loudness_decision("I may mute messages", pending=True) is None
    assert _notification_loudness_decision("I may turn notifications off", pending=False) is None
    assert _notification_loudness_decision("I would mute messages", pending=True) is None
    assert _notification_loudness_decision("I ought to mute messages", pending=False) is None
    assert _notification_loudness_decision("I am allowed to mute messages", pending=True) is None
    assert _notification_loudness_decision("I am supposed to mute messages", pending=False) is None
    assert _notification_loudness_decision("I am expected to mute messages", pending=True) is None
    assert _notification_loudness_decision("I am likely to mute messages", pending=False) is None
    assert _notification_loudness_decision("I may have muted messages", pending=True) is None
    assert _notification_loudness_decision("I would have muted messages", pending=False) is None


def test_loudness_free_text_blocks_negated_english_intentions() -> None:
    assert _notification_loudness_decision("I am not going to mute messages", pending=True) is None
    assert _notification_loudness_decision("I am not going to turn notifications off", pending=False) is None
    assert _notification_loudness_decision("I am not planning to mute messages", pending=True) is None
    assert _notification_loudness_decision("I am not intending to mute messages", pending=False) is None
    assert _notification_loudness_decision("I am not about to mute messages", pending=True) is None
    assert _notification_loudness_decision("I am not trying to mute messages", pending=False) is None
    assert _notification_loudness_decision("I am not willing to mute messages", pending=True) is None
    assert _notification_loudness_decision("I refuse to mute messages", pending=False) is None
    assert _notification_loudness_decision("I declined to mute messages", pending=True) is None
    assert _notification_loudness_decision("I decided not to mute messages", pending=False) is None


def test_loudness_free_text_recognizes_negative_sound_reports() -> None:
    assert _notification_loudness_decision("There is no sound from messages", pending=True) == "declined"
    assert _notification_loudness_decision("There is no sound for notifications", pending=False) == "declined"
    assert _notification_loudness_decision("I receive no notification sounds", pending=True) == "declined"
    assert _notification_loudness_decision("There is no notification sound", pending=False) == "declined"
    assert _notification_loudness_decision("I get no notification sound", pending=True) == "declined"
    assert _notification_loudness_decision("Messages make no sound", pending=False) == "declined"
    assert _notification_loudness_decision("Notifications make no sound", pending=True) == "declined"
    assert _notification_loudness_decision("I hear no message notifications", pending=False) == "declined"
    assert _notification_loudness_decision("Ich höre keinen Nachrichtenton", pending=True) == "declined"
    assert _notification_loudness_decision("Die Nachrichten sind ohne Ton", pending=False) == "declined"


def test_loudness_free_text_recognizes_positive_sound_reports() -> None:
    assert _notification_loudness_decision("There is sound from messages", pending=True) == "confirmed"
    assert _notification_loudness_decision("There is sound for notifications", pending=False) == "confirmed"
    assert _notification_loudness_decision("I receive notification sounds", pending=True) == "confirmed"
    assert _notification_loudness_decision("There is a notification sound", pending=False) == "confirmed"
    assert _notification_loudness_decision("I get notification sound", pending=True) == "confirmed"
    assert _notification_loudness_decision("Messages make a sound", pending=False) == "confirmed"
    assert _notification_loudness_decision("Notifications make a sound", pending=True) == "confirmed"
    assert _notification_loudness_decision("I hear message notifications", pending=False) == "confirmed"
    assert _notification_loudness_decision("Ich höre den Nachrichtenton", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten machen einen Ton", pending=False) == "confirmed"


def test_loudness_free_text_recognizes_negative_sound_reception_reports() -> None:
    assert _notification_loudness_decision("I don't get notification sound", pending=True) == "declined"
    assert _notification_loudness_decision("I do not get notification sound", pending=False) == "declined"
    assert _notification_loudness_decision("I don't receive message sounds", pending=True) == "declined"
    assert _notification_loudness_decision("I do not receive message sounds", pending=False) == "declined"
    assert _notification_loudness_decision("Ich bekomme keinen Nachrichtenton", pending=True) == "declined"


def test_loudness_free_text_recognizes_bells_and_audibility_states() -> None:
    assert _notification_loudness_decision("The notification bell is ringing", pending=False) == "confirmed"
    assert _notification_loudness_decision("The notification bell is not ringing", pending=True) == "declined"
    assert _notification_loudness_decision("Messages vibrate but do not ring", pending=True) == "declined"
    assert _notification_loudness_decision("Die Benachrichtigungsbox ist an", pending=False) == "confirmed"
    assert _notification_loudness_decision("Die Benachrichtigungsbox ist aus", pending=False) == "declined"
    assert _notification_loudness_decision("Messages are inaudible", pending=True) == "declined"
    assert _notification_loudness_decision("Notifications are inaudible", pending=False) == "declined"
    assert _notification_loudness_decision("Die Nachrichten sind unhörbar", pending=True) == "declined"
    assert _notification_loudness_decision("Die Nachrichten sind nicht unhörbar", pending=False) == "confirmed"


def test_loudness_free_text_handles_do_not_disturb_and_audibility_conflicts() -> None:
    assert _notification_loudness_decision("Notifications are on do not disturb", pending=True) is None
    assert _notification_loudness_decision("Notifications are on DND", pending=False) is None
    assert _notification_loudness_decision("Do not disturb is enabled for notifications", pending=True) == "declined"
    assert _notification_loudness_decision("DND is on for notifications", pending=False) == "declined"
    assert _notification_loudness_decision("I disabled do not disturb for notifications", pending=True) == "confirmed"
    assert _notification_loudness_decision("I turned off do not disturb for notifications", pending=False) == "confirmed"
    assert _notification_loudness_decision("Do not disturb is disabled for notifications", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are muted but audible", pending=True) is None
    assert _notification_loudness_decision("Notifications are loud but inaudible", pending=False) is None
    assert _notification_loudness_decision("Notifications are quiet but audible", pending=True) == "declined"


def test_loudness_free_text_recognizes_notification_visibility_reports() -> None:
    assert _notification_loudness_decision("Notifications don't show up", pending=True) == "declined"
    assert _notification_loudness_decision("Notifications do not appear", pending=False) == "declined"
    assert _notification_loudness_decision("I don't see notifications", pending=True) == "declined"
    assert _notification_loudness_decision("No alerts appear", pending=False) == "declined"
    assert _notification_loudness_decision("Messages show up", pending=True) == "confirmed"
    assert _notification_loudness_decision("I see message notifications", pending=False) == "confirmed"
    assert _notification_loudness_decision("Benachrichtigungen werden angezeigt", pending=True) == "confirmed"
    assert _notification_loudness_decision("Nachrichten tauchen nicht auf", pending=False) == "declined"
    assert _notification_loudness_decision("Do notifications appear?", pending=True) is None


def test_loudness_free_text_recognizes_hidden_and_visible_states() -> None:
    assert _notification_loudness_decision("Notifications are visible", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are not visible", pending=False) == "declined"
    assert _notification_loudness_decision("Messages are hidden", pending=True) == "declined"
    assert _notification_loudness_decision("Notifications are suppressed", pending=False) == "declined"
    assert _notification_loudness_decision("Die Benachrichtigungen sind sichtbar", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Benachrichtigungen sind unsichtbar", pending=False) == "declined"
    assert _notification_loudness_decision("Die Nachrichten sind verborgen", pending=True) == "declined"
    assert _notification_loudness_decision("Benachrichtigungen werden unterdrückt", pending=False) == "declined"


def test_loudness_free_text_distinguishes_english_temporal_still_from_german_quiet_still() -> None:
    assert _notification_loudness_decision("Notifications are still on", pending=True) == "confirmed"
    assert _notification_loudness_decision("Messages are still loud", pending=False) == "confirmed"
    assert _notification_loudness_decision("The notifications are still visible", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are still muted", pending=False) == "declined"
    assert _notification_loudness_decision("Die Nachrichten sind still", pending=True) == "declined"
    assert _notification_loudness_decision("Die Nachrichten sind nicht still", pending=False) == "confirmed"
    assert _notification_loudness_decision("Die sind still", pending=True) == "declined"
    assert _notification_loudness_decision("Die sind nicht still", pending=True) == "confirmed"
    assert _notification_loudness_decision("Keine Nachrichten sind still", pending=True) == "confirmed"
    assert _notification_loudness_decision("Keine Nachrichten sind nicht still", pending=False) == "declined"
    assert _notification_loudness_decision("No messages are still on", pending=True) == "declined"


def test_loudness_free_text_keeps_temporally_modified_intentions_non_assertive() -> None:
    assert _notification_loudness_decision("I am still trying to turn notifications on", pending=True) is None
    assert _notification_loudness_decision("I am currently planning to mute messages", pending=False) is None
    assert _notification_loudness_decision("I am just about to turn notifications on", pending=True) is None
    assert _notification_loudness_decision("I am still going to turn notifications on", pending=False) is None
    assert _notification_loudness_decision("I am currently turning notifications on", pending=True) is None
    assert _notification_loudness_decision("I am still waiting for messages", pending=False) is None


def test_loudness_free_text_does_not_decide_obligations_or_plans_as_done() -> None:
    assert _notification_loudness_decision("I have to mute messages", pending=True) is None
    assert _notification_loudness_decision("I have to turn notifications on", pending=False) is None
    assert _notification_loudness_decision("I have to set messages to loud", pending=True) is None
    assert _notification_loudness_decision("I have decided to mute messages", pending=False) is None
    assert _notification_loudness_decision("I have been meaning to mute messages", pending=True) is None
    assert _notification_loudness_decision("Ich muss die Nachrichten stumm schalten", pending=True) is None
    assert _notification_loudness_decision("Ich soll Nachrichten laut stellen", pending=False) is None


def test_loudness_free_text_does_not_decide_requests_as_completed() -> None:
    assert _notification_loudness_decision("I want notifications on", pending=True) is None
    assert _notification_loudness_decision("I want messages not muted", pending=False) is None
    assert _notification_loudness_decision("I don't want messages muted", pending=True) is None
    assert _notification_loudness_decision("Please turn notifications on", pending=False) is None
    assert _notification_loudness_decision("Don't mute messages", pending=True) is None
    assert _notification_loudness_decision("Do not mute notifications", pending=False) is None
    assert _notification_loudness_decision("Lass die Nachrichten nicht stumm", pending=True) is None
    assert _notification_loudness_decision("Ich möchte, dass Nachrichten nicht stumm sind", pending=False) is None


def test_loudness_free_text_does_not_decide_future_intentions_as_completed() -> None:
    assert _notification_loudness_decision("I will turn notifications on", pending=True) is None
    assert _notification_loudness_decision("I am going to turn notifications on", pending=False) is None
    assert _notification_loudness_decision("I plan to turn notifications on", pending=True) is None
    assert _notification_loudness_decision("I intend to mute messages", pending=False) is None
    assert _notification_loudness_decision("Ich werde Nachrichten laut stellen", pending=True) is None
    assert _notification_loudness_decision("Notifications will not be muted", pending=True) is None
    assert _notification_loudness_decision("Notifications may be not muted", pending=True) is None
    assert _notification_loudness_decision("Die Nachrichten werden nicht stumm sein", pending=True) is None
    assert _notification_loudness_decision(
        "I will mute notifications, but they are loud", pending=True
    ) == "confirmed"


def test_loudness_free_text_prefers_later_assertive_status_after_action() -> None:
    assert _notification_loudness_decision(
        "I have muted notifications, but notifications are loud", pending=True
    ) == "confirmed"
    assert _notification_loudness_decision(
        "I turned notifications off, but notifications are loud", pending=True
    ) == "confirmed"
    assert _notification_loudness_decision(
        "I have muted notifications, but notifications are not muted", pending=True
    ) == "confirmed"
    assert _notification_loudness_decision(
        "Ich habe die Nachrichten stumm gestellt, aber die Nachrichten sind laut", pending=True
    ) == "confirmed"
    assert _notification_loudness_decision("Ich habe vor, Nachrichten laut zu stellen", pending=False) is None
    assert _notification_loudness_decision("I have turned notifications on", pending=True) == "confirmed"
    assert _notification_loudness_decision("I just turned notifications on", pending=False) == "confirmed"
    assert _notification_loudness_decision("I tried to turn notifications on", pending=True) is None
    assert _notification_loudness_decision("I attempted to turn notifications on", pending=False) is None
    assert _notification_loudness_decision("I intended to turn notifications on", pending=True) is None
    assert _notification_loudness_decision("I planned to turn notifications on", pending=False) is None
    assert _notification_loudness_decision("I wanted to turn notifications on", pending=True) is None
    assert _notification_loudness_decision("I hoped to turn notifications on", pending=False) is None
    assert _notification_loudness_decision("I meant to turn notifications on", pending=True) is None
    assert _notification_loudness_decision("I failed to turn notifications on", pending=False) == "declined"
    assert _notification_loudness_decision("I couldn't manage to turn notifications on", pending=True) == "declined"
    assert _notification_loudness_decision("I was unable to turn notifications on", pending=False) == "declined"
    assert _notification_loudness_decision("I tried to turn notifications on but failed", pending=True) == "declined"
    assert _notification_loudness_decision("I managed to turn notifications on", pending=False) == "confirmed"
    assert _notification_loudness_decision("I succeeded in turning notifications on", pending=True) == "confirmed"
    assert _notification_loudness_decision("I failed to turn notifications off", pending=True) is None
    assert _notification_loudness_decision("I failed to mute notifications", pending=False) is None
    assert _notification_loudness_decision("I failed to unmute notifications", pending=True) == "declined"
    assert _notification_loudness_decision("I was able to turn notifications on", pending=True) == "confirmed"
    assert _notification_loudness_decision("I have been able to turn notifications on", pending=False) == "confirmed"
    assert _notification_loudness_decision("I am able to turn notifications on", pending=True) is None
    assert _notification_loudness_decision("I wasn't able to turn notifications on", pending=False) == "declined"
    assert _notification_loudness_decision("I was not able to turn notifications on", pending=True) == "declined"
    assert _notification_loudness_decision("I was able to turn notifications on yesterday", pending=False) is None
    assert _notification_loudness_decision(
        "I failed to turn notifications on, but now they are on", pending=False
    ) == "confirmed"
    assert _notification_loudness_decision(
        "I couldn't manage to turn notifications on, but now they are enabled", pending=True
    ) == "confirmed"
    assert _notification_loudness_decision(
        "I tried to turn notifications on, but now they are on", pending=False
    ) == "confirmed"
    assert _notification_loudness_decision(
        "I attempted to turn notifications on, but now they are muted", pending=True
    ) == "declined"
    assert _notification_loudness_decision(
        "Ich versuchte, Benachrichtigungen anzuschalten, aber jetzt sind sie an", pending=True
    ) == "confirmed"
    assert _notification_loudness_decision(
        "Ich habe versucht, die Benachrichtigungen einzuschalten, aber es hat nicht geklappt", pending=True
    ) == "declined"
    assert _notification_loudness_decision(
        "Ich habe die Benachrichtigungen eingeschaltet, aber es hat nicht funktioniert", pending=True
    ) == "declined"
    assert _notification_loudness_decision(
        "Ich wollte Nachrichten laut stellen, aber jetzt sind sie laut", pending=False
    ) == "confirmed"
    assert _notification_loudness_decision("Ich bin gescheitert, die Benachrichtigungen anzuschalten", pending=True) == "declined"
    assert _notification_loudness_decision("Es ist mir nicht gelungen, Nachrichten laut zu stellen", pending=False) == "declined"
    assert _notification_loudness_decision("Das Anschalten der Benachrichtigungen ist fehlgeschlagen", pending=True) == "declined"
    assert _notification_loudness_decision("Das Ausschalten der Benachrichtigungen ist fehlgeschlagen", pending=True) is None
    assert _notification_loudness_decision("Es ist mir gelungen, Nachrichten laut zu stellen", pending=False) == "confirmed"
    assert _notification_loudness_decision("Ich konnte die Nachrichten laut stellen", pending=True) is None
    assert _notification_loudness_decision("Ich konnte die Nachrichten nicht laut stellen", pending=False) == "declined"
    assert _notification_loudness_decision("The notification failed to arrive", pending=True) == "declined"
    assert _notification_loudness_decision("The test failed, but notifications are loud", pending=False) == "confirmed"
    assert _notification_loudness_decision("I failed the test and notifications are loud", pending=True) == "confirmed"


def test_loudness_free_text_scopes_negated_attempts_and_gerunds() -> None:
    assert _notification_loudness_decision("I succeeded in muting notifications", pending=True) == "declined"
    assert _notification_loudness_decision("I succeeded in not muting notifications", pending=False) == "confirmed"
    assert _notification_loudness_decision("I was able not to mute notifications", pending=True) == "confirmed"
    assert _notification_loudness_decision("I was able not to turn notifications off", pending=False) == "confirmed"
    assert _notification_loudness_decision("I tried not to mute notifications", pending=True) is None
    assert _notification_loudness_decision("I attempted not to turn notifications off", pending=False) is None
    assert _notification_loudness_decision("I failed not to mute notifications", pending=True) is None
    assert (
        _notification_loudness_decision("I tried not to mute notifications, but they are muted", pending=True)
        == "declined"
    )


def test_loudness_free_text_recognizes_successful_action_polarity() -> None:
    assert _notification_loudness_decision("I succeeded in enabling notifications", pending=True) == "confirmed"
    assert _notification_loudness_decision("I managed to enable notifications", pending=False) == "confirmed"
    assert (
        _notification_loudness_decision("I did not manage to make notifications loud enough", pending=True)
        == "declined"
    )
    assert (
        _notification_loudness_decision("I didn't manage to make notifications loud enough", pending=True)
        == "declined"
    )
    assert (
        _notification_loudness_decision("I have not managed to make notifications loud enough", pending=True)
        == "declined"
    )
    assert (
        _notification_loudness_decision("I haven't succeeded in making notifications loud enough", pending=True)
        == "declined"
    )
    assert (
        _notification_loudness_decision("I have not been able to make notifications loud enough", pending=True)
        == "declined"
    )
    assert _notification_loudness_decision("I didn't make notifications loud enough", pending=True) == "declined"
    assert (
        _notification_loudness_decision("I failed to make it loud enough, but now it is loud enough", pending=True)
        == "confirmed"
    )
    assert _notification_loudness_decision("I succeeded in disabling notifications", pending=True) == "declined"
    assert _notification_loudness_decision("I managed to disable notifications", pending=False) == "declined"
    assert _notification_loudness_decision("I succeeded in unmuting notifications", pending=True) == "confirmed"
    assert _notification_loudness_decision("I managed to unmute notifications", pending=False) == "confirmed"
    assert _notification_loudness_decision("I tried to enable notifications", pending=True) is None
    assert _notification_loudness_decision("I managed to keep notifications not muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("I succeeded in keeping notifications not off", pending=False) == "confirmed"
    assert _notification_loudness_decision("I managed to set notifications not loud", pending=True) == "declined"
    assert _notification_loudness_decision("I have not failed to make notifications loud enough", pending=True) == "confirmed"
    assert _notification_loudness_decision("I haven't failed to make notifications loud enough", pending=True) == "confirmed"
    assert _notification_loudness_decision("I never failed to make notifications loud enough", pending=True) == "confirmed"
    assert _notification_loudness_decision("I have never succeeded in making notifications loud enough", pending=True) == "declined"
    assert _notification_loudness_decision("I was never able to make notifications loud enough", pending=True) == "declined"
    assert _notification_loudness_decision("Ich bin nicht gescheitert, die Nachrichten laut genug zu stellen", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich bin nicht gescheitert, die Nachrichten nicht laut genug zu stellen", pending=True) == "declined"
    assert _notification_loudness_decision("Ich habe nie geschafft, die Nachrichten laut genug zu stellen", pending=True) == "declined"
    assert _notification_loudness_decision("Ich war nie in der Lage, die Nachrichten laut genug zu stellen", pending=True) == "declined"
    assert _notification_loudness_decision("I did not avoid muting notifications", pending=True) == "declined"
    assert _notification_loudness_decision("I did not avoid turning notifications off", pending=False) == "declined"
    assert _notification_loudness_decision("I did not prevent notifications from being muted", pending=True) == "declined"
    assert _notification_loudness_decision("Ich habe nicht vermieden, die Nachrichten stumm zu schalten", pending=False) == "declined"
    assert _notification_loudness_decision("I managed to enable the chat", pending=True) is None
    assert _notification_loudness_decision("I succeeded in disabling the thread", pending=False) is None
    assert _notification_loudness_decision("The chat is muted", pending=True) == "declined"
    assert _notification_loudness_decision("The conversation is unmuted", pending=False) == "confirmed"


def test_loudness_free_text_scopes_german_action_polarity() -> None:
    assert _notification_loudness_decision(
        "Es ist mir gelungen, die Benachrichtigungen auszuschalten", pending=True
    ) == "declined"
    assert _notification_loudness_decision(
        "Ich habe es geschafft, die Nachrichten auszuschalten", pending=False
    ) == "declined"
    assert _notification_loudness_decision(
        "Ich versuchte, Benachrichtigungen nicht stumm zu schalten", pending=True
    ) is None
    assert _notification_loudness_decision(
        "Ich habe versucht, Benachrichtigungen nicht stumm zu schalten", pending=False
    ) is None
    assert _notification_loudness_decision(
        "Ich konnte die Nachrichten nicht stumm schalten", pending=True
    ) is None
    assert _notification_loudness_decision(
        "Ich konnte die Nachrichten nicht laut stellen", pending=False
    ) == "declined"


def test_loudness_free_text_prioritizes_current_status_after_indirect_action() -> None:
    assert _notification_loudness_decision(
        "I succeeded in preventing notifications from being muted", pending=True
    ) == "confirmed"
    assert _notification_loudness_decision(
        "I succeeded in preventing notifications from being muted, but they are muted", pending=True
    ) == "declined"
    assert _notification_loudness_decision(
        "I succeeded in preventing notifications from being muted, but they are not muted", pending=False
    ) == "confirmed"
    assert _notification_loudness_decision(
        "I avoided muting notifications, but now they are muted", pending=True
    ) == "declined"
    assert _notification_loudness_decision(
        "I avoided muting notifications, but now they are not muted", pending=False
    ) == "confirmed"
    assert _notification_loudness_decision(
        "Ich habe verhindert, dass die Nachrichten stumm geschaltet werden, aber jetzt sind sie stumm",
        pending=True,
    ) == "declined"
    assert _notification_loudness_decision(
        "Ich habe verhindert, dass die Nachrichten stumm geschaltet werden, aber jetzt sind sie laut",
        pending=False,
    ) == "confirmed"
    assert _notification_loudness_decision(
        "Die Nachrichten wurden davor bewahrt, stumm geschaltet zu werden, aber jetzt sind sie stumm",
        pending=True,
    ) == "declined"
    assert _notification_loudness_decision(
        "Die Nachrichten wurden davor bewahrt, stumm geschaltet zu werden, aber jetzt sind sie laut",
        pending=False,
    ) == "confirmed"
    assert _notification_loudness_decision(
        "Notifications were prevented from being muted", pending=True
    ) == "confirmed"
    assert _notification_loudness_decision(
        "Notifications were protected from being muted", pending=False
    ) == "confirmed"
    assert _notification_loudness_decision(
        "Notifications were shielded from being muted", pending=True
    ) == "confirmed"
    assert _notification_loudness_decision(
        "I protected notifications from being muted", pending=False
    ) == "confirmed"
    assert _notification_loudness_decision(
        "I shielded notifications from being muted", pending=True
    ) == "confirmed"
    assert _notification_loudness_decision(
        "I was protected from muting notifications", pending=False
    ) is None
    assert _notification_loudness_decision(
        "I was shielded from muting notifications", pending=True
    ) is None
    assert _notification_loudness_decision(
        "Die Nachrichten wurden davor geschützt, stumm geschaltet zu werden", pending=False
    ) == "confirmed"
    assert _notification_loudness_decision(
        "Ich habe die Nachrichten davor geschützt, stumm geschaltet zu werden", pending=True
    ) == "confirmed"
    assert _notification_loudness_decision(
        "Ich wurde davor geschützt, die Nachrichten stumm zu schalten", pending=False
    ) is None
    assert _notification_loudness_decision(
        "Die Nachrichten wurden nicht davor geschützt, stumm geschaltet zu werden", pending=True
    ) == "declined"
    assert _notification_loudness_decision(
        "Notifications were prevented from being muted yesterday", pending=False
    ) is None
    assert _notification_loudness_decision(
        "Notifications were protected from being muted yesterday", pending=True
    ) is None
    assert _notification_loudness_decision(
        "Notifications were protected from being muted, but they are muted", pending=True
    ) == "declined"
    assert _notification_loudness_decision(
        "Notifications were protected from being muted, but they are not muted", pending=False
    ) == "confirmed"
    assert _notification_loudness_decision(
        "I am prevented from muting notifications", pending=True
    ) is None
    assert _notification_loudness_decision(
        "Die Nachrichten wurden davor bewahrt, stumm geschaltet zu werden", pending=False
    ) == "confirmed"
    assert _notification_loudness_decision("The messages were kept muted", pending=True) is None
    assert _notification_loudness_decision(
        "I was not prevented from muting notifications", pending=True
    ) is None
    assert _notification_loudness_decision(
        "I was not prevented from muting notifications, but they are muted", pending=False
    ) == "declined"
    assert _notification_loudness_decision(
        "I was not prevented from muting notifications, but they are not muted", pending=True
    ) == "confirmed"
    assert _notification_loudness_decision(
        "Ich wurde nicht daran gehindert, die Nachrichten stumm zu schalten", pending=False
    ) is None
    assert _notification_loudness_decision(
        "Ich wurde nicht daran gehindert, die Nachrichten stumm zu schalten, aber sie sind laut",
        pending=True,
    ) == "confirmed"


def test_loudness_free_text_handles_escape_and_safety_relations() -> None:
    assert _notification_loudness_decision(
        "Notifications escaped being muted", pending=True
    ) == "confirmed"
    assert _notification_loudness_decision(
        "Notifications were safe from being muted", pending=False
    ) == "confirmed"
    assert _notification_loudness_decision(
        "Notifications were free from being muted", pending=True
    ) == "confirmed"
    assert _notification_loudness_decision(
        "Notifications were immune to being muted", pending=False
    ) == "confirmed"
    assert _notification_loudness_decision(
        "Notifications were saved from being muted", pending=True
    ) == "confirmed"
    assert _notification_loudness_decision(
        "I escaped muting notifications", pending=False
    ) == "confirmed"
    assert _notification_loudness_decision(
        "I was safe from muting notifications", pending=True
    ) is None
    assert _notification_loudness_decision(
        "I was immune to muting notifications", pending=False
    ) is None
    assert _notification_loudness_decision(
        "Notifications are free to be muted", pending=True
    ) is None
    assert _notification_loudness_decision(
        "Notifications were saved to be muted", pending=False
    ) is None
    assert _notification_loudness_decision(
        "I saved notifications to be muted", pending=True
    ) is None
    assert _notification_loudness_decision(
        "Die Nachrichten entgingen der Stummschaltung", pending=False
    ) == "confirmed"
    assert _notification_loudness_decision(
        "Die Nachrichten wurden vor der Stummschaltung verschont", pending=True
    ) == "confirmed"
    assert _notification_loudness_decision(
        "Die Nachrichten blieben von der Stummschaltung verschont", pending=False
    ) == "confirmed"
    assert _notification_loudness_decision(
        "Ich wurde vor der Stummschaltung verschont", pending=True
    ) is None
    assert _notification_loudness_decision(
        "Notifications escaped being muted yesterday", pending=False
    ) is None
    assert _notification_loudness_decision(
        "Notifications were safe from being muted, but they are muted", pending=True
    ) == "declined"
    assert _notification_loudness_decision(
        "Notifications were safe from being muted, but they are not muted", pending=False
    ) == "confirmed"


def test_loudness_free_text_does_not_decide_historical_status_as_current() -> None:
    assert _notification_loudness_decision("I used to have notifications on", pending=True) is None
    assert _notification_loudness_decision("I formerly had notifications on", pending=False) is None
    assert _notification_loudness_decision("I previously had notifications on", pending=True) is None
    assert _notification_loudness_decision("I had notifications on yesterday", pending=False) is None
    assert _notification_loudness_decision("I never turned notifications on", pending=True) == "declined"
    assert _notification_loudness_decision("I never turned notifications off", pending=False) == "confirmed"
    assert _notification_loudness_decision("I never muted notifications", pending=True) == "confirmed"
    assert _notification_loudness_decision("I never unmuted notifications", pending=False) == "declined"
    assert _notification_loudness_decision("I didn't turn notifications off", pending=True) == "confirmed"
    assert _notification_loudness_decision("I did not turn notifications off", pending=False) == "confirmed"
    assert _notification_loudness_decision("I didn't turn notifications on", pending=True) == "declined"
    assert _notification_loudness_decision("I don't have notifications off", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten waren vorher nicht stumm", pending=True) is None
    assert _notification_loudness_decision("Gestern waren die Nachrichten laut", pending=False) is None
    assert _notification_loudness_decision("I have notifications on now", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are on now", pending=False) == "confirmed"
    assert _notification_loudness_decision("Notifications were turned on just now", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications were enabled right now", pending=False) == "confirmed"
    assert _notification_loudness_decision("Notifications were turned on yesterday", pending=True) is None
    assert _notification_loudness_decision("Notifications were just turned on", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications were just enabled", pending=False) == "confirmed"
    assert _notification_loudness_decision("Notifications were recently turned on", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications were newly enabled", pending=False) == "confirmed"
    assert _notification_loudness_decision("Messages were just muted", pending=True) == "declined"
    assert _notification_loudness_decision("Notifications were recently disabled", pending=False) == "declined"
    assert _notification_loudness_decision("Ich stellte die Nachrichten laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Ich stellte die Nachrichten stumm", pending=False) == "declined"
    assert _notification_loudness_decision("Ich habe die Nachrichten nie stumm gestellt", pending=True) == "confirmed"
    assert _notification_loudness_decision(
        "I muted notifications yesterday, but they are loud now", pending=True
    ) == "confirmed"
    assert _notification_loudness_decision(
        "Notifications were muted yesterday but are loud now", pending=False
    ) == "confirmed"
    assert _notification_loudness_decision(
        "Gestern waren Benachrichtigungen aus, heute sind sie an", pending=True
    ) == "confirmed"
    assert _notification_loudness_decision(
        "I used to have notifications on, but now they are muted", pending=False
    ) == "declined"
    assert _notification_loudness_decision(
        "Früher waren die Benachrichtigungen nicht stumm, jetzt sind sie stumm", pending=True
    ) == "declined"


def test_loudness_free_text_does_not_decide_habitual_status_as_current() -> None:
    assert _notification_loudness_decision("I usually have notifications on", pending=True) is None
    assert _notification_loudness_decision("I always have notifications on", pending=False) is None
    assert _notification_loudness_decision("I often mute messages", pending=True) is None
    assert _notification_loudness_decision("I sometimes turn notifications off", pending=False) is None
    assert _notification_loudness_decision("I never turn notifications off", pending=True) is None
    assert _notification_loudness_decision("Normalerweise sind Benachrichtigungen an", pending=False) is None
    assert _notification_loudness_decision("Häufig sind Benachrichtigungen an", pending=True) is None
    assert _notification_loudness_decision("Grundsätzlich: Benachrichtigungen sind an", pending=True) is None
    assert _notification_loudness_decision("Aktuell sind Benachrichtigungen an", pending=True) == "confirmed"


def test_loudness_free_text_normalizes_historical_markers_before_matching() -> None:
    assert _notification_loudness_decision("Früher: Benachrichtigungen sind an", pending=True) is None


def test_loudness_free_text_recognizes_current_no_longer_status() -> None:
    assert _notification_loudness_decision("I no longer have notifications on", pending=True) == "declined"
    assert _notification_loudness_decision("I no longer mute messages", pending=False) is None
    assert _notification_loudness_decision("Messages are no longer muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are no longer off", pending=False) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind nicht mehr stumm", pending=True) == "confirmed"
    assert _notification_loudness_decision("Die Nachrichten sind nicht mehr laut", pending=False) == "declined"
    assert _notification_loudness_decision("Die Nachrichten sind aus", pending=True) == "declined"
    assert _notification_loudness_decision("Die Nachrichten sind nicht mehr aus", pending=True) == "confirmed"
    assert _notification_loudness_decision("Sie sind noch stumm", pending=True) == "declined"
    assert _notification_loudness_decision("Sie sind noch nicht stumm", pending=True) == "confirmed"
    assert _notification_loudness_decision("Sie sind noch laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Sie sind noch nicht laut", pending=True) == "declined"
    assert _notification_loudness_decision("They are not muted anymore", pending=True) == "confirmed"
    assert _notification_loudness_decision("They are no longer loud", pending=True) == "declined"
    assert _notification_loudness_decision("They are no longer off", pending=True) == "confirmed"
    assert _notification_loudness_decision("They are not muted any longer", pending=True) == "confirmed"
    assert _notification_loudness_decision("They are not loud any longer", pending=True) == "declined"
    assert _notification_loudness_decision("They are not off any longer", pending=True) == "confirmed"


def test_loudness_free_text_recognizes_already_and_not_yet_status() -> None:
    assert _notification_loudness_decision("Notifications are already on", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are already loud", pending=False) == "confirmed"
    assert _notification_loudness_decision("Notifications are already muted", pending=True) == "declined"
    assert _notification_loudness_decision("They are already on", pending=True) == "confirmed"
    assert _notification_loudness_decision("They are already muted", pending=True) == "declined"
    assert _notification_loudness_decision("Sie sind bereits laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("Sie sind bereits stumm", pending=True) == "declined"
    assert _notification_loudness_decision("Notifications are not yet muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("They are not yet muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("They are not yet loud", pending=True) == "declined"
    assert _notification_loudness_decision("No, not yet", pending=True) == "declined"


def test_loudness_free_text_does_not_decide_conditional_status_as_current() -> None:
    assert _notification_loudness_decision("If notifications are on, reminders work", pending=True) is None
    assert _notification_loudness_decision("When messages are loud, I notice them", pending=False) is None
    assert _notification_loudness_decision("Assuming notifications are on", pending=True) is None
    assert _notification_loudness_decision("Suppose messages are loud", pending=False) is None
    assert _notification_loudness_decision("Unless notifications are off", pending=True) is None
    assert _notification_loudness_decision("Provided messages are not muted", pending=False) is None
    assert _notification_loudness_decision("Falls Benachrichtigungen an sind", pending=True) is None
    assert _notification_loudness_decision("Notifications are loud if they are not muted", pending=True) is None
    assert _notification_loudness_decision("Die Nachrichten sind laut, wenn sie nicht stumm sind", pending=True) is None
    assert _notification_loudness_decision("Notifications are not muted provided they are loud", pending=True) is None
    assert _notification_loudness_decision("Notifications are loud because they are not muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are not muted because they are loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are loud, but I did not change them", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are loud, but I did not set them loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are loud, but I did not turn them on", pending=True) == "confirmed"
    assert _notification_loudness_decision("Notifications are loud because they were muted", pending=True) == "confirmed"


def test_loudness_free_text_does_not_decide_negated_keep_requests() -> None:
    assert _notification_loudness_decision("Don't keep messages muted", pending=True) is None
    assert _notification_loudness_decision("Do not keep notifications off", pending=False) is None
    assert _notification_loudness_decision("Don't leave messages muted", pending=True) is None
    assert _notification_loudness_decision("Do not leave notifications off", pending=False) is None
    assert _notification_loudness_decision("Nicht stumm lassen", pending=True) is None
    assert _notification_loudness_decision("Bitte nicht stumm lassen", pending=False) is None
    assert _notification_loudness_decision("Die Nachrichten sind nicht stumm", pending=True) == "confirmed"
    assert _notification_loudness_decision("I don't leave messages muted", pending=True) is None
    assert _notification_loudness_decision("I do not keep notifications off", pending=False) is None
    assert _notification_loudness_decision("I don't mute messages", pending=True) is None
    assert _notification_loudness_decision("I do not turn notifications on", pending=False) is None
    assert _notification_loudness_decision("I leave messages muted", pending=True) is None
    assert _notification_loudness_decision("I leave notifications off", pending=False) is None
    assert _notification_loudness_decision("Ich lasse die Nachrichten stumm", pending=True) is None
    assert _notification_loudness_decision("Ich lasse die Nachrichten nicht stumm", pending=False) is None
    assert _notification_loudness_decision("I set notifications to loud", pending=True) is None
    assert _notification_loudness_decision("I make messages loud", pending=False) is None


def test_loudness_free_text_accepts_completed_set_and_make_forms() -> None:
    assert _notification_loudness_decision("I have set notifications to loud", pending=False) == "confirmed"
    assert _notification_loudness_decision("I have set them to loud", pending=True) == "confirmed"
    assert _notification_loudness_decision("I have made messages loud", pending=False) == "confirmed"
    assert _notification_loudness_decision("I have made them loud", pending=True) == "confirmed"


def test_loudness_free_text_does_not_decide_present_actions_as_completed() -> None:
    assert _notification_loudness_decision("I turn notifications on", pending=True) is None
    assert _notification_loudness_decision("I switch notifications on", pending=False) is None
    assert _notification_loudness_decision("I mute messages", pending=True) is None
    assert _notification_loudness_decision("Ich schalte Benachrichtigungen an", pending=True) is None
    assert _notification_loudness_decision("Ich aktiviere Benachrichtigungen", pending=False) is None
    assert _notification_loudness_decision("Ich habe Benachrichtigungen angeschaltet", pending=True) == "confirmed"
    assert _notification_loudness_decision("I make messages muted", pending=True) is None
    assert _notification_loudness_decision("I put notifications on", pending=True) is None
    assert _notification_loudness_decision("I set notifications to audible", pending=True) is None
    assert _notification_loudness_decision("I put notifications on loud", pending=True) is None
    assert _notification_loudness_decision("I activate notifications", pending=False) is None
    assert _notification_loudness_decision("I disable notifications", pending=True) is None


def test_loudness_free_text_accepts_affirmation_variants_with_context() -> None:
    assert _notification_loudness_decision("jo, laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("jep, Nachrichten sind an", pending=True) == "confirmed"
    assert _notification_loudness_decision("okay, laut", pending=True) == "confirmed"
    assert _notification_loudness_decision("klar, messages are loud", pending=True) == "confirmed"


def test_loudness_free_text_accepts_pending_pronoun_statuses() -> None:
    assert _notification_loudness_decision("Sie sind an", pending=True) == "confirmed"
    assert _notification_loudness_decision("Sie sind nicht stumm", pending=True) == "confirmed"
    assert _notification_loudness_decision("They are on", pending=True) == "confirmed"
    assert _notification_loudness_decision("They're not muted", pending=True) == "confirmed"
    assert _notification_loudness_decision("They are not off", pending=True) == "confirmed"
    assert _notification_loudness_decision("Sie sind nicht ausgeschaltet", pending=True) == "confirmed"
    assert _notification_loudness_decision("Sie sind aus", pending=True) == "declined"
    assert _notification_loudness_decision("Sie sind nicht laut", pending=True) == "declined"
    assert _notification_loudness_decision("They aren't loud", pending=True) == "declined"
    assert _notification_loudness_decision("They are muted", pending=True) == "declined"
    assert _notification_loudness_decision("They are disabled", pending=True) == "declined"
    assert _notification_loudness_decision("They are on?", pending=True) is None
    assert _notification_loudness_decision("Sie sind nicht stumm?", pending=True) is None
    assert _notification_loudness_decision("They are on", pending=False) is None


def test_loudness_free_text_keeps_negation_precedence_without_pending_state() -> None:
    assert _notification_loudness_decision("Benachrichtigungen sind deaktiviert", pending=False) == "declined"
    assert _notification_loudness_decision("Benachrichtigungen sind nicht aktiviert", pending=False) == "declined"


def test_loudness_scheduler_does_not_duplicate_dispatching_prompt(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    now = datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    assert maybe_notification_loudness_prompt_action(
        event(identity), account_store, account_id, now=now - timedelta(hours=7)
    ) is not None
    set_identity_last_seen(account_store, identity, now - timedelta(minutes=4))
    account_store.append_proactive_outbox_item(
        account_id,
        {
            "status": "dispatching",
            "system_item": NOTIFICATION_LOUDNESS_SYSTEM_ITEM,
            "route_key": "telegram:1:chat-1",
            "route": {"channel": "telegram", "chat_id": "chat-1", "chat_type": "private", "adapter_slot": 1},
        },
    )

    assert queue_due_notification_loudness_prompts(account_store, account_id, now=now) == ()
    assert len(account_store.read_proactive_outbox(account_id)) == 1


def test_loudness_outbox_item_is_inactive_after_account_route_changes(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    assert maybe_notification_loudness_prompt_action(
        event(identity), account_store, account_id, now=datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    ) is not None

    account_store.update_identity_route(identity, channel="telegram", chat_id="chat-2", chat_type="private", adapter_slot=1)

    item = {
        "status": "queued",
        "system_item": NOTIFICATION_LOUDNESS_SYSTEM_ITEM,
        "route_key": "telegram:1:chat-1",
        "route": {"channel": "telegram", "chat_id": "chat-1", "chat_type": "private", "adapter_slot": 1},
    }
    assert notification_loudness_outbox_item_is_active(account_store, account_id, item) is False


def test_inactive_pending_loudness_check_is_not_resurrected_by_incoming_message(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    state = account_store.read_agent_state(account_id)
    state["notification_loudness"] = {
        "schema_version": 1,
        "routes": {
            "telegram:1:chat-1": {
                "status": "pending",
                "checks_active": False,
                "route": {"channel": "telegram", "chat_id": "chat-1", "chat_type": "private", "adapter_slot": 1},
                "identity_key": identity,
            }
        },
    }
    account_store.write_agent_state(account_id, state)

    assert maybe_notification_loudness_prompt_action(
        event(identity), account_store, account_id, now=datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    ) is None
    assert maybe_handle_notification_loudness_response(
        event(identity, "ja, laut"), account_store, account_id, now=datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    ) is None
    route_state = account_store.read_agent_state(account_id)["notification_loudness"]["routes"]["telegram:1:chat-1"]
    assert route_state["status"] == "pending"
    assert route_state["checks_active"] is False


def test_terminal_case_variant_route_wins_over_duplicate_pending_route(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    state = account_store.read_agent_state(account_id)
    state["notification_loudness"] = {
        "schema_version": 1,
        "routes": {
            "telegram:1:chat-1": {
                "status": "pending",
                "checks_active": True,
                "route": {"channel": "telegram", "chat_id": "chat-1", "chat_type": "private", "adapter_slot": 1},
                "identity_key": identity,
            },
            "TeLegram:1:chat-1": {
                "status": "declined",
                "checks_active": False,
                "route": {"channel": "TeLegram", "chat_id": "chat-1", "chat_type": "Private", "adapter_slot": 1},
                "identity_key": identity,
            },
        },
    }
    account_store.write_agent_state(account_id, state)
    set_identity_last_seen(account_store, identity, datetime(2026, 6, 15, 15, tzinfo=timezone.utc))

    assert maybe_notification_loudness_prompt_action(
        event(identity), account_store, account_id, now=datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    ) is None
    assert queue_due_notification_loudness_prompts(
        account_store, account_id, now=datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    ) == ()


def test_concurrent_loudness_scheduler_runs_queue_only_one_prompt(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    now = datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    assert maybe_notification_loudness_prompt_action(event(identity), account_store, account_id, now=now - timedelta(hours=7)) is not None
    set_identity_last_seen(account_store, identity, now - timedelta(minutes=4))

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(
            executor.map(
                lambda _: queue_due_notification_loudness_prompts(account_store, account_id, now=now),
                (1, 2),
            )
        )

    assert sum(len(result) for result in results) == 1
    assert len(account_store.read_proactive_outbox(account_id)) == 1


def test_concurrent_incoming_messages_prompt_only_once(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    now = datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    incoming_event = event(identity)

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(
            executor.map(
                lambda _: maybe_notification_loudness_prompt_action(incoming_event, account_store, account_id, now=now),
                (1, 2),
            )
        )

    assert sum(result is not None for result in results) == 1
    route_state = account_store.read_agent_state(account_id)["notification_loudness"]["routes"]["telegram:1:chat-1"]
    assert route_state["status"] == "pending"
    assert route_state["prompted_windows_by_date"]["2026-06-15"] == ["second"]


def test_concurrent_loudness_confirmations_reply_only_once(tmp_path) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    incoming_event = event(identity, "ja, laut")
    assert maybe_notification_loudness_prompt_action(
        event(identity), account_store, account_id, now=datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    ) is not None

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(
            executor.map(
                lambda _: maybe_handle_notification_loudness_response(
                    incoming_event,
                    account_store,
                    account_id,
                    now=datetime(2026, 6, 15, 15, tzinfo=timezone.utc),
                ),
                (1, 2),
            )
        )

    assert sum(result is not None for result in results) == 1
    route_state = account_store.read_agent_state(account_id)["notification_loudness"]["routes"]["telegram:1:chat-1"]
    assert route_state["status"] == "confirmed"


def test_scheduler_preserves_concurrent_agent_state_update(tmp_path, monkeypatch) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    now = datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    set_identity_last_seen(account_store, identity, now)
    original_read = AccountStore.read_agent_state
    scheduler_read = threading.Event()
    release_scheduler = threading.Event()
    errors: list[BaseException] = []

    def gated_read(current_store, current_account_id):
        value = original_read(current_store, current_account_id)
        if threading.current_thread().name == "loudness-scheduler-state-race":
            scheduler_read.set()
            if not release_scheduler.wait(timeout=2):
                raise AssertionError("scheduler read gate was not released")
        return value

    monkeypatch.setattr(AccountStore, "read_agent_state", gated_read)

    def run_scheduler() -> None:
        try:
            queue_due_notification_loudness_prompts(account_store, account_id, now=now)
        except BaseException as exc:  # pragma: no cover - only used to report thread failures.
            errors.append(exc)

    def run_state_writer() -> None:
        try:
            state = account_store.read_agent_state(account_id)
            state["concurrent_state_marker"] = "preserve"
            account_store.write_agent_state(account_id, state)
        except BaseException as exc:  # pragma: no cover - only used to report thread failures.
            errors.append(exc)

    scheduler = threading.Thread(target=run_scheduler, name="loudness-scheduler-state-race")
    writer = threading.Thread(target=run_state_writer, name="agent-state-writer")
    scheduler.start()
    assert scheduler_read.wait(timeout=1)
    writer.start()
    release_scheduler.set()
    scheduler.join(timeout=2)
    writer.join(timeout=2)

    assert errors == []
    assert not scheduler.is_alive()
    assert not writer.is_alive()
    assert account_store.read_agent_state(account_id).get("concurrent_state_marker") == "preserve"


def test_scheduler_cannot_overwrite_concurrent_loudness_confirmation(tmp_path, monkeypatch) -> None:
    account_store = store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = prepare_account_with_route(account_store, identity)
    now = datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    assert maybe_notification_loudness_prompt_action(event(identity), account_store, account_id, now=now) is not None
    set_identity_last_seen(account_store, identity, now)
    original_read = AccountStore.read_agent_state
    scheduler_read = threading.Event()
    responder_started = threading.Event()
    release_scheduler = threading.Event()
    errors: list[BaseException] = []

    def gated_read(current_store, current_account_id):
        value = original_read(current_store, current_account_id)
        if threading.current_thread().name == "loudness-scheduler":
            scheduler_read.set()
            if not release_scheduler.wait(timeout=2):
                raise AssertionError("scheduler read gate was not released")
        return value

    monkeypatch.setattr(AccountStore, "read_agent_state", gated_read)

    def run_scheduler() -> None:
        try:
            queue_due_notification_loudness_prompts(account_store, account_id, now=now)
        except BaseException as exc:  # pragma: no cover - only used to report thread failures.
            errors.append(exc)

    def run_responder() -> None:
        try:
            responder_started.set()
            maybe_handle_notification_loudness_response(event(identity, "ja, laut"), account_store, account_id, now=now)
        except BaseException as exc:  # pragma: no cover - only used to report thread failures.
            errors.append(exc)

    scheduler = threading.Thread(target=run_scheduler, name="loudness-scheduler")
    responder = threading.Thread(target=run_responder, name="loudness-responder")
    scheduler.start()
    assert scheduler_read.wait(timeout=1)
    responder.start()
    assert responder_started.wait(timeout=1)
    release_scheduler.set()
    scheduler.join(timeout=2)
    responder.join(timeout=2)

    assert errors == []
    assert not scheduler.is_alive()
    assert not responder.is_alive()
    route_state = account_store.read_agent_state(account_id)["notification_loudness"]["routes"]["telegram:1:chat-1"]
    assert route_state["status"] == "confirmed"
