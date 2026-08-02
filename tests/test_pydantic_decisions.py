from __future__ import annotations

import json
import sys
import types

import pytest
from pydantic import ValidationError

from TeeBotus.decisions import (
    BibliothekarQueryDecision,
    IntentDecision,
    MemoryCandidate,
    ProactiveToolCallDecision,
    ReminderDecision,
    YouTubeOptionsDecision,
    build_pydantic_ai_model_runner,
    build_router_pydantic_ai_model_runner,
    decide_bibliothekar_query,
    decide_intent,
    decide_residence,
    parse_bibliothekar_query_decision,
    parse_memory_candidate,
    parse_reminder_decision,
    pydantic_ai_available,
)
from TeeBotus.decisions.pydantic_agent import PydanticAIUnavailableError
from TeeBotus.ai_structures import pydantic_ai_adapter
from TeeBotus.core.status import _api_budget_label_for_runner, _structured_decision_status_label
from TeeBotus.llm.hf_pool.errors import HFPoolUnavailable
from TeeBotus.llm.hf_pool.state import HFPoolRuntimeState, SQLiteHFPoolRuntimeStateStore
from TeeBotus.llm.profiles import LLMProfile


def test_intent_decision_validates_confidence_range() -> None:
    with pytest.raises(ValidationError):
        IntentDecision(intent="chat", confidence=1.5, reason_short="bad")


def test_classic_slash_commands_are_not_sent_to_model_runner() -> None:
    def fail_model_runner(_prompt, _schema):
        raise AssertionError("model runner must not be called for slash commands")

    decision = decide_intent("/youtube_transcript https://youtu.be/abc123", model_runner=fail_model_runner)

    assert decision.intent == "youtube_transcript"
    assert decision.confidence == 1.0
    assert decision.source == "classic"


def test_empty_intent_does_not_call_model_runner() -> None:
    def fail_model_runner(_prompt, _schema):
        raise AssertionError("model runner must not be called for empty input")

    decision = decide_intent("  \n", model_runner=fail_model_runner)

    assert decision.intent == "unknown"
    assert decision.destination == "none"
    assert decision.source == "fallback"


def test_intent_model_prompt_is_bounded_and_keeps_message_edges() -> None:
    prompts = []

    def model_runner(prompt, _schema):
        prompts.append(prompt)
        return {"intent": "chat", "confidence": 0.9}

    decide_intent(f"START-ROUTE {'x' * 20_000} END-ROUTE", model_runner=model_runner)

    assert len(prompts) == 1
    assert len(prompts[0]) < 10_000
    assert "START-ROUTE" in prompts[0]
    assert "END-ROUTE" in prompts[0]


def test_intent_runner_failure_uses_classic_semantic_fallback() -> None:
    def failing_runner(_prompt, _schema):
        raise RuntimeError("local classifier unavailable")

    decision = decide_intent("Erinnere mich morgen um 9 an den Zahnarzt", model_runner=failing_runner)

    assert decision.intent == "reminder"
    assert decision.source == "classic"


def test_classic_registration_and_reminder_intents_are_detected_before_model() -> None:
    assert decide_intent("/login").intent == "login"
    reminder = decide_intent("Erinnere mich morgen um 9 an den Zahnarzt")

    assert reminder.intent == "reminder"
    assert reminder.source == "classic"


def test_natural_language_intent_prefers_typed_model_decision_over_classic_fallback() -> None:
    calls = []

    def model_runner(prompt, schema):
        calls.append((prompt, schema))
        return {"intent": "chat", "confidence": 0.91, "reason_short": "discusses reminders without requesting one"}

    decision = decide_intent("Erinnere mich morgen um 9 an den Zahnarzt", model_runner=model_runner)

    assert decision.intent == "chat"
    assert decision.source == "model"
    assert calls and calls[0][1] is IntentDecision


def test_unclear_natural_language_can_use_fake_model_runner() -> None:
    calls = []

    def fake_model_runner(prompt, schema):
        calls.append((prompt, schema))
        return {"intent": "bibliothekar_query", "confidence": 0.82, "reason_short": "asks about library", "source": "model"}

    decision = decide_intent("Was sagt mein Buch dazu?", model_runner=fake_model_runner)

    assert decision == IntentDecision(
        intent="bibliothekar_query",
        confidence=0.82,
        reason_short="asks about library",
        source="model",
    )
    assert calls and calls[0][1] is IntentDecision


def test_invalid_model_payload_falls_back_to_unknown() -> None:
    decision = decide_intent("irgendwas diffuses", model_runner=lambda _prompt, _schema: {"intent": "bad", "confidence": 2})

    assert decision.intent == "unknown"
    assert decision.source == "fallback"


def test_low_confidence_model_intent_falls_back_to_unknown() -> None:
    decision = decide_intent(
        "vielleicht soll das irgendwas ausloesen",
        model_runner=lambda _prompt, _schema: {
            "intent": "reminder",
            "confidence": 0.42,
            "reason_short": "too uncertain",
            "source": "model",
        },
    )

    assert decision.intent == "unknown"
    assert decision.confidence == 0.42
    assert decision.source == "fallback"


def test_model_can_route_program_history_as_typed_intent() -> None:
    decision = decide_intent(
        "Welche Commits gab es?",
        model_runner=lambda _prompt, _schema: {
            "intent": "program_history",
            "confidence": 0.94,
            "reason_short": "asks for TeeBotus history",
            "source": "model",
        },
    )

    assert decision.intent == "program_history"
    assert decision.source == "model"


def test_model_cannot_route_into_account_security_flows() -> None:
    for protected_intent in ("account", "register", "login", "memory_reset"):
        decision = decide_intent(
            "Natuerliche Nachricht",
            model_runner=lambda _prompt, _schema, intent=protected_intent: {
                "intent": intent,
                "confidence": 0.99,
                "reason_short": "attempted protected route",
            },
        )

        assert decision.intent == "unknown"
        assert decision.destination == "none"
        assert decision.source == "fallback"


def test_model_intent_keeps_only_entities_grounded_in_user_text() -> None:
    decision = decide_intent(
        "Bitte suche im Handbuch nach Kapitel 4",
        model_runner=lambda _prompt, _schema: {
            "intent": "bibliothekar_query",
            "destination": "bibliothekar",
            "extracted_entities": {
                "source": "Handbuch",
                "section": "Kapitel 4",
                "invented": "Kapitel 99",
            },
            "confidence": 0.94,
        },
    )

    assert decision.extracted_entities == {"source": "Handbuch", "section": "Kapitel 4"}


def test_model_decision_source_is_orchestrator_provenance() -> None:
    def runner(_prompt, schema):
        if schema is IntentDecision:
            return {"intent": "chat", "confidence": 0.9, "reason_short": "ok", "source": "fallback"}
        if schema is BibliothekarQueryDecision:
            return {"should_search": True, "query": "Schlaf", "confidence": 0.9, "reason_short": "ok", "source": "classic"}
        return {"kind": "primary", "city": "Berlin", "confidence": 0.9, "reason_short": "ok", "source": "fallback"}

    assert decide_intent("Erzähl mir etwas", model_runner=runner).source == "model"
    assert decide_bibliothekar_query("Kannst du das einordnen?", model_runner=runner).source == "model"
    assert decide_residence("Ich wohne in Berlin", model_runner=runner).source == "model"


def test_bibliothekar_query_decision_classic_and_model_runner_paths() -> None:
    classic = decide_bibliothekar_query("Was sagt das Buch dazu?")
    assert classic.should_search is True
    assert classic.source == "classic"

    calls = []

    def fake_model_runner(prompt, schema):
        calls.append((prompt, schema))
        return {"should_search": False, "query": "", "confidence": 0.91, "reason_short": "smalltalk", "source": "model"}

    decision = decide_bibliothekar_query("Wie geht es dir?", model_runner=fake_model_runner)

    assert decision == BibliothekarQueryDecision(should_search=False, query="", confidence=0.91, reason_short="smalltalk", source="model")
    assert calls and calls[0][1] is BibliothekarQueryDecision


def test_bibliothekar_single_source_word_is_left_to_model() -> None:
    calls = []

    def fake_model_runner(prompt, schema):
        calls.append((prompt, schema))
        return {"should_search": False, "query": "", "confidence": 0.93, "reason_short": "metaphor", "source": "model"}

    decision = decide_bibliothekar_query("Ich bin eine Quelle der Ruhe.", model_runner=fake_model_runner)

    assert decision.should_search is False
    assert decision.source == "model"
    assert calls and calls[0][1] is BibliothekarQueryDecision


def test_bibliothekar_query_decision_ignores_low_confidence_model_search() -> None:
    decision = decide_bibliothekar_query(
        "Vielleicht gibt es irgendwo etwas dazu?",
        model_runner=lambda _prompt, _schema: {
            "should_search": True,
            "query": "unsichere Quelle",
            "confidence": 0.42,
            "reason_short": "too uncertain",
            "source": "model",
        },
    )

    assert decision == BibliothekarQueryDecision(
        should_search=False,
        query="",
        confidence=0.42,
        reason_short="Model bibliothekar decision below confidence threshold",
        source="model",
    )


def test_bibliothekar_query_decision_fails_closed_when_model_runner_is_unavailable() -> None:
    decision = decide_bibliothekar_query(
        "Vielleicht steht irgendwo etwas dazu?",
        model_runner=lambda _prompt, _schema: None,
    )

    assert decision == BibliothekarQueryDecision(
        should_search=False,
        query="",
        confidence=0.0,
        reason_short="Structured Bibliothekar decision unavailable; skipped search",
        source="fallback",
    )


def test_bibliothekar_query_decision_schema_accepts_json_payloads() -> None:
    decision = parse_bibliothekar_query_decision(
        '{"should_search": true, "query": "Schlafhygiene Depression", "confidence": 0.88, "reason_short": "library query", "source": "model"}'
    )

    assert decision == BibliothekarQueryDecision(
        should_search=True,
        query="Schlafhygiene Depression",
        confidence=0.88,
        reason_short="library query",
        source="model",
    )


def test_memory_candidate_schema_supports_safe_structured_storage_decisions() -> None:
    candidate = parse_memory_candidate(
        {
            "should_store": True,
            "memory_type": "preference",
            "text": " Mag abends kurze Antworten. ",
            "sensitivity": "low",
            "confidence": 0.91,
        }
    )

    assert candidate == MemoryCandidate(
        should_store=True,
        memory_type="preference",
        text="Mag abends kurze Antworten.",
        sensitivity="low",
        confidence=0.91,
    )


def test_memory_candidate_schema_requires_text_for_auto_store() -> None:
    with pytest.raises(ValidationError, match="text must be non-empty"):
        parse_memory_candidate(
            {
                "should_store": True,
                "memory_type": "preference",
                "text": "   ",
                "sensitivity": "low",
                "confidence": 0.91,
            }
        )

    skipped = parse_memory_candidate(
        {
            "should_store": False,
            "memory_type": "none",
            "text": "",
            "sensitivity": "low",
            "confidence": 0.91,
        }
    )

    assert skipped.should_store is False
    assert skipped.memory_type == "none"


def test_memory_candidate_schema_accepts_plan2_clinical_memory_kinds() -> None:
    candidate = parse_memory_candidate(
        {
            "should_store": True,
            "memory_type": "therapy-goal",
            "text": "Morgens einen kurzen Spaziergang als Therapieaufgabe testen.",
            "sensitivity": "medium",
            "confidence": 0.89,
        }
    )

    assert candidate.memory_type == "therapy_goal"

    with pytest.raises(ValidationError, match="unsupported memory_type"):
        parse_memory_candidate(
            {
                "should_store": True,
                "memory_type": "random_private_blob",
                "text": "Soll nicht akzeptiert werden.",
                "sensitivity": "low",
                "confidence": 0.9,
            }
        )


def test_reminder_decision_schema_accepts_json_payloads() -> None:
    reminder = parse_reminder_decision(
        '{"should_create": true, "text": "Termin", "datetime_iso": "2026-06-16T09:00:00+00:00", "recurrence": null, "confidence": 0.88}'
    )

    assert reminder == ReminderDecision(
        should_create=True,
        text="Termin",
        datetime_iso="2026-06-16T09:00:00+00:00",
        recurrence=None,
        confidence=0.88,
    )


def test_reminder_decision_schema_rejects_invalid_datetime_iso() -> None:
    with pytest.raises(ValidationError, match="datetime_iso must be ISO-8601 parseable"):
        parse_reminder_decision(
            {
                "should_create": True,
                "text": "Termin",
                "datetime_iso": "morgen um acht",
                "recurrence": None,
                "confidence": 0.91,
            }
        )


def test_reminder_decision_schema_requires_text_but_allows_follow_up_for_missing_time() -> None:
    with pytest.raises(ValidationError, match="text must be non-empty"):
        parse_reminder_decision(
            {
                "should_create": True,
                "text": "   ",
                "datetime_iso": "2026-06-16T09:00:00+00:00",
                "recurrence": None,
                "confidence": 0.91,
            }
        )

    follow_up = parse_reminder_decision(
        {
            "should_create": True,
            "text": "Termin",
            "datetime_iso": None,
            "recurrence": None,
            "confidence": 0.91,
        }
    )

    assert follow_up.should_create is True
    assert follow_up.datetime_iso is None
    assert follow_up.recurrence is None

    skipped = parse_reminder_decision(
        {
            "should_create": False,
            "text": "",
            "datetime_iso": None,
            "recurrence": None,
            "confidence": 0.42,
        }
    )

    assert skipped.should_create is False


def test_youtube_options_decision_schema_accepts_confidence() -> None:
    decision = YouTubeOptionsDecision.model_validate(
        {
            "live_output": False,
            "send_to_llm": True,
            "confidence": 0.88,
            "reason_short": " explicit local transcript options ",
        }
    )

    assert decision.live_output is False
    assert decision.send_to_llm is True
    assert decision.confidence == 0.88
    assert decision.reason_short == "explicit local transcript options"


def test_proactive_tool_call_decision_validates_known_tool_arguments() -> None:
    call = ProactiveToolCallDecision.model_validate(
        {
            "name": " proactive_queue_message ",
            "call_id": " call_1 ",
            "arguments": {
                "category": "reminder",
                "intent": "follow_up",
                "message_text": "Magst du kurz berichten?",
                "reason_memory_ids": ["mem_goal"],
            },
        }
    )

    assert call.name == "proactive_queue_message"
    assert call.call_id == "call_1"
    assert call.arguments["reason_memory_ids"] == ["mem_goal"]


def test_proactive_tool_call_decision_rejects_missing_or_extra_known_tool_arguments() -> None:
    with pytest.raises(ValidationError, match="missing required arguments"):
        ProactiveToolCallDecision.model_validate(
            {
                "name": "proactive_queue_message",
                "arguments": {"category": "reminder", "intent": "follow_up", "message_text": "Hallo"},
            }
        )

    with pytest.raises(ValidationError, match="unsupported arguments"):
        ProactiveToolCallDecision.model_validate(
            {
                "name": "proactive_create_memory",
                "arguments": {"kind": "reflection", "text": "Plan", "send_now": True},
            }
        )


def test_proactive_tool_call_decision_rejects_empty_required_arguments() -> None:
    with pytest.raises(ValidationError, match="empty required arguments"):
        ProactiveToolCallDecision.model_validate(
            {
                "name": "proactive_create_memory",
                "arguments": {"kind": "reflection", "text": "   "},
            }
        )

    with pytest.raises(ValidationError, match="empty required arguments"):
        ProactiveToolCallDecision.model_validate(
            {
                "name": "proactive_queue_message",
                "arguments": {
                    "category": "reminder",
                    "intent": "follow_up",
                    "message_text": "Hallo",
                    "reason_memory_ids": [],
                },
            }
        )

    with pytest.raises(ValidationError, match="empty required arguments"):
        ProactiveToolCallDecision.model_validate(
            {
                "name": "proactive_snooze_item",
                "arguments": {"item_id": "pro_1", "due_at": ""},
            }
        )


def test_pydantic_ai_adapter_reports_missing_optional_extra(monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "pydantic_ai", None)

    assert pydantic_ai_available() is False
    with pytest.raises(PydanticAIUnavailableError, match="pydantic-ai is not installed"):
        build_pydantic_ai_model_runner("openai:gpt-test")


def test_pydantic_ai_adapter_builds_model_runner_with_structured_output(monkeypatch) -> None:
    calls: list[dict[str, object]] = []

    class FakeRunResult:
        def __init__(self, output: object) -> None:
            self.output = output

    class FakeAgent:
        def __init__(self, model: str, **kwargs: object) -> None:
            calls.append({"model": model, **kwargs})
            self.output_type = kwargs["output_type"]

        def run_sync(self, prompt: str) -> FakeRunResult:
            assert "Bibliothekar" in prompt
            return FakeRunResult(
                self.output_type(
                    should_search=True,
                    query="Schlaf und Tagesstruktur",
                    confidence=0.87,
                    reason_short="structured fake",
                    source="model",
                )
            )

    monkeypatch.setitem(sys.modules, "pydantic_ai", types.SimpleNamespace(Agent=FakeAgent))

    runner = build_pydantic_ai_model_runner("openai:gpt-test", system_prompt="Nur JSON.")
    decision = decide_bibliothekar_query("Bibliothekar: Was sagt das Buch?", model_runner=runner)

    assert decision == BibliothekarQueryDecision(
        should_search=True,
        query="Bibliothekar: Was sagt das Buch?",
        confidence=0.9,
        reason_short="Explicit library/source wording",
        source="classic",
    )
    model_decision = runner("Bibliothekar Frage", BibliothekarQueryDecision)
    assert model_decision == BibliothekarQueryDecision(
        should_search=True,
        query="Schlaf und Tagesstruktur",
        confidence=0.87,
        reason_short="structured fake",
        source="model",
    )
    assert calls == [{"model": "openai:gpt-test", "output_type": BibliothekarQueryDecision, "system_prompt": "Nur JSON."}]


def test_pydantic_ai_router_runner_uses_teebotus_structured_decision_route() -> None:
    calls: list[dict[str, object]] = []
    route_calls: list[dict[str, object]] = []

    class FakeRunResult:
        def __init__(self, output: object) -> None:
            self.output = output

    class FakeAgent:
        def __init__(self, model: str, **kwargs: object) -> None:
            calls.append({"model": model, **kwargs})
            self.output_type = kwargs["output_type"]

        def run_sync(self, prompt: str) -> FakeRunResult:
            return FakeRunResult(
                self.output_type(
                    should_search=True,
                    query=prompt,
                    confidence=0.88,
                    reason_short="router fake",
                    source="model",
                )
            )

    def route_selector(purpose: str, *, allow_remote_fallback: bool):
        route_calls.append({"purpose": purpose, "allow_remote_fallback": allow_remote_fallback})
        return types.SimpleNamespace(
            purpose=purpose,
            provider="hf_pool",
            model="pool:default#structured_decision",
        )

    runner = build_router_pydantic_ai_model_runner(
        "structured_decision",
        allow_remote_fallback=True,
        system_prompt="Nur strukturiert.",
        agent_factory=FakeAgent,
        route_selector=route_selector,
    )
    decision = runner("Therapie Schlaf", BibliothekarQueryDecision)

    assert decision.query == "Therapie Schlaf"
    assert getattr(runner, "model_name") == "pool:default#structured_decision"
    assert getattr(runner, "llm_provider") == "hf_pool"
    assert getattr(runner, "llm_purpose") == "structured_decision"
    assert route_calls == [{"purpose": "structured_decision", "allow_remote_fallback": True}]
    assert calls == [
        {
            "model": "pool:default#structured_decision",
            "output_type": BibliothekarQueryDecision,
            "system_prompt": "Nur strukturiert.",
            "retries": {"output": 2},
        }
    ]


def test_pydantic_ai_adapter_resolves_hf_pool_selector_to_openai_compatible_model(tmp_path) -> None:
    config_path = tmp_path / "hf_pool.json"
    config_path.write_text(
        json.dumps(
            {
                "pools": {
                    "default": {
                        "enabled": True,
                        "targets": [
                            {
                                "name": "qwen_structured_test",
                                "kind": "hf_router_chat",
                                "base_url": "https://router.huggingface.co/v1/chat/completions",
                                "api_key_env": "HF_TOKEN_TEST",
                                "model": "Qwen/Qwen3-4B-Instruct-2507",
                                "weight": 5,
                                "purposes": ["structured_decision"],
                                "enabled": True,
                                "required": {"supports_structured_output": True},
                            }
                        ],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    runner = build_pydantic_ai_model_runner(
        "pool:default#structured_decision",
        hf_pool_config_path=config_path,
        env={"HF_TOKEN_TEST": "hf_fake_test_token"},
    )

    assert getattr(runner, "model_name") == "pool:default#structured_decision"
    assert getattr(runner, "pydantic_ai_model_name") == "huggingface/Qwen/Qwen3-4B-Instruct-2507"
    assert getattr(runner, "pydantic_ai_provider") == "litellm"
    assert getattr(runner, "litellm_provider") == "huggingface"
    assert getattr(runner, "hf_pool_name") == "default"
    assert getattr(runner, "hf_pool_target") == "qwen_structured_test"
    assert getattr(runner, "hf_pool_request_model") == "Qwen/Qwen3-4B-Instruct-2507"
    assert getattr(runner, "hf_pool_base_url") == "https://router.huggingface.co/v1"
    assert getattr(runner, "hf_pool_state_loaded") is False


def test_pydantic_ai_adapter_uses_persistent_hf_pool_cooldown_state(tmp_path) -> None:
    config_path = tmp_path / "hf_pool.json"
    config_path.write_text(
        json.dumps(
            {
                "pools": {
                    "default": {
                        "enabled": True,
                        "targets": [
                            {
                                "name": "high_structured",
                                "kind": "hf_router_chat",
                                "base_url": "https://router.huggingface.co/v1",
                                "api_key_env": "HF_TOKEN_TEST",
                                "model": "high-model",
                                "weight": 10,
                                "purposes": ["structured_decision"],
                                "enabled": True,
                            },
                            {
                                "name": "low_structured",
                                "kind": "hf_router_chat",
                                "base_url": "https://router.huggingface.co/v1",
                                "api_key_env": "HF_TOKEN_TEST",
                                "model": "low-model",
                                "weight": 1,
                                "purposes": ["structured_decision"],
                                "enabled": True,
                            },
                        ],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    state_db = tmp_path / "hf_pool_state.sqlite3"
    SQLiteHFPoolRuntimeStateStore(state_db).save(
        HFPoolRuntimeState(cooldowns={"default/high_structured": "2999-01-01T00:00:00+00:00"})
    )

    runner = build_pydantic_ai_model_runner(
        "pool:default#structured_decision",
        hf_pool_config_path=config_path,
        env={"HF_TOKEN_TEST": "hf_fake_test_token", "TEEBOTUS_HF_POOL_STATE_DB": str(state_db)},
    )

    assert getattr(runner, "hf_pool_target") == "low_structured"
    assert getattr(runner, "pydantic_ai_model_name") == "huggingface/low-model"
    assert getattr(runner, "pydantic_ai_provider") == "litellm"
    assert getattr(runner, "litellm_provider") == "huggingface"
    assert getattr(runner, "hf_pool_state_loaded") is True


def test_pydantic_ai_adapter_resolves_ollama_selector_to_local_model() -> None:
    runner = build_pydantic_ai_model_runner(
        "ollama_chat/llama3.1:8b",
        base_url="http://127.0.0.1:11434",
    )

    assert getattr(runner, "model_name") == "ollama_chat/llama3.1:8b"
    assert getattr(runner, "pydantic_ai_model_name") == "ollama/llama3.1:8b"
    assert getattr(runner, "pydantic_ai_provider") == "litellm"
    assert getattr(runner, "litellm_provider") == "ollama"
    assert getattr(runner, "pydantic_ai_base_url") == "http://127.0.0.1:11434"


def test_pydantic_ai_ollama_offload_accepts_provider_alias(monkeypatch) -> None:
    monkeypatch.setattr(
        pydantic_ai_adapter,
        "load_llm_profiles",
        lambda: {
            "hf_alias": LLMProfile(
                name="hf_alias",
                provider="hugging_face",
                model="Qwen/Qwen2.5-7B-Instruct",
                api_key_env="HF_TOKEN_TEST",
            )
        },
    )

    runner = build_pydantic_ai_model_runner(
        "ollama_chat/llama3.1:8b",
        env={
            "TEEBOTUS_LLM_OFFLOAD_LOCAL_OLLAMA": "1",
            "TEEBOTUS_LLM_OFFLOAD_LOCAL_OLLAMA_PROFILE": "hf_alias",
            "HF_TOKEN_TEST": "hf_fake_test_token",
        },
    )

    assert getattr(runner, "pydantic_ai_offload_profile") == "hf_alias"
    assert getattr(runner, "pydantic_ai_model_name") == "huggingface/Qwen/Qwen2.5-7B-Instruct"
    assert getattr(runner, "litellm_provider") == "huggingface"


def test_pydantic_ai_litellm_structured_runner_validates_json(monkeypatch) -> None:
    calls: list[dict[str, object]] = []

    def completion(**kwargs):
        calls.append(kwargs)
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "should_search": True,
                                "query": "Therapie Schlaf",
                                "confidence": 0.91,
                                "reason_short": "structured via litellm",
                                "source": "model",
                            }
                        )
                    }
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }

    monkeypatch.setitem(sys.modules, "litellm", types.SimpleNamespace(completion=completion))
    runner = build_pydantic_ai_model_runner(
        "ollama_chat/llama3.1:8b",
        base_url="http://127.0.0.1:11434",
        system_prompt="Nur JSON.",
    )

    decision = runner("Therapie Schlaf", BibliothekarQueryDecision)

    assert decision.query == "Therapie Schlaf"
    assert decision.should_search is True
    assert calls[0]["model"] == "ollama/llama3.1:8b"
    assert calls[0]["api_base"] == "http://127.0.0.1:11434"
    assert "Return only valid JSON" in calls[0]["messages"][0]["content"]


def test_pydantic_ai_router_runner_uses_local_fallback_when_hf_pool_unavailable(tmp_path) -> None:
    config_path = tmp_path / "hf_pool.json"
    config_path.write_text(
        json.dumps({"pools": {"default": {"enabled": False, "targets": []}}}),
        encoding="utf-8",
    )
    route_calls: list[dict[str, object]] = []

    def route_selector(purpose: str, *, allow_remote_fallback: bool):
        route_calls.append({"purpose": purpose, "allow_remote_fallback": allow_remote_fallback})
        return types.SimpleNamespace(
            purpose=purpose,
            provider="hf_pool",
            model="pool:default#structured_decision",
            base_url="",
            fallback_profile_name="local_ollama",
            fallback_model="ollama_chat/llama3.1:8b",
            fallback_base_url="http://127.0.0.1:11434",
        )

    runner = build_router_pydantic_ai_model_runner(
        "structured_decision",
        route_selector=route_selector,
        hf_pool_config_path=config_path,
        env={},
    )

    assert getattr(runner, "model_name") == "pool:default#structured_decision"
    assert getattr(runner, "pydantic_ai_model_name") == "ollama/llama3.1:8b"
    assert getattr(runner, "pydantic_ai_provider") == "litellm"
    assert getattr(runner, "litellm_provider") == "ollama"
    assert getattr(runner, "pydantic_ai_base_url") == "http://127.0.0.1:11434"
    assert getattr(runner, "llm_provider") == "hf_pool"
    assert getattr(runner, "llm_fallback_used") is True
    assert getattr(runner, "llm_fallback_profile") == "local_ollama"
    assert getattr(runner, "llm_fallback_model") == "ollama_chat/llama3.1:8b"
    assert "disabled" in getattr(runner, "llm_primary_error")
    assert route_calls == [{"purpose": "structured_decision", "allow_remote_fallback": False}]


def test_structured_decision_status_shows_effective_fallback_backend() -> None:
    runner = types.SimpleNamespace(
        llm_fallback_used=True,
        llm_provider="hf_pool",
        model_name="pool:default#structured_decision",
        pydantic_ai_provider="litellm",
        pydantic_ai_model_name="ollama/llama3.1:8b",
        llm_fallback_model="ollama_chat/llama3.1:8b",
    )

    label = _structured_decision_status_label(runner)

    assert label == (
        "aktiv - litellm / ollama/llama3.1:8b "
        "(Fallback aktiv; Primaerroute: hf_pool / pool:default#structured_decision)"
    )
    budget = _api_budget_label_for_runner(runner, env={})
    assert "litellm / ollama/llama3.1:8b" in budget
    assert "Kosten/Limits: lokal" in budget
    assert "hf_pool" not in budget
    assert "Pool-Target" not in budget


def test_structured_decision_budget_uses_fallback_key_and_service_tier() -> None:
    runner = types.SimpleNamespace(
        llm_fallback_used=True,
        llm_provider="hf_pool",
        model_name="pool:default#structured_decision",
        pydantic_ai_provider="litellm",
        pydantic_ai_model_name="openai/gpt-5.5",
        llm_route=types.SimpleNamespace(
            fallback_api_key_env="OPENAI_API_KEY_FALLBACK",
            fallback_service_tier="flex",
        ),
    )

    budget = _api_budget_label_for_runner(runner, env={"OPENAI_API_KEY_FALLBACK": "fallback-key"})

    assert "litellm / openai/gpt-5.5" in budget
    assert "Key: OPENAI_API_KEY_FALLBACK gesetzt" in budget
    assert "service_tier=flex" in budget
    assert "hf_pool" not in budget


def test_pydantic_ai_adapter_reports_hf_pool_missing_key_before_live_call(tmp_path) -> None:
    config_path = tmp_path / "hf_pool.json"
    config_path.write_text(
        json.dumps(
            {
                "pools": {
                    "default": {
                        "enabled": True,
                        "targets": [
                            {
                                "name": "qwen_structured_test",
                                "api_key_env": "HF_TOKEN_TEST",
                                "model": "Qwen/Qwen3-4B-Instruct-2507",
                                "purposes": ["structured_decision"],
                                "enabled": True,
                            }
                        ],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(HFPoolUnavailable, match="configured API key"):
        build_pydantic_ai_model_runner(
            "pool:default#structured_decision",
            hf_pool_config_path=config_path,
            env={},
        )
