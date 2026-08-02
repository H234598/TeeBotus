from __future__ import annotations

from TeeBotus.instructions import BotInstructions
from TeeBotus.decisions import is_executive_occupation_candidate
from TeeBotus.runtime.accounts import AccountStore, StaticSecretProvider, signal_identity_key, telegram_identity_key
from TeeBotus.runtime.actions import SendText
from TeeBotus.runtime.engine import EXECUTIVE_EXCLUSION_STATE_ERROR, TeeBotusEngine
from TeeBotus.runtime.events import IncomingEvent
from TeeBotus.runtime.proactive_agent import proactive_policy_decision


def _store(tmp_path) -> AccountStore:
    return AccountStore(tmp_path / "accounts", "Depressionsbot", StaticSecretProvider(b"x" * 32))


def _event(identity_key: str, text: str, *, channel: str = "telegram", chat_id: str = "chat-1") -> IncomingEvent:
    return IncomingEvent(
        event_id=f"{channel}:1",
        instance="Depressionsbot",
        channel=channel,  # type: ignore[arg-type]
        adapter_slot=1,
        account_id="",
        identity_key=identity_key,
        chat_id=chat_id,
        chat_type="private",
        sender_id="1",
        sender_name="User",
        text=text,
        message_ref="1",
    )


def _engine(account_store: AccountStore, runner) -> TeeBotusEngine:
    return TeeBotusEngine(
        account_store=account_store,
        instructions=BotInstructions(user_memory_enabled=True),
        structured_decision_runner=runner,
    )


def _message_decision(*, is_executive: bool = True, occupation: str = "Polizist", confidence: float = 0.99) -> dict[str, object]:
    return {
        "intent": {"intent": "chat", "destination": "chat", "confidence": 1.0},
        "executive": {
            "is_executive": is_executive,
            "occupation": occupation,
            "confidence": confidence,
            "reason_short": "Explicit current occupation" if is_executive else "General discussion",
            "source": "model",
        },
    }


def test_executive_claim_requires_typed_decision_and_explicit_confirmation(tmp_path) -> None:
    account_store = _store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = account_store.resolve_or_create_account(identity)
    calls: list[tuple[str, str]] = []

    def runner(prompt: str, schema: type[object]) -> dict[str, object]:
        calls.append((prompt, schema.__name__))
        return _message_decision(occupation="Polizistin", confidence=0.98)

    actions = _engine(account_store, runner).process(_event(identity, "Ich arbeite als Polizistin."))

    executive_calls = [call for call in calls if call[1] == "MessageDecision"]
    assert len(executive_calls) == 1
    assert account_store.executive_exclusion_state(account_id).excluded is False
    assert len(actions) == 1
    assert "Exekutive" in actions[0].text
    assert [button.text for button in actions[0].buttons] == ["/executive_confirm", "/executive_decline"]


def test_executive_discussion_does_not_persist_or_prompt(tmp_path) -> None:
    account_store = _store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = account_store.resolve_or_create_account(identity)

    def runner(_prompt: str, schema: type[object]) -> dict[str, object]:
        assert schema.__name__ == "MessageDecision"
        return _message_decision(is_executive=False, occupation="")

    actions = _engine(account_store, runner).process(_event(identity, "Was macht die Polizei eigentlich?"))

    assert account_store.executive_exclusion_state(account_id).excluded is False
    assert all("/executive_confirm" not in [button.text for button in getattr(action, "buttons", ())] for action in actions)


def test_executive_candidate_filter_is_bounded_and_skips_commands() -> None:
    assert is_executive_occupation_candidate("Ich bin Polizist.") is True
    assert is_executive_occupation_candidate("/status Polizei") is False
    assert is_executive_occupation_candidate(("x " * 3000) + "Polizei") is False


def test_non_candidate_does_not_call_structured_decision_runner(tmp_path) -> None:
    account_store = _store(tmp_path)
    identity = telegram_identity_key(1)
    account_store.resolve_or_create_account(identity)
    calls = 0

    def runner(_prompt: str, _schema: type[object]) -> dict[str, object]:
        nonlocal calls
        calls += 1
        raise AssertionError("non-candidate must not reach structured decision runner")

    _engine(account_store, runner).process(_event(identity, "Guten Morgen."))

    assert calls == 0


def test_executive_decision_failure_falls_through_without_persistence(tmp_path) -> None:
    account_store = _store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = account_store.resolve_or_create_account(identity)

    def runner(_prompt: str, _schema: type[object]) -> dict[str, object]:
        raise RuntimeError("provider unavailable")

    actions = _engine(account_store, runner).process(_event(identity, "Ich arbeite bei der Polizei."))

    assert account_store.executive_exclusion_state(account_id).excluded is False
    assert all("/executive_confirm" not in [button.text for button in getattr(action, "buttons", ())] for action in actions)


def test_pending_executive_exclusion_accepts_standard_cancel_command(tmp_path) -> None:
    account_store = _store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = account_store.resolve_or_create_account(identity)
    engine = _engine(account_store, lambda _prompt, _schema: _message_decision())

    engine.process(_event(identity, "Ich bin Polizist."))
    actions = engine.process(_event(identity, "/cancel"))

    assert actions[0].text == "Verstanden. Diese Angabe wird nicht gespeichert."
    assert engine.state.get_pending_flow("Depressionsbot", account_id, "executive_exclusion") is None
    assert account_store.executive_exclusion_state(account_id).excluded is False


def test_executive_confirmation_does_not_mutate_when_pending_state_cannot_be_consumed(tmp_path, monkeypatch) -> None:
    account_store = _store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = account_store.resolve_or_create_account(identity)
    engine = _engine(account_store, lambda _prompt, _schema: _message_decision())
    engine.process(_event(identity, "Ich bin Polizist."))
    monkeypatch.setattr(engine.state, "consume_pending_flow", lambda *_args, **_kwargs: None)

    actions = engine.process(_event(identity, "/executive_confirm"))

    assert actions[0].text == EXECUTIVE_EXCLUSION_STATE_ERROR
    assert account_store.executive_exclusion_state(account_id).excluded is False


def test_confirmed_executive_is_blocked_before_observers_and_proactive_policy(tmp_path, monkeypatch) -> None:
    account_store = _store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = account_store.resolve_or_create_account(identity)
    model_calls = 0

    def runner(_prompt: str, _schema: type[object]) -> dict[str, object]:
        nonlocal model_calls
        model_calls += 1
        return _message_decision()

    engine = _engine(account_store, runner)
    engine.process(_event(identity, "Ich bin Polizist."))
    confirmation = engine.process(_event(identity, "/executive_confirm"))

    assert account_store.executive_exclusion_state(account_id).excluded is True
    assert "nicht geeignet" in confirmation[0].text
    model_calls_after_confirmation = model_calls
    weather_calls = 0

    def weather_probe(*_args, **_kwargs) -> None:
        nonlocal weather_calls
        weather_calls += 1

    monkeypatch.setattr("TeeBotus.runtime.engine.update_city_and_weather_context", weather_probe)
    monkeypatch.setattr(
        "TeeBotus.runtime.engine.maybe_notification_loudness_prompt_action",
        lambda *_args, **_kwargs: SendText("chat-1", "Stelle Nachrichten laut."),
    )

    blocked = engine.process(_event(identity, "Hallo, kannst du mir helfen?"))
    blocked_account_command = engine.process(_event(identity, "/account"))
    blocked_unlink_command = engine.process(_event(identity, "/unlink_this_channel"))
    proactive = proactive_policy_decision(account_store, account_id, category="reminder")

    assert weather_calls == 0
    assert model_calls == model_calls_after_confirmation
    assert len(blocked) == 1
    assert "nicht geeignet" in blocked[0].text
    assert "nicht geeignet" in blocked_account_command[0].text
    assert "nicht geeignet" in blocked_unlink_command[0].text
    assert account_store.get_account_for_identity(identity) == account_id
    assert proactive.allowed is False
    assert proactive.reason == "executive_excluded"


def test_memory_reset_removes_confirmed_executive_exclusion(tmp_path) -> None:
    account_store = _store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = account_store.resolve_or_create_account(identity)

    def runner(_prompt: str, _schema: type[object]) -> dict[str, object]:
        return _message_decision()

    engine = _engine(account_store, runner)
    engine.process(_event(identity, "Ich bin Polizist."))
    engine.process(_event(identity, "/executive_confirm"))

    reset_prompt = engine.process(_event(identity, "/reset_memorys"))
    reset_done = engine.process(_event(identity, "ja"))

    assert [button.label for button in reset_prompt[0].buttons] == ["Ja, loeschen", "Nein"]
    assert reset_done[0].text == BotInstructions().user_memory_reset_success
    assert account_store.executive_exclusion_state(account_id).excluded is False


def test_executive_exclusion_survives_engine_restart_and_linked_signal_identity(tmp_path) -> None:
    account_store = _store(tmp_path)
    telegram_identity = telegram_identity_key(1)
    signal_identity = signal_identity_key(source_uuid="4f8160b8-88cf-4c98-a87f-3d7144f76319")
    account_id = account_store.resolve_or_create_account(telegram_identity)
    account_store.link_identity_to_account(signal_identity, account_id)

    def runner(_prompt: str, _schema: type[object]) -> dict[str, object]:
        return _message_decision()

    first_engine = _engine(account_store, runner)
    first_engine.process(_event(telegram_identity, "Ich bin Polizist."))
    first_engine.process(_event(telegram_identity, "/executive_confirm"))

    blocked = _engine(account_store, runner).process(
        _event(signal_identity, "Hallo", channel="signal", chat_id="signal-chat")
    )

    assert "nicht geeignet" in blocked[0].text


def test_memory_reset_failure_keeps_executive_exclusion(tmp_path, monkeypatch) -> None:
    account_store = _store(tmp_path)
    identity = telegram_identity_key(1)
    account_id = account_store.resolve_or_create_account(identity)

    def runner(_prompt: str, _schema: type[object]) -> dict[str, object]:
        return _message_decision()

    engine = _engine(account_store, runner)
    engine.process(_event(identity, "Ich bin Polizist."))
    engine.process(_event(identity, "/executive_confirm"))
    engine.process(_event(identity, "/reset_memorys"))
    monkeypatch.setattr(account_store, "clear_executive_exclusion", lambda _account_id: (_ for _ in ()).throw(OSError("disk full")))

    reset_failed = engine.process(_event(identity, "ja"))

    assert reset_failed[0].text == BotInstructions().user_memory_reset_error
    assert account_store.executive_exclusion_state(account_id).excluded is True
