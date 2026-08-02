from __future__ import annotations

from TeeBotus.decisions import IntentDecision, MessageDecision, decide_message


def test_message_decision_uses_one_typed_runner_call() -> None:
    calls = []

    def runner(prompt, schema):
        calls.append((prompt, schema))
        return {
            "intent": {
                "intent": "bibliothekar_query",
                "destination": "bibliothekar",
                "extracted_entities": {"query": "Kapitel 4"},
                "confidence": 0.94,
            },
            "bibliothekar": {
                "should_search": True,
                "query": "Kapitel 4",
                "confidence": 0.94,
            },
            "memory": {
                "should_store": False,
                "memory_type": "none",
                "sensitivity": "low",
                "confidence": 0.9,
            },
        }

    decision = decide_message("Suche in meinen Quellen nach Kapitel 4", model_runner=runner)

    assert calls and calls[0][1] is MessageDecision
    assert len(calls) == 1
    assert decision.intent.destination == "bibliothekar"
    assert decision.bibliothekar is not None
    assert decision.bibliothekar.query == "Kapitel 4"
    assert decision.memory is not None


def test_message_decision_rejects_model_selected_account_route() -> None:
    decision = decide_message(
        "Natuerliche Nachricht",
        model_runner=lambda _prompt, _schema: {
            "intent": {"intent": "login", "confidence": 0.99},
        },
    )

    assert decision.intent == IntentDecision(
        intent="unknown",
        confidence=0.99,
        reason_short="Model requested protected account route",
        source="fallback",
    )


def test_message_decision_runner_failure_keeps_classic_route_fallback() -> None:
    def failing_runner(_prompt, _schema):
        raise RuntimeError("classifier unavailable")

    decision = decide_message("transkribiere dieses Video", model_runner=failing_runner)

    assert decision.intent.intent == "youtube_transcript"
    assert decision.intent.source == "classic"
    assert decision.bibliothekar is None
    assert decision.memory is None


def test_message_decision_revalidates_facets_after_low_confidence_intent_downgrade() -> None:
    decision = decide_message(
        "Kannst du mich spaeter anstupsen?",
        model_runner=lambda _prompt, _schema: {
            "intent": {"intent": "reminder", "confidence": 0.69},
            "reminder": {
                "should_create": True,
                "text": "Termin",
                "datetime_iso": "2030-01-01T09:00:00+01:00",
                "confidence": 0.99,
            },
        },
    )

    assert decision.intent.destination == "none"
    assert decision.reminder is None


def test_message_decision_discards_reminder_action_for_another_destination() -> None:
    decision = MessageDecision.model_validate(
        {
            "intent": {"intent": "chat", "confidence": 0.97},
            "reminder": {
                "should_create": True,
                "text": "Termin",
                "datetime_iso": "2030-01-01T09:00:00+01:00",
                "confidence": 0.95,
            },
            "bibliothekar": {
                "should_search": True,
                "query": "Termin",
                "confidence": 0.95,
            },
        }
    )

    assert decision.intent.destination == "chat"
    assert decision.reminder is None
    assert decision.bibliothekar is not None


def test_message_decision_discards_reminder_action_when_clarification_is_required() -> None:
    decision = MessageDecision.model_validate(
        {
            "intent": {
                "intent": "reminder",
                "requires_clarification": True,
                "confidence": 0.97,
            },
            "reminder": {
                "should_create": True,
                "text": "Termin",
                "datetime_iso": "2030-01-01T09:00:00+01:00",
                "confidence": 0.95,
            },
        }
    )

    assert decision.intent.destination == "reminder_service"
    assert decision.reminder is None


def test_message_decision_carries_youtube_options_for_youtube_destination() -> None:
    decision = MessageDecision.model_validate(
        {
            "intent": {"intent": "youtube_transcript", "confidence": 0.97},
            "youtube_options": {
                "live_output": False,
                "send_to_llm": True,
                "confidence": 0.93,
            },
        }
    )

    assert decision.youtube_options is not None
    assert decision.youtube_options.live_output is False
    assert decision.youtube_options.send_to_llm is True


def test_message_decision_carries_readonly_tool_for_tool_destination() -> None:
    decision = MessageDecision.model_validate(
        {
            "intent": {"intent": "tool_request", "confidence": 0.97},
            "tool": {"name": "memory.search", "query": "mein Lernplan", "confidence": 0.93},
        }
    )

    assert decision.tool is not None
    assert decision.tool.name == "memory.search"
    assert decision.tool.query == "mein Lernplan"


def test_message_decision_discards_tool_for_another_destination() -> None:
    decision = MessageDecision.model_validate(
        {
            "intent": {"intent": "chat", "confidence": 0.97},
            "tool": {"name": "memory.search", "query": "mein Lernplan", "confidence": 0.93},
        }
    )

    assert decision.tool is None
