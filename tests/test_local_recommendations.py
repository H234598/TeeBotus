from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from TeeBotus.instructions import BotInstructions
from TeeBotus.decisions.proactive import parse_proactive_tool_call_decision
from TeeBotus.openai_client import OpenAICitation, OpenAIResponse
from TeeBotus.runtime.accounts import ACCOUNT_MEMORY_KEY_PURPOSE, AccountStore, StaticSecretProvider, telegram_identity_key
from TeeBotus.runtime.engine import TeeBotusEngine
from TeeBotus.runtime.events import IncomingEvent, IncomingLocation
from TeeBotus.runtime.local_recommendations import (
    massage_interest_context,
    massage_interest_prompt_eligibility,
    record_massage_interest,
    write_cached_salon_research,
)
from TeeBotus.runtime.local_recommendation_research import (
    OpenAISalonResearchProvider,
    SalonResearchCitation,
    SalonResearchResult,
    salon_research_markdown,
    validate_salon_research_payload,
)
from TeeBotus.runtime.local_recommendation_routing import MASSAGE_TRAVEL_FLOW, SalonTravelTimeError, TravelTimeEstimate
from TeeBotus.runtime.bibliothekar_service import BibliothekarService
from TeeBotus.runtime.proactive_agent import (
    _proactive_item_action,
    apply_proactive_agent_tool_calls,
    build_proactive_llm_planner_prompt,
    enable_proactive_agent,
    proactive_agent_tool_definitions,
    queue_proactive_message,
    should_run_proactive_model_planner,
)
from TeeBotus.runtime.sqlite_memory import SQLiteAccountMemoryBackend, SQLiteMemoryConfig
from TeeBotus.runtime.state import pending_flow_scope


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


def _event(
    text: str,
    *,
    event_id: str = "telegram:1",
    location: IncomingLocation | None = None,
    reply_to_text: str | None = None,
) -> IncomingEvent:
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
        location=location,
        reply_to_text=reply_to_text,
    )


def _pending_scope() -> str:
    return pending_flow_scope(
        channel="telegram",
        adapter_slot=1,
        chat_type="private",
        chat_id="123",
        identity_key=telegram_identity_key(1),
    )


def _set_city(store: AccountStore, account_id: str, city: str = "Berlin") -> None:
    store.write_agent_state(account_id, {"weather_context": {"city": city}})


def _salon_research(
    *,
    name: str = "Salon Ruhe",
    address: str = "Ruhestrasse 1, 10115 Berlin",
) -> SalonResearchResult:
    return validate_salon_research_payload(
        {
            "salons": [
                {
                    "name": name,
                    "city": "Berlin",
                    "address": address,
                    "phone": "+49 30 1234567",
                    "email": "termin@salon.example",
                    "quality_summary": "Aktuelle Bewertungen sind positiv.",
                    "contact_source_url": "https://salon.example/kontakt",
                    "quality_source_url": "https://reviews.example/salon",
                }
            ]
        },
        city="Berlin",
        citations=(
            SalonResearchCitation("https://salon.example/kontakt", "Kontakt"),
            SalonResearchCitation("https://reviews.example/salon", "Bewertungen"),
        ),
        provider="test",
        now=datetime.now(timezone.utc),
    )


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


def test_massage_interest_prompt_requires_proactive_tip_consent(tmp_path) -> None:
    store, account_id = _store(tmp_path)
    _set_city(store, account_id)

    disabled = massage_interest_prompt_eligibility(store, account_id, now=NOW)
    enable_proactive_agent(store, account_id, categories=("reminder",))
    missing_tip = massage_interest_prompt_eligibility(store, account_id, now=NOW)

    assert disabled.reason == "proactive_disabled"
    assert missing_tip.reason == "tip_not_consented"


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
    enable_proactive_agent(store, account_id, categories=("tip",))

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
    enable_proactive_agent(store, account_id, categories=("tip",))

    prompt = build_proactive_llm_planner_prompt(store, account_id)

    assert '"interaction":"massage_interest"' in prompt
    assert "Wohnort: Berlin" in prompt
    assert "Interesse: unknown" in prompt
    assert "Interaktion erlaubt: ja" in prompt


def test_eligible_local_interaction_wakes_idle_proactive_model_planner(tmp_path) -> None:
    store, account_id = _store(tmp_path)
    _set_city(store, account_id, "Berlin")
    enable_proactive_agent(store, account_id, categories=("tip",))

    allowed, reason = should_run_proactive_model_planner(store, account_id)

    assert allowed is True
    assert reason == "eligible_interaction:massage_interest"


def test_eligible_local_interaction_skips_full_memory_candidate_scan(tmp_path, monkeypatch) -> None:
    store, account_id = _store(tmp_path)
    _set_city(store, account_id, "Berlin")
    enable_proactive_agent(store, account_id, categories=("tip",))
    monkeypatch.setattr(
        store,
        "read_memory_entries",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("full memory scan")),
    )

    allowed, reason = should_run_proactive_model_planner(store, account_id)

    assert allowed is True
    assert reason == "eligible_interaction:massage_interest"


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


def test_salon_research_validation_requires_cited_contact_and_independent_quality_sources() -> None:
    citations = (
        SalonResearchCitation("https://salon.example/kontakt", "Salon Kontakt"),
        SalonResearchCitation("https://reviews.example/salon", "Unabhaengige Bewertung"),
    )
    payload = {
        "salons": [
            {
                "name": "Salon Ruhe",
                "city": "Berlin",
                "address": "Ruhestrasse 1, 10115 Berlin",
                "phone": "+49 30 1234567",
                "email": "termin@salon.example",
                "quality_summary": "Mehrere aktuelle Bewertungen loben die ruhige Behandlung.",
                "contact_source_url": "https://salon.example/kontakt",
                "quality_source_url": "https://reviews.example/salon",
            },
            {
                "name": "Unbelegt",
                "city": "Berlin",
                "address": "Irgendwo 2, Berlin",
                "phone": "+49 30 7654321",
                "email": "mail@unbelegt.example",
                "quality_summary": "Angeblich gut.",
                "contact_source_url": "https://unbelegt.example",
                "quality_source_url": "https://unbelegt.example",
            },
        ]
    }

    result = validate_salon_research_payload(payload, city="Berlin", citations=citations, provider="test", now=NOW)

    assert len(result.salons) == 1
    assert result.salons[0].name == "Salon Ruhe"
    assert result.salons[0].contact_source_url == citations[0].url
    assert result.salons[0].quality_source_url == citations[1].url


def test_salon_research_validation_rejects_www_alias_as_independent_source() -> None:
    contact_url = "https://salon.example/kontakt"
    quality_url = "https://www.salon.example/bewertungen"
    result = validate_salon_research_payload(
        {
            "salons": [
                {
                    "name": "Salon Ruhe",
                    "city": "Berlin",
                    "address": "Ruhestrasse 1, 10115 Berlin",
                    "phone": "+49 30 1234567",
                    "email": "termin@salon.example",
                    "quality_summary": "Der Salon bewertet seine eigene Behandlung.",
                    "contact_source_url": contact_url,
                    "quality_source_url": quality_url,
                }
            ]
        },
        city="Berlin",
        citations=(
            SalonResearchCitation(contact_url, "Kontakt"),
            SalonResearchCitation(quality_url, "Eigenbewertung"),
        ),
        provider="test",
        now=NOW,
    )

    assert result.salons == ()


def test_salon_research_validation_rejects_openstreetmap_as_quality_source() -> None:
    contact_url = "https://salon.example/kontakt"
    quality_url = "https://www.openstreetmap.org/node/123"
    result = validate_salon_research_payload(
        {
            "salons": [
                {
                    "name": "Salon Ruhe",
                    "city": "Berlin",
                    "address": "Ruhestrasse 1, 10115 Berlin",
                    "phone": "+49 30 1234567",
                    "email": "termin@salon.example",
                    "quality_summary": "Der Karteneintrag belegt nur den Standort.",
                    "contact_source_url": contact_url,
                    "quality_source_url": quality_url,
                }
            ]
        },
        city="Berlin",
        citations=(
            SalonResearchCitation(contact_url, "Kontakt"),
            SalonResearchCitation(quality_url, "Karteneintrag"),
        ),
        provider="test",
        now=NOW,
    )

    assert result.salons == ()


def test_openai_salon_provider_forces_user_triggered_web_search_without_conversation_state() -> None:
    class Client:
        def __init__(self) -> None:
            self.calls = []

        def create_reply(self, prompt, instructions, previous_response_id=None):
            self.calls.append((prompt, instructions, previous_response_id))
            return OpenAIResponse(
                text=(
                    '{"salons":[{"name":"Salon Ruhe","city":"Berlin",'
                    '"address":"Ruhestrasse 1, 10115 Berlin","phone":"+49 30 1234567",'
                    '"email":"termin@salon.example","quality_summary":"Aktuelle Bewertungen sind positiv.",'
                    '"contact_source_url":"https://salon.example/kontakt",'
                    '"quality_source_url":"https://reviews.example/salon"}]}'
                ),
                response_id="resp-research",
                service_tier=None,
                citations=(
                    OpenAICitation("https://salon.example/kontakt", "Kontakt"),
                    OpenAICitation("https://reviews.example/salon", "Bewertungen"),
                ),
            )

    client = Client()
    provider = OpenAISalonResearchProvider(client, BotInstructions(openai_web_search=False))

    result = provider.research("Berlin")

    assert len(result.salons) == 1
    assert client.calls[0][1].openai_web_search is True
    assert client.calls[0][1].openai_web_search_required is True
    assert client.calls[0][2] is None


def test_engine_uses_active_grounded_llm_for_opted_in_salon_research(tmp_path) -> None:
    store, account_id = _store(tmp_path)
    _set_city(store, account_id, "Berlin")
    record_massage_interest(store, account_id, choice="yes", source={}, now=NOW)

    class Response:
        text = (
            '{"salons":[{"name":"Salon Ruhe","city":"Berlin",'
            '"address":"Ruhestrasse 1, 10115 Berlin","phone":"+49 30 1234567",'
            '"email":"termin@salon.example","quality_summary":"Aktuelle Bewertungen sind positiv.",'
            '"contact_source_url":"https://salon.example/kontakt",'
            '"quality_source_url":"https://reviews.example/salon"}]}'
        )
        provider = "litellm_gemini_stateful"
        citations = (
            OpenAICitation("https://salon.example/kontakt", "Kontakt"),
            OpenAICitation("https://reviews.example/salon", "Bewertungen"),
        )

    class Client:
        def __init__(self) -> None:
            self.calls = []

        def create_grounded_reply(self, prompt, instructions):
            self.calls.append((prompt, instructions))
            return Response()

    client = Client()
    engine = TeeBotusEngine(
        account_store=store,
        instructions=BotInstructions(openai_web_search=True),
        llm_client=client,
    )

    result = engine.process(_event("/massage_salon_search", event_id="telegram:gemini-search"))

    assert len(client.calls) == 1
    assert "Salon Ruhe" in result[0].text
    assert "Gemini" not in result[0].text


def test_engine_offers_and_runs_salon_research_only_after_explicit_interest(tmp_path) -> None:
    store, account_id = _store(tmp_path)
    _set_city(store, account_id, "Berlin")

    class Provider:
        def __init__(self) -> None:
            self.cities = []

        def research(self, city):
            self.cities.append(city)
            return SalonResearchResult(
                city=city,
                provider="test",
                checked_at=datetime.now(timezone.utc),
                salons=(
                    validate_salon_research_payload(
                        {
                            "salons": [
                                {
                                    "name": "Salon Ruhe",
                                    "city": city,
                                    "address": "Ruhestrasse 1, 10115 Berlin",
                                    "phone": "+49 30 1234567",
                                    "email": "termin@salon.example",
                                    "quality_summary": "Aktuelle Bewertungen sind positiv.",
                                    "contact_source_url": "https://salon.example/kontakt",
                                    "quality_source_url": "https://reviews.example/salon",
                                }
                            ]
                        },
                        city=city,
                        citations=(
                            SalonResearchCitation("https://salon.example/kontakt", "Kontakt"),
                            SalonResearchCitation("https://reviews.example/salon", "Bewertungen"),
                        ),
                        provider="test",
                        now=NOW,
                    ).salons[0],
                ),
            )

    provider = Provider()
    engine = TeeBotusEngine(
        account_store=store,
        instructions=BotInstructions(),
        salon_research_provider=provider,
    )

    denied = engine.process(_event("/massage_salon_search", event_id="telegram:search-before"))
    accepted = engine.process(_event("/massage_interest_yes", event_id="telegram:interest"))
    result = engine.process(_event("/massage_salon_search", event_id="telegram:search-after"))
    cached = engine.process(_event("/massage_salon_search", event_id="telegram:search-cached"))

    assert provider.cities == ["Berlin"]
    assert "zuerst" in denied[0].text
    assert [button.text for button in accepted[0].buttons] == ["/massage_salon_search", "/massage_salon_not_now"]
    assert "Salon Ruhe" in result[0].text
    assert "+49 30 1234567" in result[0].text
    assert "termin@salon.example" in result[0].text
    assert "https://salon.example/kontakt" in result[0].text
    assert "Reisezeit: nicht berechnet" in result[0].text
    assert cached[0].text == result[0].text


def test_engine_estimates_selected_salon_route_without_persisting_origin(tmp_path) -> None:
    store, account_id = _store(tmp_path)
    _set_city(store, account_id, "Berlin")
    record_massage_interest(store, account_id, choice="yes", source={}, now=NOW)
    write_cached_salon_research(store, account_id, _salon_research())

    class TravelProvider:
        def __init__(self) -> None:
            self.calls = []

        def estimate(self, origin, *, destination_address, city, mode):
            self.calls.append((origin, destination_address, city, mode))
            return TravelTimeEstimate(
                mode=mode,
                minimum_minutes=12,
                maximum_minutes=18,
                distance_km=1.4,
            )

    def reject_crisis_classifier(*_args, **_kwargs):
        raise AssertionError("pure route locations must bypass crisis classification")

    provider = TravelProvider()
    engine = TeeBotusEngine(
        account_store=store,
        instructions=BotInstructions(),
        salon_travel_time_provider=provider,
        structured_decision_runner=reject_crisis_classifier,
    )

    search = engine.process(_event("/massage_salon_search", event_id="telegram:route-search"))
    selected = engine.process(_event("/massage_route_1", event_id="telegram:route-select"))
    mode = engine.process(_event("/massage_route_walking", event_id="telegram:route-mode"))

    assert [button.text for button in search[0].buttons] == ["/massage_route_1"]
    assert [button.text for button in selected[0].buttons] == [
        "/massage_route_walking",
        "/massage_route_cycling",
        "/massage_route_driving",
        "/massage_route_cancel",
    ]
    assert "Standort" in mode[0].text
    pending_json = str(engine.state.pending_flows)
    assert "52.52" not in pending_json
    assert "13.4" not in pending_json

    estimate = engine.process(
        _event(
            "",
            event_id="telegram:route-location",
            location=IncomingLocation(52.52, 13.4, 8.0, "telegram_native"),
        )
    )

    assert "12-18 Minuten" in estimate[0].text
    assert "grobe Schaetzung" in estimate[0].text
    assert len(provider.calls) == 1
    assert provider.calls[0][1:] == ("Ruhestrasse 1, 10115 Berlin", "Berlin", "walking")
    assert not engine.state.pending_flows
    persisted_state = str(store.read_agent_state(account_id))
    assert "52.52" not in persisted_state
    assert "13.4" not in persisted_state


def test_engine_cancels_pending_salon_route(tmp_path) -> None:
    store, account_id = _store(tmp_path)
    engine = TeeBotusEngine(account_store=store, instructions=BotInstructions())
    engine.state.set_pending_flow(
        "Depressionsbot",
        account_id,
        MASSAGE_TRAVEL_FLOW,
        {"channel": "telegram", "chat_id": "123", "identity_key": telegram_identity_key(1)},
        conversation_scope=_pending_scope(),
    )

    actions = engine.process(_event("/massage_route_cancel"))

    assert actions[0].text == "Reisezeitanfrage abgebrochen."
    assert engine.state.get_pending_flow(
        "Depressionsbot",
        account_id,
        MASSAGE_TRAVEL_FLOW,
        conversation_scope=_pending_scope(),
    ) is None


def test_engine_salon_route_cancel_does_not_claim_success_without_pending_state(tmp_path, monkeypatch) -> None:
    store, _account_id = _store(tmp_path)
    engine = TeeBotusEngine(account_store=store, instructions=BotInstructions())
    monkeypatch.setattr(engine.state, "pop_pending_flow", lambda *_args, **_kwargs: None)

    actions = engine.process(_event("/massage_route_cancel"))

    assert actions[0].text == "Die Reisezeitanfrage konnte gerade nicht abgebrochen werden."


def test_route_location_with_message_keeps_crisis_priority(tmp_path) -> None:
    store, account_id = _store(tmp_path)

    class TravelProvider:
        def estimate(self, *_args, **_kwargs):
            raise AssertionError("travel provider must not receive a location with semantic text")

    engine = TeeBotusEngine(
        account_store=store,
        instructions=BotInstructions(),
        salon_travel_time_provider=TravelProvider(),
        structured_decision_runner=lambda _prompt, _schema: {
            "context": "crisis",
            "confidence": 1.0,
            "reason_short": "explicit danger",
            "source": "model",
        },
    )
    engine.state.set_pending_flow(
        "Depressionsbot",
        account_id,
        MASSAGE_TRAVEL_FLOW,
        {
            "channel": "telegram",
            "chat_id": "123",
            "identity_key": telegram_identity_key(1),
            "salon_index": 0,
            "mode": "walking",
        },
        conversation_scope=_pending_scope(),
    )

    actions = engine.process(
        _event(
            "Ich bin akut in Gefahr.",
            event_id="telegram:crisis-location",
            location=IncomingLocation(52.52, 13.4, 8.0, "telegram_native"),
        )
    )

    assert "Ausnahmesituation" in actions[0].text
    flow_names = {key[2] for key in engine.state.pending_flows}
    assert flow_names == {MASSAGE_TRAVEL_FLOW, "crisis_location"}


def test_route_provider_failure_retains_coordinate_free_pending_state(tmp_path) -> None:
    store, account_id = _store(tmp_path)
    _set_city(store, account_id, "Berlin")
    record_massage_interest(store, account_id, choice="yes", source={}, now=NOW)
    write_cached_salon_research(store, account_id, _salon_research())

    class FailingProvider:
        def estimate(self, *_args, **_kwargs):
            raise SalonTravelTimeError("offline")

    engine = TeeBotusEngine(
        account_store=store,
        instructions=BotInstructions(),
        salon_travel_time_provider=FailingProvider(),
    )
    engine.process(_event("/massage_route_1", event_id="telegram:route-select"))
    engine.process(_event("/massage_route_cycling", event_id="telegram:route-mode"))

    actions = engine.process(
        _event(
            "",
            event_id="telegram:route-location",
            location=IncomingLocation(52.52, 13.4, 8.0, "telegram_native"),
        )
    )

    assert "erneut senden" in actions[0].text
    pending_json = str(engine.state.pending_flows)
    assert MASSAGE_TRAVEL_FLOW in pending_json
    assert "_processing_token" not in pending_json
    assert "52.52" not in pending_json
    assert "13.4" not in pending_json


def test_route_location_does_not_call_provider_or_remove_replaced_pending_state(tmp_path, monkeypatch) -> None:
    store, account_id = _store(tmp_path)

    class TravelProvider:
        def __init__(self) -> None:
            self.calls = 0

        def estimate(self, *_args, **_kwargs):
            self.calls += 1
            return TravelTimeEstimate(mode="walking", minimum_minutes=5, maximum_minutes=8, distance_km=0.6)

    provider = TravelProvider()
    engine = TeeBotusEngine(account_store=store, instructions=BotInstructions(), salon_travel_time_provider=provider)
    conversation_scope = pending_flow_scope(
        channel="telegram",
        adapter_slot=1,
        chat_type="private",
        chat_id="123",
        identity_key=telegram_identity_key(1),
    )
    engine.state.set_pending_flow(
        "Depressionsbot",
        account_id,
        MASSAGE_TRAVEL_FLOW,
        {
            "channel": "telegram",
            "chat_id": "123",
            "identity_key": telegram_identity_key(1),
            "mode": "walking",
            "salon_index": 0,
            "salon_name": "Salon Ruhe",
            "city": "Berlin",
            "destination_address": "Ruhestrasse 1, 10115 Berlin",
        },
        conversation_scope=conversation_scope,
    )
    original_replace = engine.state.replace_pending_flow
    replaced = False

    def replace_during_claim(*args, **kwargs):
        nonlocal replaced
        if args[2] == MASSAGE_TRAVEL_FLOW and not replaced:
            replaced = True
            current = engine.state.get_pending_flow(
                "Depressionsbot",
                account_id,
                MASSAGE_TRAVEL_FLOW,
                conversation_scope=kwargs.get("conversation_scope", ""),
            )
            assert current is not None
            engine.state.set_pending_flow(
                "Depressionsbot",
                account_id,
                MASSAGE_TRAVEL_FLOW,
                {**current, "generation": "replacement"},
                conversation_scope=kwargs.get("conversation_scope", ""),
            )
        return original_replace(*args, **kwargs)

    monkeypatch.setattr(engine.state, "replace_pending_flow", replace_during_claim)

    actions = engine.process(
        _event(
            "",
            event_id="telegram:route-location-replaced",
            location=IncomingLocation(52.52, 13.4, 8.0, "telegram_native"),
        )
    )

    assert actions[0].text == "Die Reisezeitanfrage konnte gerade nicht abgeschlossen werden."
    assert provider.calls == 0
    assert engine.state.get_pending_flow(
        "Depressionsbot",
        account_id,
        MASSAGE_TRAVEL_FLOW,
        conversation_scope=conversation_scope,
    )["generation"] == "replacement"


def test_active_crisis_pending_takes_precedence_over_protocol_only_route_location(tmp_path) -> None:
    store, account_id = _store(tmp_path)

    class TravelProvider:
        def estimate(self, *_args, **_kwargs):
            raise AssertionError("active crisis flow must win")

    engine = TeeBotusEngine(
        account_store=store,
        instructions=BotInstructions(),
        salon_travel_time_provider=TravelProvider(),
        structured_decision_runner=lambda _prompt, _schema: {
            "context": "crisis",
            "confidence": 1.0,
            "reason_short": "active crisis",
            "source": "model",
        },
    )
    route_state = {
        "channel": "telegram",
        "chat_id": "123",
        "identity_key": telegram_identity_key(1),
        "salon_index": 0,
        "mode": "walking",
    }
    engine.state.set_pending_flow(
        "Depressionsbot",
        account_id,
        MASSAGE_TRAVEL_FLOW,
        route_state,
        conversation_scope=_pending_scope(),
    )
    engine.state.set_pending_flow(
        "Depressionsbot",
        account_id,
        "crisis_location",
        {
            "channel": "telegram",
            "chat_id": "123",
            "identity_key": telegram_identity_key(1),
            "latitude": 52.0,
            "longitude": 13.0,
            "request_id": "a" * 32,
        },
        conversation_scope=_pending_scope(),
    )

    actions = engine.process(
        _event(
            "",
            event_id="telegram:active-crisis-location",
            location=IncomingLocation(52.52, 13.4, 8.0, "telegram_native"),
        )
    )

    assert "Ausnahmesituation" in actions[0].text


def test_route_location_reply_context_is_classified_before_travel(tmp_path) -> None:
    store, account_id = _store(tmp_path)

    class TravelProvider:
        def estimate(self, *_args, **_kwargs):
            raise AssertionError("reply crisis context must win")

    engine = TeeBotusEngine(
        account_store=store,
        instructions=BotInstructions(),
        salon_travel_time_provider=TravelProvider(),
        structured_decision_runner=lambda _prompt, _schema: {
            "context": "crisis",
            "confidence": 1.0,
            "reason_short": "reply crisis",
            "source": "model",
        },
    )
    engine.state.set_pending_flow(
        "Depressionsbot",
        account_id,
        MASSAGE_TRAVEL_FLOW,
        {
            "channel": "telegram",
            "chat_id": "123",
            "identity_key": telegram_identity_key(1),
            "salon_index": 0,
            "salon_name": "Salon Ruhe",
            "city": "Berlin",
            "destination_address": "Ruhestrasse 1, 10115 Berlin",
            "mode": "walking",
        },
        conversation_scope=_pending_scope(),
    )

    actions = engine.process(
        _event(
            "",
            event_id="telegram:route-reply-location",
            location=IncomingLocation(52.52, 13.4, 8.0, "telegram_native"),
            reply_to_text="Ich bin akut in Gefahr.",
        )
    )

    assert "Ausnahmesituation" in actions[0].text


def test_route_target_stays_bound_when_research_cache_changes(tmp_path) -> None:
    store, account_id = _store(tmp_path)
    _set_city(store, account_id, "Berlin")
    record_massage_interest(store, account_id, choice="yes", source={}, now=NOW)
    write_cached_salon_research(store, account_id, _salon_research())

    class TravelProvider:
        def __init__(self) -> None:
            self.destination = ""

        def estimate(self, _origin, *, destination_address, city, mode):
            self.destination = destination_address
            return TravelTimeEstimate(mode=mode, minimum_minutes=5, maximum_minutes=8, distance_km=0.6)

    provider = TravelProvider()
    engine = TeeBotusEngine(account_store=store, instructions=BotInstructions(), salon_travel_time_provider=provider)
    engine.process(_event("/massage_route_1", event_id="telegram:route-select"))
    engine.process(_event("/massage_route_walking", event_id="telegram:route-mode"))
    write_cached_salon_research(
        store,
        account_id,
        _salon_research(name="Anderer Salon", address="Wechselweg 9, 10115 Berlin"),
    )

    engine.process(
        _event(
            "",
            event_id="telegram:route-location",
            location=IncomingLocation(52.52, 13.4, 8.0, "telegram_native"),
        )
    )

    assert provider.destination == "Ruhestrasse 1, 10115 Berlin"


def test_ordinary_location_caption_routes_after_typed_crisis_decision(tmp_path) -> None:
    store, account_id = _store(tmp_path)
    _set_city(store, account_id, "Berlin")
    record_massage_interest(store, account_id, choice="yes", source={}, now=NOW)
    write_cached_salon_research(store, account_id, _salon_research())

    class TravelProvider:
        def __init__(self) -> None:
            self.calls = 0

        def estimate(self, _origin, *, destination_address, city, mode):
            self.calls += 1
            return TravelTimeEstimate(mode=mode, minimum_minutes=5, maximum_minutes=8, distance_km=0.6)

    provider = TravelProvider()
    engine = TeeBotusEngine(
        account_store=store,
        instructions=BotInstructions(),
        salon_travel_time_provider=provider,
        structured_decision_runner=lambda _prompt, _schema: {
            "intent": {"intent": "chat", "destination": "chat", "confidence": 1.0},
            "crisis_location": {
                "context": "ordinary",
                "confidence": 1.0,
                "reason_short": "route request",
                "source": "model",
            },
        },
    )
    engine.process(_event("/massage_route_1", event_id="telegram:route-select"))
    engine.process(_event("/massage_route_walking", event_id="telegram:route-mode"))

    actions = engine.process(
        _event(
            "Mein Standort fuer die Route.",
            event_id="telegram:route-location-caption",
            location=IncomingLocation(52.52, 13.4, 8.0, "telegram_native"),
        )
    )

    assert provider.calls == 1
    assert "5-8 Minuten" in actions[0].text


def test_salon_research_artifact_is_harvested_and_indexed_by_bibliothekar(tmp_path) -> None:
    result = validate_salon_research_payload(
        {
            "salons": [
                {
                    "name": "Salon Ruhe",
                    "city": "Berlin",
                    "address": "Ruhestrasse 1, 10115 Berlin",
                    "phone": "+49 30 1234567",
                    "email": "termin@salon.example",
                    "quality_summary": "Aktuelle Bewertungen sind positiv.",
                    "contact_source_url": "https://salon.example/kontakt",
                    "quality_source_url": "https://reviews.example/salon",
                }
            ]
        },
        city="Berlin",
        citations=(
            SalonResearchCitation("https://salon.example/kontakt", "Kontakt"),
            SalonResearchCitation("https://reviews.example/salon", "Bewertungen"),
        ),
        provider="test",
        now=NOW,
    )
    service = BibliothekarService.local("Depressionsbot", tmp_path)

    artifact = salon_research_markdown(result)
    path = service.ingest_markdown_artifact(
        artifact,
        metadata={
            "title": "Massagesalon-Recherche Berlin",
            "license": "private-generated-reference",
            "source_type": "web-research-synthesis",
        },
    )
    repeated_path = service.ingest_markdown_artifact(
        artifact,
        metadata={
            "title": "Massagesalon-Recherche Berlin",
            "license": "private-generated-reference",
            "source_type": "web-research-synthesis",
        },
    )
    selection = service.search("Salon Ruhe Ruhestrasse", max_chunks=3)

    assert path.is_file()
    assert repeated_path == path
    assert len(list(path.parent.glob("*.md"))) == 1
    assert path.parent.name == "books"
    assert "Salon Ruhe" in selection.prompt_text
    assert "https://salon.example/kontakt" in selection.prompt_text


def test_engine_hands_successful_salon_research_to_bibliothekar_sink(tmp_path) -> None:
    store, account_id = _store(tmp_path)
    _set_city(store, account_id, "Berlin")
    record_massage_interest(store, account_id, choice="yes", source={}, now=NOW)
    research = validate_salon_research_payload(
        {
            "salons": [
                {
                    "name": "Salon Ruhe",
                    "city": "Berlin",
                    "address": "Ruhestrasse 1, 10115 Berlin",
                    "phone": "+49 30 1234567",
                    "email": "termin@salon.example",
                    "quality_summary": "Aktuelle Bewertungen sind positiv.",
                    "contact_source_url": "https://salon.example/kontakt",
                    "quality_source_url": "https://reviews.example/salon",
                }
            ]
        },
        city="Berlin",
        citations=(
            SalonResearchCitation("https://salon.example/kontakt", "Kontakt"),
            SalonResearchCitation("https://reviews.example/salon", "Bewertungen"),
        ),
        provider="test",
        now=NOW,
    )

    class Provider:
        def research(self, _city):
            return research

    class Sink:
        def __init__(self) -> None:
            self.calls = []

        def ingest_markdown_artifact(self, text, *, metadata=None):
            self.calls.append((text, metadata))

    sink = Sink()
    engine = TeeBotusEngine(
        account_store=store,
        instructions=BotInstructions(),
        salon_research_provider=Provider(),
        bibliothekar_store=sink,
    )

    actions = engine.process(_event("/massage_salon_search", event_id="telegram:research"))

    assert "Salon Ruhe" in actions[0].text
    assert len(sink.calls) == 1
    assert "Salon Ruhe" in sink.calls[0][0]
    assert sink.calls[0][1]["source_type"] == "web-research-synthesis"
