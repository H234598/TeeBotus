from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path

import pytest

from TeeBotus.adapters.telegram_runtime import BotIdentity
from TeeBotus.features.base import FeatureAccountExport, FeatureResult
from TeeBotus.instructions import BotInstructions
from TeeBotus.runtime import telegram_runner
from TeeBotus.runtime.accounts import AccountStore, StaticSecretProvider, telegram_identity_key
from TeeBotus.runtime.actions import ExportFile, SendText
from TeeBotus.runtime.config import AccountRunConfig
from TeeBotus.runtime.engine import FEATURE_PROCESSING_ERROR, TeeBotusEngine
from TeeBotus.runtime.events import IncomingEvent
from TeeBotus.runtime.telegram_runner import TelegramRuntimeBridge, TelegramRuntimeError


def _account_store(tmp_path: Path, instance_name: str = "Demo") -> AccountStore:
    return AccountStore(tmp_path / "accounts", instance_name, StaticSecretProvider(b"f" * 32))


def _event(*, text: str, channel: str = "telegram", account_id: str = "") -> IncomingEvent:
    identity_key = {
        "telegram": telegram_identity_key(42),
        "signal": "signal:uuid:42",
        "matrix": "matrix:user:@alice:example.org",
    }[channel]
    return IncomingEvent(
        event_id=f"{channel}:1",
        instance="Demo",
        channel=channel,  # type: ignore[arg-type]
        adapter_slot=1,
        account_id=account_id,
        identity_key=identity_key,
        chat_id="chat-1",
        chat_type="private",
        sender_id="42",
        sender_name="Alice",
        text=text,
        message_ref="1",
    )


@dataclass
class RecordingFeature:
    result: FeatureResult | None = None
    error: Exception | None = None
    name: str = "recording"

    def __post_init__(self) -> None:
        self.calls: list[tuple[IncomingEvent, str]] = []

    def start(self) -> None:
        return None

    def stop(self) -> None:
        return None

    def process(self, event: IncomingEvent, account_id: str) -> FeatureResult | None:
        self.calls.append((event, account_id))
        if self.error is not None:
            raise self.error
        return self.result

    def status_lines(self, account_id: str) -> tuple[str, ...]:
        return ()

    def telegram_commands(self) -> tuple[tuple[str, str], ...]:
        return ()


@dataclass
class StatusFeature(RecordingFeature):
    lines: tuple[str, ...] = ()

    def status_lines(self, account_id: str) -> tuple[str, ...]:
        self.status_account_id = account_id
        return self.lines


@dataclass
class ExportFeature(RecordingFeature):
    def account_export(self, account_id: str) -> FeatureAccountExport:
        return FeatureAccountExport(
            section_name="demo_feature",
            data={"enabled": True},
            owned_agent_state_keys=("owned_feature",),
        )


@dataclass
class FailingExportFeature(RecordingFeature):
    def owned_agent_state_keys(self) -> tuple[str, ...]:
        return ("owned_feature",)

    def account_export(self, account_id: str) -> FeatureAccountExport:
        raise RuntimeError("feature export failed")


def test_feature_can_handle_command_before_generic_fallback(tmp_path: Path) -> None:
    account_store = _account_store(tmp_path)
    feature = RecordingFeature(result=FeatureResult((SendText("chat-1", "handled"),)))
    engine = TeeBotusEngine(account_store, instructions=BotInstructions(), runtime_features=(feature,))

    result = engine.process_result(_event(text="/ping"))

    assert result.handled is True
    assert result.actions == [SendText("chat-1", "handled")]
    assert result.suppress_notification_loudness_prompt is True
    assert len(feature.calls) == 1
    feature_event, feature_account_id = feature.calls[0]
    assert feature_account_id == account_store.get_account_for_identity(telegram_identity_key(42))
    assert feature_event.account_id == feature_account_id


def test_feature_runs_after_instructions_before_pending_route_to_llm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account_store = _account_store(tmp_path)
    account_id = account_store.resolve_or_create_account(telegram_identity_key(42))
    monkeypatch.setenv("TEEBOTUS_ADMIN_ACCOUNT_IDS_DEMO", account_id)
    operation_order: list[str] = []

    def instructions() -> BotInstructions:
        operation_order.append("instructions")
        return BotInstructions(llm_enabled=True)

    def route_to_client_factory(**_kwargs: object) -> object:
        operation_order.append("route_to_llm")
        return object()

    engine = TeeBotusEngine(
        account_store,
        instructions=instructions,
        route_to_client_factory=route_to_client_factory,
    )
    armed = engine.process_result(_event(text="/RouteToHF"))
    assert any("Route bereit" in action.text for action in armed.actions if isinstance(action, SendText))

    operation_order.clear()

    class OrderedFeature(RecordingFeature):
        def process(self, event: IncomingEvent, current_account_id: str) -> FeatureResult | None:
            operation_order.append("feature")
            return super().process(event, current_account_id)

    engine.runtime_features = (OrderedFeature(result=FeatureResult((SendText("chat-1", "handled"),))),)

    result = engine.process_result(_event(text="pending prompt"))

    assert operation_order == ["instructions", "feature"]
    assert result.actions == [SendText("chat-1", "handled")]

    engine.runtime_features = ()
    operation_order.clear()

    engine.process_result(_event(text="next pending prompt"))

    assert operation_order == ["instructions", "route_to_llm"]


def test_feature_returning_none_preserves_existing_engine_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("TeeBotus.runtime.engine.maybe_notification_loudness_prompt_action", lambda *_args: None)
    account_store = _account_store(tmp_path)
    baseline_engine = TeeBotusEngine(account_store, instructions=BotInstructions())
    feature = RecordingFeature()
    feature_engine = TeeBotusEngine(account_store, instructions=BotInstructions(), runtime_features=(feature,))
    incoming = _event(text="/ping")

    baseline = baseline_engine.process_result(incoming)
    with_feature = feature_engine.process_result(incoming)

    assert with_feature == baseline
    assert len(feature.calls) == 1


def test_status_command_appends_generic_runtime_feature_lines(tmp_path: Path) -> None:
    account_store = _account_store(tmp_path)
    feature = StatusFeature(lines=("queue_depth=3", "generator_status=ready"))
    engine = TeeBotusEngine(
        account_store,
        instructions=BotInstructions(),
        runtime_features=(feature,),
    )

    result = engine.process_result(_event(text="/status"))

    assert "[Features]" in result.actions[0].text
    assert "queue_depth=3" in result.actions[0].text
    assert feature.status_account_id == result.account_id


def test_empty_feature_status_preserves_existing_status_reply(tmp_path: Path) -> None:
    account_store = _account_store(tmp_path)
    baseline = TeeBotusEngine(
        account_store,
        instructions=BotInstructions(),
    ).process_result(_event(text="/status"))
    with_empty_feature = TeeBotusEngine(
        account_store,
        instructions=BotInstructions(),
        runtime_features=(StatusFeature(),),
    ).process_result(_event(text="/status"))

    assert with_empty_feature.actions == baseline.actions


def test_account_export_uses_generic_feature_section_and_omits_owned_raw_state(
    tmp_path: Path,
) -> None:
    account_store = _account_store(tmp_path)
    account_id = account_store.resolve_or_create_account(telegram_identity_key(42))
    account_store.write_agent_state(
        account_id,
        {
            "owned_feature": {"route": "route-secret"},
            "other": {"keep": True},
        },
    )
    engine = TeeBotusEngine(
        account_store,
        instructions=BotInstructions(),
        runtime_features=(ExportFeature(),),
    )

    result = engine.process_result(_event(text="/export json"))

    export = next(action for action in result.actions if isinstance(action, ExportFile))
    payload = json.loads(export.data.decode("utf-8"))
    assert payload["demo_feature"] == {"enabled": True}
    assert payload["files"]["Agent_State.json"] == {"other": {"keep": True}}
    assert b"route-secret" not in export.data


def test_account_export_failure_still_omits_feature_owned_raw_state(
    tmp_path: Path,
) -> None:
    account_store = _account_store(tmp_path)
    account_id = account_store.resolve_or_create_account(telegram_identity_key(42))
    account_store.write_agent_state(
        account_id,
        {
            "owned_feature": {"callback_token": "callback-secret"},
            "other": {"keep": True},
        },
    )
    engine = TeeBotusEngine(
        account_store,
        instructions=BotInstructions(),
        runtime_features=(FailingExportFeature(),),
    )

    result = engine.process_result(_event(text="/export json"))

    export = next(action for action in result.actions if isinstance(action, ExportFile))
    payload = json.loads(export.data.decode("utf-8"))
    assert payload["files"]["Agent_State.json"] == {"other": {"keep": True}}
    assert b"callback-secret" not in export.data


def test_feature_exception_becomes_safe_user_error(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    secret = "provider-secret-must-not-escape"
    feature = RecordingFeature(error=RuntimeError(secret))
    engine = TeeBotusEngine(
        _account_store(tmp_path),
        instructions=BotInstructions(),
        runtime_features=(feature,),
    )

    result = engine.process_result(_event(text="/feature"))

    assert result.handled is True
    assert result.suppress_notification_loudness_prompt is True
    assert result.actions == [SendText("chat-1", FEATURE_PROCESSING_ERROR, track=False)]
    assert secret not in result.actions[0].text
    assert secret not in caplog.text
    assert "phase=process" in caplog.text
    assert "error_type=RuntimeError" in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


def test_feature_result_flags_are_preserved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("TeeBotus.runtime.engine.maybe_notification_loudness_prompt_action", lambda *_args: None)
    feature = RecordingFeature(
        result=FeatureResult(
            (SendText("chat-1", "observed"),),
            handled=False,
            suppress_notification_loudness_prompt=False,
        )
    )
    engine = TeeBotusEngine(
        _account_store(tmp_path),
        instructions=BotInstructions(),
        runtime_features=(feature,),
    )

    result = engine.process_result(_event(text="/feature"))

    assert result.handled is False
    assert result.suppress_notification_loudness_prompt is False


def test_features_run_only_after_identity_resolution_and_instruction_load(tmp_path: Path) -> None:
    account_store = _account_store(tmp_path)
    feature = RecordingFeature()
    instructions_calls = 0

    def instructions() -> BotInstructions:
        nonlocal instructions_calls
        instructions_calls += 1
        return BotInstructions()

    engine = TeeBotusEngine(account_store, instructions=instructions, runtime_features=(feature,))

    result = engine.process_result(_event(text="/feature"))

    assert result.account_id
    assert instructions_calls == 1
    assert feature.calls[0][0].account_id == result.account_id
    assert feature.calls[0][1] == result.account_id


def test_identity_flow_short_circuits_features(tmp_path: Path) -> None:
    feature = RecordingFeature(result=FeatureResult((SendText("chat-1", "must not run"),)))
    engine = TeeBotusEngine(_account_store(tmp_path), runtime_features=(feature,))

    result = engine.process_result(_event(text="/account"))

    assert result.handled is True
    assert result.actions
    assert result.actions[0].text != "must not run"
    assert feature.calls == []


def test_instruction_load_failure_short_circuits_features(tmp_path: Path) -> None:
    feature = RecordingFeature(result=FeatureResult((SendText("chat-1", "must not run"),)))

    def broken_instructions() -> BotInstructions:
        raise OSError("instructions unavailable")

    engine = TeeBotusEngine(
        _account_store(tmp_path),
        instructions=broken_instructions,
        runtime_features=(feature,),
    )

    result = engine.process_result(_event(text="/feature"))

    assert result.handled is True
    assert result.actions[0].text != "must not run"
    assert feature.calls == []


@pytest.mark.parametrize("channel", ["signal", "matrix"])
def test_non_telegram_engine_without_features_is_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    channel: str,
) -> None:
    monkeypatch.setattr("TeeBotus.runtime.engine.maybe_notification_loudness_prompt_action", lambda *_args: None)
    account_store = _account_store(tmp_path / channel)
    baseline = TeeBotusEngine(account_store, instructions=BotInstructions()).process_result(
        _event(text="/ping", channel=channel)
    )
    explicit_empty = TeeBotusEngine(
        account_store,
        instructions=BotInstructions(),
        runtime_features=(),
    ).process_result(_event(text="/ping", channel=channel))

    assert explicit_empty == baseline


class ProcessOnlyFeature:
    name = "process-only"

    def start(self) -> None:
        return None

    def stop(self) -> None:
        return None

    def process(self, event: IncomingEvent, account_id: str) -> FeatureResult | None:
        return None


def test_engine_does_not_require_optional_status_or_command_methods(tmp_path: Path) -> None:
    engine = TeeBotusEngine(
        _account_store(tmp_path),
        instructions=BotInstructions(),
        runtime_features=(ProcessOnlyFeature(),),  # type: ignore[arg-type]
    )

    assert engine.process_result(_event(text="/ping")).handled is True


@dataclass
class LifecycleFeature(RecordingFeature):
    lifecycle: list[str] | None = None
    start_error: Exception | None = None
    stop_error: Exception | None = None

    def start(self) -> None:
        assert self.lifecycle is not None
        self.lifecycle.append(f"start:{self.name}")
        if self.start_error is not None:
            raise self.start_error

    def stop(self) -> None:
        assert self.lifecycle is not None
        self.lifecycle.append(f"stop:{self.name}")
        if self.stop_error is not None:
            raise self.stop_error


def _build_bridge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    runtime_features: tuple[LifecycleFeature, ...],
) -> TelegramRuntimeBridge:
    instance_dir = tmp_path / "Demo"
    instance_dir.mkdir(parents=True)
    (instance_dir / "Bot_Verhalten.md").write_text("# Demo\n", encoding="utf-8")
    monkeypatch.setattr(telegram_runner.BibliothekarService, "from_instructions", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(telegram_runner, "build_runtime_text_llm_client", lambda **_kwargs: None)
    monkeypatch.setattr(telegram_runner, "build_runtime_structured_decision_runner", lambda **_kwargs: None)
    return TelegramRuntimeBridge(
        run_config=AccountRunConfig(
            instance_name="Demo",
            channel="telegram",
            slot=1,
            label="telegram:1",
            telegram_token="telegram-token",
            openai_api_key="",
        ),
        api=object(),
        instances_dir=tmp_path,
        secret_provider=StaticSecretProvider(b"f" * 32),
        bot_identity=BotIdentity(id=42, first_name="DemoBot", username="demo_bot"),
        runtime_features=runtime_features,
    )


def test_bridge_starts_and_stops_each_feature_exactly_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lifecycle: list[str] = []
    first = LifecycleFeature(name="first", lifecycle=lifecycle)
    second = LifecycleFeature(name="second", lifecycle=lifecycle)
    bridge = _build_bridge(tmp_path, monkeypatch, (first, second))

    def fake_polling(*_args, **_kwargs) -> None:
        lifecycle.append("poll")

    monkeypatch.setattr(telegram_runner.telegram_runtime, "run_polling", fake_polling)

    bridge.run_polling()

    assert lifecycle == ["start:first", "start:second", "poll", "stop:second", "stop:first"]
    assert bridge.context.engine.runtime_features == (first, second)


def test_bridge_stops_only_successfully_started_features_when_start_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    lifecycle: list[str] = []
    first = LifecycleFeature(name="first", lifecycle=lifecycle)
    secret = "provider-secret-from-start"
    broken = LifecycleFeature(name="broken", lifecycle=lifecycle, start_error=RuntimeError(secret))
    never_started = LifecycleFeature(name="third", lifecycle=lifecycle)
    bridge = _build_bridge(tmp_path, monkeypatch, (first, broken, never_started))
    monkeypatch.setattr(
        telegram_runner.telegram_runtime,
        "run_polling",
        lambda *_args, **_kwargs: lifecycle.append("poll"),
    )

    with pytest.raises(TelegramRuntimeError) as raised:
        bridge.run_polling()

    assert lifecycle == ["start:first", "start:broken", "stop:first"]
    assert secret not in str(raised.value)
    assert secret not in caplog.text
    assert "phase=start" in caplog.text
    assert "error_type=RuntimeError" in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


def test_feature_stop_failure_does_not_mask_polling_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    lifecycle: list[str] = []
    first = LifecycleFeature(name="first", lifecycle=lifecycle)
    secret = "provider-secret-from-stop"
    broken_stop = LifecycleFeature(name="broken-stop", lifecycle=lifecycle, stop_error=RuntimeError(secret))
    bridge = _build_bridge(tmp_path, monkeypatch, (first, broken_stop))

    def broken_polling(*_args, **_kwargs) -> None:
        lifecycle.append("poll")
        raise LookupError("polling failed")

    monkeypatch.setattr(telegram_runner.telegram_runtime, "run_polling", broken_polling)

    with pytest.raises(LookupError, match="polling failed"):
        bridge.run_polling()

    assert lifecycle == ["start:first", "start:broken-stop", "poll", "stop:broken-stop", "stop:first"]
    assert secret not in caplog.text
    assert "phase=stop" in caplog.text
    assert "error_type=RuntimeError" in caplog.text
    assert all(record.exc_info is None for record in caplog.records)
