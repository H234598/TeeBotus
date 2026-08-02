from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from TeeBotus.decisions import decide_crisis_location_context
from TeeBotus.instructions import BotInstructions
from TeeBotus.runtime.accounts import ACCOUNT_MEMORY_KEY_PURPOSE, AccountStore, StaticSecretProvider, telegram_identity_key
from TeeBotus.runtime.crisis_location import (
    CrisisLocationTarget,
    crisis_location_target_from_env,
    dispatch_due_crisis_location_items,
    queue_crisis_location_forward,
)
from TeeBotus.runtime.events import IncomingEvent, IncomingLocation
from TeeBotus.runtime.engine import (
    CRISIS_LOCATION_FLOW,
    CRISIS_LOCATION_STATE_ERROR,
    EXECUTIVE_EXCLUSION_FLOW,
    TeeBotusEngine,
)
from TeeBotus.runtime.sqlite_memory import SQLiteAccountMemoryBackend, SQLiteMemoryConfig
from TeeBotus.runtime.state import pending_flow_scope


def _store(tmp_path) -> tuple[AccountStore, str]:
    provider = StaticSecretProvider(b"x" * 32)
    store = AccountStore(tmp_path / "accounts", "Depressionsbot", provider)
    store._account_memory_backend = SQLiteAccountMemoryBackend(
        instance_name="Depressionsbot",
        provider=provider,
        purpose=ACCOUNT_MEMORY_KEY_PURPOSE,
        config=SQLiteMemoryConfig(path=tmp_path / "Account_Memory.sqlite3", fallback_path=None),
    )
    account_id = store.resolve_or_create_account(telegram_identity_key(1))
    store.write_crisis_location_outbox(account_id, [])
    store.write_crisis_location_dispatch_results(account_id, [])
    return store, account_id


def _event(text: str, *, location: IncomingLocation | None = None, chat_id: str = "123") -> IncomingEvent:
    return IncomingEvent(
        event_id="telegram:1",
        instance="Depressionsbot",
        channel="telegram",
        adapter_slot=1,
        identity_key=telegram_identity_key(1),
        chat_id=chat_id,
        chat_type="private",
        sender_id="1",
        text=text,
        message_ref="1",
        location=location,
    )


def _pending_scope() -> str:
    return pending_flow_scope(
        channel="telegram",
        adapter_slot=1,
        chat_type="private",
        chat_id="123",
        identity_key=telegram_identity_key(1),
    )


def test_crisis_location_decision_uses_one_typed_model_call() -> None:
    calls: list[tuple[str, str]] = []

    def runner(prompt: str, schema: type[object]) -> dict[str, object]:
        calls.append((prompt, schema.__name__))
        return {
            "context": "crisis",
            "confidence": 0.96,
            "reason_short": "User describes immediate danger",
            "source": "model",
        }

    decision = decide_crisis_location_context(
        "Hier sind meine Koordinaten.",
        reply_to_text="Bitte sende deinen Standort, wenn du akut Hilfe brauchst.",
        model_runner=runner,
    )

    assert decision.context == "crisis"
    assert len(calls) == 1
    assert calls[0][1] == "CrisisLocationDecision"
    assert "destination" not in decision.model_dump()


def test_crisis_location_decision_fails_to_unclear() -> None:
    decision = decide_crisis_location_context("geo:52.52,13.40", model_runner=None)

    assert decision.context == "unclear"
    assert decision.confidence == 0.0
    assert decision.source == "fallback"


def test_low_confidence_crisis_location_decision_becomes_unclear() -> None:
    def runner(_prompt: str, _schema: type[object]) -> dict[str, object]:
        return {
            "context": "crisis",
            "confidence": 0.6,
            "reason_short": "Insufficient context",
            "source": "model",
        }

    decision = decide_crisis_location_context("Hier.", model_runner=runner)

    assert decision.context == "unclear"
    assert decision.source == "model"


def test_crisis_location_decision_input_is_bounded() -> None:
    captured = ""

    def runner(prompt: str, _schema: type[object]) -> dict[str, object]:
        nonlocal captured
        captured = prompt
        return {
            "context": "ordinary",
            "confidence": 0.99,
            "reason_short": "Ordinary shared location",
            "source": "model",
        }

    decision = decide_crisis_location_context("x" * 20000, reply_to_text="y" * 20000, model_runner=runner)

    assert decision.context == "ordinary"
    assert len(captured) < 9000


def test_crisis_location_target_is_configurable_without_model_input() -> None:
    target = crisis_location_target_from_env(
        {
            "TEEBOTUS_CRISIS_LOCATION_TARGET_CHANNEL": "signal",
            "TEEBOTUS_CRISIS_LOCATION_TARGET_ADAPTER_SLOT": "2",
            "TEEBOTUS_CRISIS_LOCATION_TARGET_CHAT_ID": "+49123",
        },
        default_chat_id="395935293",
    )

    assert target is not None
    assert target.as_route() == {
        "channel": "signal",
        "adapter_slot": 2,
        "chat_id": "+49123",
        "chat_type": "private",
    }


def test_disabled_crisis_location_target_skips_classifier_and_consent(tmp_path, monkeypatch) -> None:
    store, account_id = _store(tmp_path)
    monkeypatch.setenv("TEEBOTUS_CRISIS_LOCATION_FORWARDING_ENABLED", "false")
    schemas: list[str] = []

    def runner(_prompt: str, schema: type[object]) -> dict[str, object]:
        schemas.append(schema.__name__)
        raise RuntimeError("other decisions disabled")

    engine = TeeBotusEngine(
        account_store=store,
        instructions=BotInstructions(user_memory_enabled=True),
        structured_decision_runner=runner,
    )

    actions = engine.process(_event("Hier.", location=IncomingLocation(52.52, 13.4, None, "telegram_native")))

    assert "CrisisLocationDecision" not in schemas
    assert store.read_crisis_location_outbox(account_id) == []
    assert all(
        "/crisis_location_forward" not in [button.text for button in getattr(action, "buttons", ())]
        for action in actions
    )


def test_crisis_location_queue_persists_minimal_encrypted_outbox_item(tmp_path) -> None:
    store, account_id = _store(tmp_path)
    now = datetime(2026, 8, 1, 12, 0, tzinfo=timezone.utc)

    item_id = queue_crisis_location_forward(
        store,
        account_id,
        location=IncomingLocation(52.520008, 13.404954, 8.5, "telegram_native"),
        target=CrisisLocationTarget(channel="telegram", adapter_slot=1, chat_id="395935293"),
        instance_name="Depressionsbot",
        now=now,
    )

    rows = store.read_crisis_location_outbox(account_id)
    assert rows == [
        {
            "id": item_id,
            "schema_version": 1,
            "status": "queued",
            "created_at": now.isoformat(timespec="seconds"),
            "updated_at": now.isoformat(timespec="seconds"),
            "expires_at": (now + timedelta(minutes=15)).isoformat(timespec="seconds"),
            "instance_name": "Depressionsbot",
            "location": {
                "latitude": 52.520008,
                "longitude": 13.404954,
                "accuracy_meters": 8.5,
            },
            "target": {"channel": "telegram", "adapter_slot": 1, "chat_id": "395935293", "chat_type": "private"},
            "dispatch_attempts": 0,
        }
    ]
    assert not (store.account_dir(account_id) / "Crisis_Location_Outbox.jsonl").exists()


def test_crisis_location_dispatch_sends_then_scrubs_coordinates(tmp_path) -> None:
    store, account_id = _store(tmp_path)
    now = datetime(2026, 8, 1, 12, 0, tzinfo=timezone.utc)
    item_id = queue_crisis_location_forward(
        store,
        account_id,
        location=IncomingLocation(52.520008, 13.404954, 8.5, "telegram_native"),
        target=CrisisLocationTarget(channel="telegram", adapter_slot=1, chat_id="395935293"),
        instance_name="Depressionsbot",
        now=now,
    )
    sent: list[tuple[dict[str, object], object, dict[str, object]]] = []

    async def sender(route, action, metadata):
        sent.append((route, action, metadata))
        return "message-7"

    results = asyncio.run(
        dispatch_due_crisis_location_items(
            store,
            account_id,
            senders={"telegram": sender},
            now=now,
        )
    )

    assert len(results) == 1
    assert results[0].status == "sent"
    assert results[0].item_id == item_id
    assert sent[0][0] == {
        "channel": "telegram",
        "adapter_slot": 1,
        "chat_id": "395935293",
        "chat_type": "private",
    }
    assert "52.520008, 13.404954" in sent[0][1].text
    stored = store.read_crisis_location_outbox(account_id)[0]
    assert stored["status"] == "sent"
    assert "location" not in stored
    dispatch_rows = store.read_crisis_location_dispatch_results(account_id)
    assert dispatch_rows[0]["status"] == "sent"
    assert "location" not in dispatch_rows[0]


def test_engine_asks_before_queueing_crisis_location(tmp_path) -> None:
    store, account_id = _store(tmp_path)
    calls: list[str] = []

    def runner(_prompt: str, schema: type[object]) -> dict[str, object]:
        calls.append(schema.__name__)
        assert schema.__name__ == "MessageDecision"
        return {
            "intent": {"intent": "chat", "confidence": 0.98},
            "crisis_location": {
                "context": "crisis",
                "confidence": 0.98,
                "reason_short": "Immediate danger",
                "source": "model",
            },
        }

    engine = TeeBotusEngine(
        account_store=store,
        instructions=BotInstructions(user_memory_enabled=True),
        structured_decision_runner=runner,
    )
    location = IncomingLocation(52.520008, 13.404954, 8.5, "telegram_native")

    actions = engine.process(_event("Ich brauche akut Hilfe.", location=location))

    assert calls == ["MessageDecision"]
    assert store.read_crisis_location_outbox(account_id) == []
    assert len(actions) == 1
    assert "weiterleiten" in actions[0].text.casefold()
    assert "112" in actions[0].text
    assert [button.text for button in actions[0].buttons] == [
        "/crisis_location_forward",
        "/crisis_location_decline",
    ]


def test_crisis_location_preempts_executive_exclusion_when_both_facets_match(tmp_path) -> None:
    store, account_id = _store(tmp_path)

    def runner(_prompt: str, schema: type[object]) -> dict[str, object]:
        assert schema.__name__ == "MessageDecision"
        return {
            "intent": {"intent": "chat", "confidence": 0.99},
            "executive": {
                "is_executive": True,
                "occupation": "Polizist",
                "confidence": 0.99,
                "reason_short": "Explicit current occupation",
                "source": "model",
            },
            "crisis_location": {
                "context": "crisis",
                "confidence": 0.99,
                "reason_short": "Immediate danger",
                "source": "model",
            },
        }

    engine = TeeBotusEngine(
        account_store=store,
        instructions=BotInstructions(user_memory_enabled=True),
        structured_decision_runner=runner,
    )

    actions = engine.process(
        _event("Ich bin Polizist und brauche akut Hilfe.", location=IncomingLocation(52.52, 13.4, 8.0, "telegram_native"))
    )

    assert [button.text for button in actions[0].buttons] == [
        "/crisis_location_forward",
        "/crisis_location_decline",
    ]
    assert engine.state.get_pending_flow(
        "Depressionsbot",
        account_id,
        CRISIS_LOCATION_FLOW,
        conversation_scope=_pending_scope(),
    ) is not None
    assert engine.state.get_pending_flow(
        "Depressionsbot",
        account_id,
        EXECUTIVE_EXCLUSION_FLOW,
        conversation_scope=_pending_scope(),
    ) is None


def test_engine_does_not_offer_forwarding_for_ordinary_location_context(tmp_path) -> None:
    store, account_id = _store(tmp_path)

    def runner(_prompt: str, schema: type[object]) -> dict[str, object]:
        if schema.__name__ == "MessageDecision":
            return {
                "intent": {"intent": "chat", "confidence": 0.99},
                "crisis_location": {
                    "context": "ordinary",
                    "confidence": 0.99,
                    "reason_short": "Routine meeting place",
                    "source": "model",
                },
            }
        raise RuntimeError("other structured decisions disabled")

    engine = TeeBotusEngine(
        account_store=store,
        instructions=BotInstructions(user_memory_enabled=True),
        structured_decision_runner=runner,
    )

    actions = engine.process(
        _event("Hier treffen wir uns.", location=IncomingLocation(52.52, 13.4, None, "telegram_native"))
    )

    assert store.read_crisis_location_outbox(account_id) == []
    assert all(
        "/crisis_location_forward" not in [button.text for button in getattr(action, "buttons", ())]
        for action in actions
    )


def test_engine_queues_crisis_location_only_after_matching_confirmation(tmp_path) -> None:
    store, account_id = _store(tmp_path)

    def runner(_prompt: str, _schema: type[object]) -> dict[str, object]:
        return {
            "context": "crisis",
            "confidence": 0.98,
            "reason_short": "Immediate danger",
            "source": "model",
        }

    engine = TeeBotusEngine(
        account_store=store,
        instructions=BotInstructions(user_memory_enabled=True),
        structured_decision_runner=runner,
    )
    engine.process(
        _event(
            "Ich brauche akut Hilfe.",
            location=IncomingLocation(52.520008, 13.404954, 8.5, "telegram_native"),
        )
    )

    actions = engine.process(_event("/crisis_location_forward"))

    rows = store.read_crisis_location_outbox(account_id)
    assert len(rows) == 1
    assert rows[0]["location"]["latitude"] == 52.520008
    assert "vorgemerkt" in actions[0].text.casefold()
    assert "zugestellt" not in actions[0].text.casefold()


def test_engine_does_not_queue_crisis_location_when_pending_state_cannot_be_consumed(tmp_path, monkeypatch) -> None:
    store, account_id = _store(tmp_path)
    engine = TeeBotusEngine(
        account_store=store,
        instructions=BotInstructions(user_memory_enabled=True),
        structured_decision_runner=lambda _prompt, _schema: {
            "context": "crisis",
            "confidence": 0.98,
            "reason_short": "Immediate danger",
            "source": "model",
        },
    )
    engine.process(
        _event(
            "Ich brauche akut Hilfe.",
            location=IncomingLocation(52.520008, 13.404954, 8.5, "telegram_native"),
        )
    )
    monkeypatch.setattr(engine.state, "consume_pending_flow", lambda *_args, **_kwargs: None)

    actions = engine.process(_event("/crisis_location_forward"))

    assert actions[0].text == CRISIS_LOCATION_STATE_ERROR
    assert store.read_crisis_location_outbox(account_id) == []


def test_engine_does_not_run_crisis_location_decision_without_location(tmp_path) -> None:
    store, _account_id = _store(tmp_path)
    schemas: list[str] = []

    def runner(_prompt: str, schema: type[object]) -> dict[str, object]:
        schemas.append(schema.__name__)
        raise RuntimeError("not available")

    engine = TeeBotusEngine(
        account_store=store,
        instructions=BotInstructions(user_memory_enabled=True),
        structured_decision_runner=runner,
    )

    engine.process(_event("Guten Morgen."))

    assert "CrisisLocationDecision" not in schemas


def test_crisis_location_fast_path_skips_state_for_normal_message(tmp_path, monkeypatch) -> None:
    store, account_id = _store(tmp_path)
    engine = TeeBotusEngine(account_store=store, instructions=BotInstructions(user_memory_enabled=True))

    def fail_state_lookup(*_args, **_kwargs):
        raise AssertionError("normal messages must not touch crisis-location state")

    monkeypatch.setattr(engine.state, "get_pending_flow", fail_state_lookup)

    assert engine._crisis_location_actions(_event("Guten Morgen."), account_id) is None


def test_engine_decline_discards_pending_location_without_queueing(tmp_path) -> None:
    store, account_id = _store(tmp_path)

    def runner(_prompt: str, _schema: type[object]) -> dict[str, object]:
        return {"context": "crisis", "confidence": 0.99, "reason_short": "Acute", "source": "model"}

    engine = TeeBotusEngine(
        account_store=store,
        instructions=BotInstructions(user_memory_enabled=True),
        structured_decision_runner=runner,
    )
    engine.process(_event("Akut.", location=IncomingLocation(52.52, 13.4, None, "telegram_native")))

    actions = engine.process(_event("/crisis_location_decline"))

    assert "nicht weitergeleitet" in actions[0].text.casefold()
    assert store.read_crisis_location_outbox(account_id) == []


def test_engine_pending_crisis_location_accepts_standard_cancel_command(tmp_path) -> None:
    store, account_id = _store(tmp_path)
    engine = TeeBotusEngine(
        account_store=store,
        instructions=BotInstructions(user_memory_enabled=True),
    )
    engine.state.set_pending_flow(
        "Depressionsbot",
        account_id,
        "crisis_location",
        {
            "channel": "telegram",
            "chat_id": "123",
            "identity_key": telegram_identity_key(1),
            "latitude": 52.52,
            "longitude": 13.4,
            "request_id": "a" * 32,
        },
        conversation_scope=_pending_scope(),
    )

    actions = engine.process(_event("/cancel"))

    assert actions[0].text == "Verstanden. Der Standort wird nicht weitergeleitet."
    assert engine.state.get_pending_flow(
        "Depressionsbot",
        account_id,
        "crisis_location",
        conversation_scope=_pending_scope(),
    ) is None
    assert store.read_crisis_location_outbox(account_id) == []


def test_engine_rejects_crisis_location_confirmation_from_other_chat(tmp_path) -> None:
    store, account_id = _store(tmp_path)

    def runner(_prompt: str, _schema: type[object]) -> dict[str, object]:
        return {"context": "crisis", "confidence": 0.99, "reason_short": "Acute", "source": "model"}

    engine = TeeBotusEngine(
        account_store=store,
        instructions=BotInstructions(user_memory_enabled=True),
        structured_decision_runner=runner,
    )
    engine.process(_event("Akut.", location=IncomingLocation(52.52, 13.4, None, "telegram_native")))

    engine.process(_event("/crisis_location_forward", chat_id="999"))

    assert store.read_crisis_location_outbox(account_id) == []


def test_engine_classifier_failure_asks_instead_of_forwarding(tmp_path) -> None:
    store, account_id = _store(tmp_path)
    calls = 0

    def runner(_prompt: str, _schema: type[object]) -> dict[str, object]:
        nonlocal calls
        calls += 1
        raise RuntimeError("provider unavailable")

    engine = TeeBotusEngine(
        account_store=store,
        instructions=BotInstructions(user_memory_enabled=True),
        structured_decision_runner=runner,
    )

    actions = engine.process(_event("", location=IncomingLocation(52.52, 13.4, None, "telegram_native")))

    assert calls == 1
    assert "nicht sicher" in actions[0].text.casefold()
    assert store.read_crisis_location_outbox(account_id) == []


def test_engine_does_not_send_coordinates_to_crisis_classifier(tmp_path) -> None:
    store, _account_id = _store(tmp_path)
    captured_prompt = ""

    def runner(prompt: str, schema: type[object]) -> dict[str, object]:
        nonlocal captured_prompt
        captured_prompt = prompt
        assert schema.__name__ == "MessageDecision"
        return {
            "intent": {"intent": "chat", "confidence": 0.9},
            "crisis_location": {
                "context": "unclear",
                "confidence": 0.9,
                "reason_short": "No context",
                "source": "model",
            },
        }

    engine = TeeBotusEngine(
        account_store=store,
        instructions=BotInstructions(user_memory_enabled=True),
        structured_decision_runner=runner,
    )

    engine.process(_event("geo:52.520008,13.404954", location=IncomingLocation(52.520008, 13.404954, 8.5, "signal_text")))

    assert "52.520008" not in captured_prompt
    assert "13.404954" not in captured_prompt
    assert "[location shared]" in captured_prompt


def test_crisis_location_dispatch_failure_keeps_coordinates_for_retry(tmp_path) -> None:
    store, account_id = _store(tmp_path)
    now = datetime(2026, 8, 1, 12, 0, tzinfo=timezone.utc)
    queue_crisis_location_forward(
        store,
        account_id,
        location=IncomingLocation(52.52, 13.4, None, "signal_text"),
        target=CrisisLocationTarget(channel="telegram", adapter_slot=1, chat_id="395935293"),
        instance_name="Depressionsbot",
        now=now,
    )

    def sender(_route, _action, _item):
        raise RuntimeError("offline")

    results = asyncio.run(
        dispatch_due_crisis_location_items(store, account_id, senders={"telegram": sender}, now=now)
    )

    assert results[0].status == "failed"
    stored = store.read_crisis_location_outbox(account_id)[0]
    assert stored["status"] == "queued"
    assert stored["location"] == {"latitude": 52.52, "longitude": 13.4, "accuracy_meters": None}


def test_crisis_location_missing_sender_keeps_coordinates_for_retry(tmp_path) -> None:
    store, account_id = _store(tmp_path)
    now = datetime(2026, 8, 1, 12, 0, tzinfo=timezone.utc)
    queue_crisis_location_forward(
        store,
        account_id,
        location=IncomingLocation(52.52, 13.4, None, "signal_text"),
        target=CrisisLocationTarget(channel="telegram", adapter_slot=1, chat_id="395935293"),
        instance_name="Depressionsbot",
        now=now,
    )

    results = asyncio.run(dispatch_due_crisis_location_items(store, account_id, senders={}, now=now))

    assert results[0].reason == "no_sender"
    stored = store.read_crisis_location_outbox(account_id)[0]
    assert stored["status"] == "queued"
    assert "location" in stored


def test_crisis_location_dispatch_expiry_scrubs_without_sending(tmp_path) -> None:
    store, account_id = _store(tmp_path)
    created_at = datetime(2026, 8, 1, 12, 0, tzinfo=timezone.utc)
    queue_crisis_location_forward(
        store,
        account_id,
        location=IncomingLocation(52.52, 13.4, None, "signal_text"),
        target=CrisisLocationTarget(channel="telegram", adapter_slot=1, chat_id="395935293"),
        instance_name="Depressionsbot",
        now=created_at,
    )
    sends = 0

    def sender(_route, _action, _item):
        nonlocal sends
        sends += 1

    results = asyncio.run(
        dispatch_due_crisis_location_items(
            store,
            account_id,
            senders={"telegram": sender},
            now=created_at + timedelta(minutes=16),
        )
    )

    assert sends == 0
    assert results[0].status == "expired"
    stored = store.read_crisis_location_outbox(account_id)[0]
    assert stored["status"] == "expired"
    assert "location" not in stored
    assert store.read_crisis_location_dispatch_results(account_id)[0]["status"] == "expired"
