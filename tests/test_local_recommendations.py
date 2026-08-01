from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from TeeBotus.instructions import BotInstructions
from TeeBotus.decisions.proactive import parse_proactive_tool_call_decision
from TeeBotus.runtime.accounts import ACCOUNT_MEMORY_KEY_PURPOSE, AccountStore, StaticSecretProvider, telegram_identity_key
from TeeBotus.runtime.engine import TeeBotusEngine
from TeeBotus.runtime.events import IncomingEvent
from TeeBotus.runtime.local_recommendations import (
    massage_interest_context,
    massage_interest_prompt_eligibility,
    record_massage_interest,
)
from TeeBotus.runtime.proactive_agent import (
    _proactive_item_action,
    apply_proactive_agent_tool_calls,
    build_proactive_llm_planner_prompt,
    enable_proactive_agent,
    proactive_agent_tool_definitions,
    queue_proactive_message,
)
from TeeBotus.runtime.sqlite_memory import SQLiteAccountMemoryBackend, SQLiteMemoryConfig


NOW = datetime(2026, 8, 2, 10, tzinfo=timezone.utc)


def _store(tmp_path) -> tuple[AccountStore, str]:
    provider = StaticSecretProvider(b"x" * 32)
    store = AccountStore(tmp_path / "accounts", "Depressionsbot", provider)
    store._account_memory_backend = SQLiteAccountMemoryBackend(
        instance_name="Depressionsbot",
        provider=provider,
        purpose=ACCOUNT_MEMORY_KEY_PURPOSE,
        config=SQLiteMemoryConfig(path=tmp_path / "Account_Memory.sqlite3", fallback_path=None),
    )
    identity = telegram_identity_key(1)
    account_id = store.resolve_or_create_account(identity)
    store.update_identity_route(identity, channel="telegram", chat_id="123", chat_type="private", adapter_slot=1)
    return store, account_id


def _event(text: str, *, event_id: str = "telegram:1") -> IncomingEvent:
    return IncomingEvent(
        event_id=event_id,
        instance="Depressionsbot",
        channel="telegram",
        adapter_slot=1,
        identity_key=telegram_identity_key(1),
        chat_id="123",
        chat_type="private",
        sender_id="1",
        text=text,
        message_ref="1",
    )


def _set_city(store: AccountStore, account_id: str, city: str = "Berlin") -> None:
    store.write_agent_state(account_id, {"weather_context": {"city": city}})


def test_massage_interest_prompt_requires_stored_residence(tmp_path) -> None:
    store, account_id = _store(tmp_path)

    eligibility = massage_interest_prompt_eligibility(store, account_id, now=NOW)

    assert eligibility.allowed is False
    assert eligibility.reason == "missing_residence"


def test_massage_interest_context_reads_residence_without_mutating_weather_state(tmp_path) -> None:
    store, account_id = _store(tmp_path)
    state = {"weather_context": {"city": "Berlin", "summary": "existing"}}
    store.write_agent_state(account_id, state)

    context = massage_interest_context(store, account_id, now=NOW)

    assert context.city == "Berlin"
    assert context.interest == "unknown"
    assert store.read_agent_state(account_id) == state


def test_record_massage_interest_persists_state_and_structured_preference(tmp_path) -> None:
    store, account_id = _store(tmp_path)
    _set_city(store, account_id)

    result = record_massage_interest(
        store,
        account_id,
        choice="yes",
        source={
            "event_id": "telegram:1",
            "channel": "telegram",
            "adapter_slot": 1,
            "chat_id": "123",
            "sender_id": "1",
        },
        now=NOW,
    )

    assert result.interest == "yes"
    assert massage_interest_context(store, account_id, now=NOW).interest == "yes"
    entries = store.read_memory_entries(account_id)
    assert len(entries) == 1
    assert entries[0]["kind"] == "preference"
    assert entries[0]["memory_type"] == "semantic"
    assert entries[0]["user_text"] == "User mag Massagen."
    assert entries[0]["provenance"]["feature"] == "local_recommendations"


def test_record_massage_interest_later_sets_bounded_cooldown_without_memory(tmp_path) -> None:
    store, account_id = _store(tmp_path)
    _set_city(store, account_id)

    result = record_massage_interest(store, account_id, choice="later", source={}, now=NOW)

    assert result.interest == "later"
    assert result.next_prompt_at == NOW + timedelta(days=30)
    assert massage_interest_prompt_eligibility(store, account_id, now=NOW + timedelta(days=29)).reason == "snoozed"
    assert massage_interest_prompt_eligibility(store, account_id, now=NOW + timedelta(days=31)).allowed is True
    assert store.read_memory_entries(account_id) == []


def test_engine_handles_exact_massage_interest_button_without_llm_call(tmp_path) -> None:
    store, account_id = _store(tmp_path)
    _set_city(store, account_id)
    schemas: list[str] = []
    engine = TeeBotusEngine(
        account_store=store,
        instructions=BotInstructions(),
        structured_decision_runner=lambda _prompt, schema: schemas.append(schema.__name__),
    )

    actions = engine.process(_event("/massage_interest_yes"))

    assert actions[0].text.startswith("Verstanden")
    assert massage_interest_context(store, account_id, now=NOW).interest == "yes"
    assert schemas == []


def test_record_massage_interest_repairs_invalid_nested_state(tmp_path) -> None:
    store, account_id = _store(tmp_path)
    store.write_agent_state(
        account_id,
        {
            "weather_context": {"city": "Berlin"},
            "local_recommendations": "invalid",
        },
    )

    result = record_massage_interest(store, account_id, choice="later", source={}, now=NOW)

    assert result.interest == "later"
    assert store.read_agent_state(account_id)["local_recommendations"]["massage"]["interest"] == "later"


def test_record_massage_interest_rolls_back_state_and_memory_on_final_write_failure(tmp_path, monkeypatch) -> None:
    store, account_id = _store(tmp_path)
    _set_city(store, account_id)
    original_write = store.write_agent_state
    calls = 0

    def fail_final_write(write_account_id, state):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("final state write failed")
        return original_write(write_account_id, state)

    monkeypatch.setattr(store, "write_agent_state", fail_final_write)

    with pytest.raises(OSError, match="final state write failed"):
        record_massage_interest(store, account_id, choice="yes", source={}, now=NOW)

    assert store.read_agent_state(account_id) == {"weather_context": {"city": "Berlin"}}
    assert store.read_memory_entries(account_id) == []


def test_memory_reset_clears_local_recommendation_preference_state(tmp_path) -> None:
    store, account_id = _store(tmp_path)
    _set_city(store, account_id)
    record_massage_interest(store, account_id, choice="no", source={}, now=NOW)

    store.reset_structured_memory(account_id)

    state = store.read_agent_state(account_id)
    assert "local_recommendations" not in state
    assert massage_interest_context(store, account_id, now=NOW).interest == "unknown"


def test_proactive_tool_schema_exposes_only_allowlisted_interaction() -> None:
    queue_tool = next(tool for tool in proactive_agent_tool_definitions() if tool["name"] == "proactive_queue_message")

    interaction = queue_tool["parameters"]["properties"]["interaction"]

    assert interaction == {"type": "string", "enum": ["massage_interest"]}


def test_proactive_tool_decision_rejects_non_allowlisted_interaction() -> None:
    with pytest.raises(ValueError, match="unsupported proactive interaction"):
        parse_proactive_tool_call_decision(
            {
                "name": "proactive_queue_message",
                "arguments": {
                    "category": "tip",
                    "intent": "arbitrary",
                    "message_text": "Text",
                    "reason_memory_ids": ["mem_1"],
                    "interaction": "run_arbitrary_command",
                },
            }
        )


def test_massage_interest_interaction_is_queued_once_and_renders_buttons(tmp_path) -> None:
    store, account_id = _store(tmp_path)
    _set_city(store, account_id)
    enable_proactive_agent(store, account_id, categories=("tip",))

    queued = queue_proactive_message(
        store,
        account_id,
        category="tip",
        message_text="Magst du eigentlich Massagen?",
        intent="learn_massage_interest",
        reason_memory_ids=("mem_residence",),
        interaction="massage_interest",
        now=NOW,
    )
    duplicate = queue_proactive_message(
        store,
        account_id,
        category="tip",
        message_text="Noch einmal?",
        intent="learn_massage_interest",
        reason_memory_ids=("mem_residence",),
        interaction="massage_interest",
        now=NOW,
    )

    assert queued.allowed is True
    assert duplicate.allowed is False
    assert duplicate.reason == "interaction:prompt_already_exists"
    item = store.read_proactive_outbox(account_id)[0]
    assert item["interaction"] == "massage_interest"
    action = _proactive_item_action("123", item["message_text"], item)
    assert action is not None
    assert [button.text for button in action.buttons] == [
        "/massage_interest_yes",
        "/massage_interest_no",
        "/massage_interest_later",
    ]


def test_massage_interest_interaction_rejects_unknown_name_and_missing_residence(tmp_path) -> None:
    store, account_id = _store(tmp_path)
    enable_proactive_agent(store, account_id, categories=("tip",))

    unknown = queue_proactive_message(
        store,
        account_id,
        category="tip",
        message_text="Frage",
        intent="unknown",
        interaction="arbitrary_command",
        now=NOW,
    )
    missing_city = queue_proactive_message(
        store,
        account_id,
        category="tip",
        message_text="Magst du Massagen?",
        intent="learn_massage_interest",
        interaction="massage_interest",
        now=NOW,
    )

    assert unknown.reason == "invalid_interaction"
    assert missing_city.reason == "interaction:missing_residence"
    assert store.read_proactive_outbox(account_id) == []


def test_proactive_planner_receives_bounded_local_recommendation_state(tmp_path) -> None:
    store, account_id = _store(tmp_path)
    _set_city(store, account_id, "Berlin")

    prompt = build_proactive_llm_planner_prompt(store, account_id)

    assert '"interaction":"massage_interest"' in prompt
    assert "Wohnort: Berlin" in prompt
    assert "Interesse: unknown" in prompt
    assert "Interaktion erlaubt: ja" in prompt


def test_tool_agent_can_queue_allowlisted_massage_interest_interaction(tmp_path) -> None:
    store, account_id = _store(tmp_path)
    _set_city(store, account_id, "Berlin")
    enable_proactive_agent(store, account_id, categories=("tip",))
    residence_id = store.append_structured_memory_entry(
        account_id,
        {
            "kind": "profile_fact",
            "memory_type": "semantic",
            "user_text": "User wohnt in Berlin.",
        },
    )

    result = apply_proactive_agent_tool_calls(
        store,
        account_id,
        [
            {
                "name": "proactive_queue_message",
                "arguments": {
                    "category": "tip",
                    "intent": "learn_massage_interest",
                    "message_text": "Magst du eigentlich Massagen?",
                    "reason_memory_ids": [residence_id],
                    "risk_gate": "none",
                    "interaction": "massage_interest",
                },
            }
        ],
        now=NOW,
    )

    assert result.errors == ()
    assert len(result.queued_item_ids) == 1
    assert store.read_proactive_outbox(account_id)[0]["interaction"] == "massage_interest"
