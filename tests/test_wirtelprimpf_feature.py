from __future__ import annotations

import json
import hashlib
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

import pytest

from TeeBotus.adapters.telegram import _telegram_reply_markup
from TeeBotus.features.base import FeatureContext
from TeeBotus.features.wirtelprimpf import feature as feature_module
from TeeBotus.features.wirtelprimpf.callbacks import CallbackTokenStore
from TeeBotus.features.wirtelprimpf.config import GENERATOR_REPO_URL, HUB_URL, WirtelprimpfConfig
from TeeBotus.features.wirtelprimpf.copy import EXPIRED_SELECTION_TEXT, HELP_TEXT, WEBSITE_MISSING_TEXT
from TeeBotus.features.wirtelprimpf.catalog import CatalogError, CatalogValidationError
from TeeBotus.features.wirtelprimpf.feature import (
    WirtelprimpfFeature,
    build_wirtelprimpf_feature,
    repository_intent,
)
from TeeBotus.features.wirtelprimpf.models import CatalogRecord, StoryVolume
from TeeBotus.features.wirtelprimpf.quota import SecretAgentQuotaService, StoryQuotaService
from TeeBotus.features.wirtelprimpf.state import WirtelprimpfAccountStateStore, WirtelprimpfJobStore
from TeeBotus.runtime.accounts import AccountStore, StaticSecretProvider, telegram_identity_key
from TeeBotus.runtime.actions import AnswerCallbackQuery, SendPhoto, SendText
from TeeBotus.runtime.events import IncomingEvent
from TeeBotus.runtime.message_tracking import MessageTracker
from TeeBotus.runtime.state import RuntimeStateStore


NOW = datetime(2026, 8, 3, 12, 0, tzinfo=timezone.utc)
MENU_LABELS = (
    "🎨 Erzeuge ein neues Bild",
    "🔔 Benachrichtige mich automatisch",
    "📚 Gesamte Story ausgeben",
    "🎲 Zufälliges Bild",
    "🕵️ Geheimagent",
    "Meine Wirtelprimpf-Daten löschen",
    "🐙 Zeige Repo",
    "🌐 Zeige Webseite",
    "❓ Hilfe",
)


@dataclass
class MutableClock:
    current: datetime = NOW

    def __call__(self) -> datetime:
        return self.current


class RecordingCatalog:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    def rebuild(self) -> object:
        self.events.append("catalog:rebuild")
        return object()

    def random_normal_image(self, *, rng: object) -> None:
        del rng
        return None


class StoryCatalog(RecordingCatalog):
    def __init__(self, events: list[str], volumes: list[StoryVolume]) -> None:
        super().__init__(events)
        self.volumes = volumes

    def story_volumes(self) -> tuple[StoryVolume, ...]:
        return tuple(self.volumes)


class RecordingRunner:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    def start(self) -> None:
        self.events.append("runner:start")

    def stop(self, timeout_seconds: float = 10.0) -> None:
        self.events.append("runner:stop")

    def wake(self) -> None:
        self.events.append("runner:wake")


@dataclass
class FeatureHarness:
    feature: WirtelprimpfFeature
    context: FeatureContext
    account_state: WirtelprimpfAccountStateStore
    callback_tokens: CallbackTokenStore
    job_store: WirtelprimpfJobStore
    quota: StoryQuotaService
    secret_agent_quota: SecretAgentQuotaService
    account_id: str
    clock: MutableClock
    lifecycle: list[str]


def _harness(
    root: Path,
    *,
    rng: Callable[[], float] = lambda: 0.99,
    secret_agent_rng: object | None = None,
    website_url: str | None = HUB_URL,
) -> FeatureHarness:
    instance_dir = root / "WirtelprimpfBot"
    data_dir = instance_dir / "data"
    (data_dir / "runtime").mkdir(parents=True)
    account_store = AccountStore(
        data_dir / "accounts",
        "WirtelprimpfBot",
        StaticSecretProvider(b"f" * 32),
    )
    state_store = RuntimeStateStore(
        data_dir,
        instance_name="WirtelprimpfBot",
        secret_provider=account_store.secret_provider,
    )
    message_tracker = MessageTracker(data_dir / "runtime" / "Sent_Message_Refs.json")
    context = FeatureContext(
        instance_name="WirtelprimpfBot",
        channel="telegram",
        adapter_slot=1,
        instance_dir=instance_dir,
        account_store=account_store,
        state_store=state_store,
        api=object(),
        message_tracker=message_tracker,
    )
    account_id = account_store.resolve_or_create_account(telegram_identity_key(42))
    account_state = WirtelprimpfAccountStateStore(account_store)
    clock = MutableClock()
    callback_tokens = CallbackTokenStore(account_state, clock=clock)
    lifecycle: list[str] = []
    job_store = WirtelprimpfJobStore(
        data_dir / "runtime" / "wirtelprimpf",
        instance_name="WirtelprimpfBot",
        secret_provider=account_store.secret_provider,
    )
    quota = StoryQuotaService(
        account_state,
        max_count=6,
        window=timedelta(hours=1),
        active_idempotency_key=job_store.is_active_idempotency_key,
    )
    secret_agent_quota = SecretAgentQuotaService(
        account_state,
        max_per_day=1,
        active_idempotency_key=job_store.is_active_idempotency_key,
    )
    feature = WirtelprimpfFeature(
        context=context,
        config=WirtelprimpfConfig(
            enabled=True,
            repo_url=GENERATOR_REPO_URL,
            website_url=website_url,
            petting_probability=0.05,
            petting_cooldown_days=7,
        ),
        account_state=account_state,
        callback_tokens=callback_tokens,
        job_store=job_store,
        quota=quota,
        secret_agent_quota=secret_agent_quota,
        catalog=RecordingCatalog(lifecycle),
        job_runner=RecordingRunner(lifecycle),
        clock=clock,
        rng=rng,
        secret_agent_rng=secret_agent_rng,
    )
    return FeatureHarness(
        feature=feature,
        context=context,
        account_state=account_state,
        callback_tokens=callback_tokens,
        job_store=job_store,
        quota=quota,
        secret_agent_quota=secret_agent_quota,
        account_id=account_id,
        clock=clock,
        lifecycle=lifecycle,
    )


def _event(
    text: str,
    *,
    chat_type: str = "private",
    chat_id: str = "123",
    channel: str = "telegram",
    callback_query_id: str = "",
    event_id: str = "telegram:1",
) -> IncomingEvent:
    raw = None
    if callback_query_id:
        raw = {"callback_query": {"id": callback_query_id}}
    return IncomingEvent(
        event_id=event_id,
        instance="WirtelprimpfBot",
        channel=channel,  # type: ignore[arg-type]
        adapter_slot=1,
        identity_key=telegram_identity_key(42),
        chat_id=chat_id,
        chat_type=chat_type,  # type: ignore[arg-type]
        sender_id="42",
        sender_name="Ada",
        text=text,
        message_ref="7",
        raw=raw,
    )


def _texts(result: object) -> list[SendText]:
    actions = getattr(result, "actions", ())
    return [action for action in actions if isinstance(action, SendText)]


def _purrs(result: object) -> list[SendText]:
    return [action for action in _texts(result) if "schnurr" in action.text.casefold()]


def _notification_token(result: object, label: str) -> str:
    return next(
        button.text
        for action in _texts(result)
        for button in action.buttons
        if button.label == label
    )


def _petting_questions(result: object) -> list[SendText]:
    return [action for action in _texts(result) if "kraul" in action.text.casefold()]


def test_start_begins_with_miau_and_main_menu_has_ordered_safe_buttons(tmp_path: Path) -> None:
    harness = _harness(tmp_path)

    start = harness.feature.process(_event("/start"), harness.account_id)
    menu = harness.feature.process(_event("/menu"), harness.account_id)

    assert start is not None
    assert menu is not None
    start_action = _texts(start)[0]
    menu_action = _texts(menu)[0]
    assert start_action.text.startswith("Miau")
    assert tuple(button.label for button in start_action.buttons) == MENU_LABELS
    assert tuple(button.label for button in menu_action.buttons) == MENU_LABELS
    markup = json.loads(_telegram_reply_markup(start_action.buttons))
    assert all(1 <= len(row) <= 2 for row in markup["inline_keyboard"])
    assert start_action.buttons[6].url == GENERATOR_REPO_URL
    assert start_action.buttons[7].url == HUB_URL
    for index in (0, 1, 2, 3, 4, 5, 8):
        button = start_action.buttons[index]
        assert not button.url
        assert re.fullmatch(r"wp1:[A-Za-z0-9_-]{22}", button.text)


def test_main_menu_omits_website_button_when_url_is_not_configured(tmp_path: Path) -> None:
    harness = _harness(tmp_path, website_url=None)

    result = harness.feature.process(_event("/menu"), harness.account_id)

    assert result is not None
    labels = tuple(button.label for button in _texts(result)[0].buttons)
    assert labels == tuple(label for label in MENU_LABELS if label != "🌐 Zeige Webseite")


def test_each_action_button_resolves_to_its_own_allowlisted_action(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    result = harness.feature.process(_event("/menu"), harness.account_id)
    assert result is not None
    buttons = _texts(result)[0].buttons
    expected_actions = {
        "🎨 Erzeuge ein neues Bild": "menu.image",
        "🔔 Benachrichtige mich automatisch": "menu.notifications",
        "📚 Gesamte Story ausgeben": "menu.story",
        "🎲 Zufälliges Bild": "menu.random",
        "🕵️ Geheimagent": "menu.secret_agent",
        "Meine Wirtelprimpf-Daten löschen": "menu.data_delete",
        "❓ Hilfe": "menu.help",
    }

    resolved_actions = {
        button.label: harness.callback_tokens.resolve_and_maybe_consume(
            account_id=harness.account_id,
            chat_id="123",
            callback_data=button.text,
            now=NOW,
        ).action
        for button in buttons
        if button.label in expected_actions
    }

    assert resolved_actions == expected_actions


@pytest.mark.parametrize(
    ("command", "needle"),
    [
        ("/start", "Wirtelprimpf"),
        ("/menu", "Menü"),
        ("/help", "Datenschutz"),
        ("/bild", "Morticia"),
        ("/benachrichtigungen", "Benachrichtig"),
        ("/story", "Story"),
        ("/zufall", "zufäll"),
        ("/geheimagent", "Geheimagent"),
        ("/wirtelprimpf_daten_loeschen", "wirklich"),
        ("/repo", "Repo"),
        ("/webseite", "Webseite"),
        ("/cancel", "Dialog"),
        ("/menu@WirtelprimpfBot", "Menü"),
    ],
)
def test_supported_commands_reach_their_domain_route(tmp_path: Path, command: str, needle: str) -> None:
    harness = _harness(tmp_path)

    result = harness.feature.process(_event(command), harness.account_id)

    assert result is not None
    assert needle.casefold() in "\n".join(action.text for action in _texts(result)).casefold()


def test_account_data_deletion_requires_consume_once_confirmation_and_is_truthful(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path)
    harness.account_state.mutate(
        harness.account_id,
        lambda state: (
            replace(
                state,
                subscription={**state.subscription, "enabled": True},
            ),
            None,
        ),
    )

    prompt = harness.feature.process(
        _event("/wirtelprimpf_daten_loeschen"),
        harness.account_id,
    )

    assert prompt is not None
    prompt_action = _texts(prompt)[0]
    assert "wirklich" in prompt_action.text.casefold()
    assert harness.account_state.read(harness.account_id).subscription["enabled"] is True
    confirm = next(
        button
        for button in prompt_action.buttons
        if button.label == "Ja, Wirtelprimpf-Daten löschen"
    )

    deleted = harness.feature.process(
        _event(confirm.text, callback_query_id="delete-confirm"),
        harness.account_id,
    )

    assert deleted is not None
    deleted_text = "\n".join(action.text for action in _texts(deleted))
    assert "Accountdaten gelöscht" in deleted_text
    assert "Telegramnachrichten" in deleted_text
    assert "Repositorybilder" in deleted_text
    assert "wirtelprimpf" not in harness.context.account_store.read_agent_state(
        harness.account_id
    )

    stale = harness.feature.process(
        _event(confirm.text, callback_query_id="delete-stale"),
        harness.account_id,
    )

    assert stale is not None
    assert EXPIRED_SELECTION_TEXT in "\n".join(action.text for action in _texts(stale))
    assert "wirtelprimpf" not in harness.context.account_store.read_agent_state(
        harness.account_id
    )


def test_story_browser_pages_and_stores_only_stable_volume_ids(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    harness.feature.catalog = StoryCatalog(
        harness.lifecycle,
        [StoryVolume(number, f"Titel {number}", tmp_path / f"story-{number}.md", 1) for number in range(1, 11)],
    )

    result = harness.feature.process(_event("/story"), harness.account_id)

    assert result is not None
    action = _texts(result)[0]
    assert len([button for button in action.buttons if "Band" in button.label]) == 8
    assert any("abgeschlossen" in button.label for button in action.buttons)
    assert any(button.label == "Weiter" for button in action.buttons)
    navigation = harness.callback_tokens.resolve_and_maybe_consume(
        account_id=harness.account_id,
        chat_id="123",
        callback_data=next(button.text for button in action.buttons if button.label == "Weiter"),
        now=NOW,
    )
    assert navigation.action == "story.page"
    assert navigation.payload == {"page": 1}
    first = next(button for button in action.buttons if "Band I:" in button.label)
    resolution = harness.callback_tokens.resolve_and_maybe_consume(
        account_id=harness.account_id,
        chat_id="123",
        callback_data=first.text,
        now=NOW,
    )
    assert resolution.action == "story.select"
    assert resolution.payload == {"volume_id": "wp-story-v1:1"}


def test_story_selection_offers_both_exports_and_admits_without_quota(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path)
    volume = StoryVolume(1, "Nebelkatzen", tmp_path / "story.md", 2)
    harness.feature.catalog = StoryCatalog(harness.lifecycle, [volume])
    browser = harness.feature.process(_event("/story"), harness.account_id)
    assert browser is not None
    select_token = next(button.text for button in _texts(browser)[0].buttons if "Band I:" in button.label)

    selected = harness.feature.process(
        _event(select_token, callback_query_id="cb-select", event_id="telegram:select:1"),
        harness.account_id,
    )
    assert selected is not None
    options = {button.label: button.text for button in _texts(selected)[0].buttons}
    assert set(options) == {"Ohne Bilder", "Mit Bildern"}

    exported = harness.feature.process(
        _event(
            options["Mit Bildern"],
            callback_query_id="cb-export",
            event_id="telegram:export:1",
        ),
        harness.account_id,
    )

    assert exported is not None
    assert "Schnurr" in "\n".join(action.text for action in _texts(exported))
    jobs = harness.job_store.list_jobs()
    assert len(jobs) == 1
    assert jobs[0].kind == "story_export"
    assert jobs[0].payload["volume_id"] == "wp-story-v1:1"
    assert jobs[0].payload["with_images"] is True
    assert harness.account_state.read(harness.account_id).story_quota["reservations"] == []
    assert sum(
        "Schnurr" in action.text
        for action in exported.actions
        if isinstance(action, (AnswerCallbackQuery, SendText))
    ) == 1


def test_deleted_story_between_selection_and_export_is_clear(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    catalog = StoryCatalog(
        harness.lifecycle,
        [StoryVolume(1, "Nebelkatzen", tmp_path / "story.md", 2)],
    )
    harness.feature.catalog = catalog
    browser = harness.feature.process(_event("/story"), harness.account_id)
    assert browser is not None
    select_token = next(button.text for button in _texts(browser)[0].buttons if "Band I:" in button.label)
    selected = harness.feature.process(
        _event(select_token, callback_query_id="cb-select"),
        harness.account_id,
    )
    assert selected is not None
    export_token = next(button.text for button in _texts(selected)[0].buttons if button.label == "Ohne Bilder")
    catalog.volumes.clear()

    result = harness.feature.process(
        _event(export_token, callback_query_id="cb-export", event_id="telegram:export:deleted"),
        harness.account_id,
    )

    assert result is not None
    assert "nicht mehr verfügbar" in "\n".join(action.text for action in _texts(result))
    assert next(
        action for action in result.actions if isinstance(action, AnswerCallbackQuery)
    ).text == ""
    assert harness.job_store.list_jobs() == ()


def test_story_browser_ignores_volume_outside_roman_export_range(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    harness.feature.catalog = StoryCatalog(
        harness.lifecycle,
        [StoryVolume(4000, "Ferner Band", tmp_path / "story-4000.md", 1)],
    )

    result = harness.feature.process(_event("/story"), harness.account_id)

    assert result is not None
    action = _texts(result)[0]
    assert action.buttons == ()
    assert "Noch keine Story" in action.text


def test_story_main_menu_callback_does_not_purr_on_catalog_error(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path)
    catalog = StoryCatalog(harness.lifecycle, [])

    def fail_story_volumes() -> tuple[StoryVolume, ...]:
        raise CatalogError("catalog unavailable")

    catalog.story_volumes = fail_story_volumes  # type: ignore[method-assign]
    harness.feature.catalog = catalog
    menu = harness.feature.process(_event("/menu"), harness.account_id)
    assert menu is not None
    token = next(
        button.text
        for button in _texts(menu)[0].buttons
        if "Gesamte Story" in button.label
    )

    result = harness.feature.process(
        _event(token, callback_query_id="cb-story-menu"),
        harness.account_id,
    )

    assert result is not None
    acknowledgement = next(
        action for action in result.actions if isinstance(action, AnswerCallbackQuery)
    )
    assert acknowledgement.text == ""
    assert "nicht mehr verfügbar" in "\n".join(
        action.text for action in _texts(result)
    )


def test_story_image_admission_persists_job_before_purring(tmp_path: Path) -> None:
    harness = _harness(tmp_path)

    result = harness.feature.process(_event("/bild", event_id="telegram:story:1"), harness.account_id)

    assert result is not None
    assert [action.text for action in _texts(result)] == [
        "Schnurr … ich setze Morticia und Gomez in Bewegung."
    ]
    jobs = harness.job_store.list_jobs()
    assert len(jobs) == 1
    assert jobs[0].status == "queued"
    assert jobs[0].request is not None
    assert jobs[0].request.operation == "story"
    assert jobs[0].payload["account_id"] == harness.account_id
    assert jobs[0].payload["chat_id"] == "123"
    assert jobs[0].payload["quota_reservation_id"]
    assert harness.lifecycle == ["runner:wake"]


def test_full_queue_consumes_no_story_quota(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    harness.feature.config = replace(harness.feature.config, queue_capacity=1)
    occupied = harness.job_store.try_admit(
        job_id="occupied",
        idempotency_key="other-event",
        capacity=1,
        now=NOW,
    )
    assert occupied.status == "admitted"

    result = harness.feature.process(_event("/bild", event_id="telegram:story:2"), harness.account_id)

    assert result is not None
    assert [action.text for action in _texts(result)] == [
        "Miau. Die Zeichenstube ist gerade voll. Versuche es später erneut."
    ]
    assert harness.account_state.read(harness.account_id).story_quota["reservations"] == []


class _RandomCatalog:
    def __init__(self, records: list[CatalogRecord | None], *, fail_first: bool = False) -> None:
        self.records = records
        self.fail_first = fail_first
        self.random_calls = 0
        self.rebuild_calls = 0
        self.invalidated: list[str] = []

    def random_normal_image(self, *, rng: object) -> CatalogRecord | None:
        del rng
        self.random_calls += 1
        if self.fail_first:
            self.fail_first = False
            raise CatalogError("corrupt catalog")
        return self.records.pop(0) if self.records else None

    def read_verified_image(self, record: CatalogRecord, *, max_bytes: int) -> bytes:
        if record.generation_id in self.invalidated:
            raise CatalogValidationError("invalidated")
        data = record.image_path.read_bytes() if record.image_path is not None else b""
        if len(data) > max_bytes or len(data) != record.image_bytes:
            raise CatalogValidationError("size changed")
        if hashlib.sha256(data).hexdigest() != record.image_sha256:
            raise CatalogValidationError("hash changed")
        return data

    def invalidate(self, generation_id: str, reason: str) -> None:
        del reason
        self.invalidated.append(generation_id)

    def rebuild(self) -> object:
        self.rebuild_calls += 1
        return object()


def _catalog_record(path: Path, generation_id: str = "generation-1") -> CatalogRecord:
    data = path.read_bytes()
    return CatalogRecord(
        generation_id=generation_id,
        request_id="00000000-0000-0000-0000-000000000001",
        created_at_utc=NOW,
        operation="story",
        cat_identity=None,
        story_volume=1,
        metadata_path=path.with_suffix(".meta.json"),
        image_path=path,
        story_part_path=None,
        full_story_path=None,
        image_sha256=hashlib.sha256(data).hexdigest(),
        image_bytes=len(data),
        manifest_confirmed=True,
        source="sidecar",
        valid=True,
    )


def test_random_image_uses_catalog_without_consuming_generation_quota(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    image = tmp_path / "random.png"
    image.write_bytes(b"png-bytes")
    catalog = _RandomCatalog([_catalog_record(image)])
    harness.feature.catalog = catalog
    before = harness.account_state.read(harness.account_id).story_quota

    result = harness.feature.process(_event("/zufall"), harness.account_id)

    assert result is not None
    photos = [action for action in result.actions if isinstance(action, SendPhoto)]
    assert len(photos) == 1
    assert photos[0].data == b"png-bytes"
    assert catalog.random_calls == 1
    assert harness.account_state.read(harness.account_id).story_quota == before


def test_random_image_empty_catalog_is_brief_and_catalog_corruption_rebuilds_once(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    catalog = _RandomCatalog([None], fail_first=True)
    harness.feature.catalog = catalog

    result = harness.feature.process(_event("/zufall"), harness.account_id)

    assert result is not None
    assert catalog.rebuild_calls == 1
    assert catalog.random_calls == 2
    assert "noch kein" in _texts(result)[0].text


def test_random_image_invalidates_lost_record_and_retries_only_once(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    missing = tmp_path / "missing.png"
    missing.write_bytes(b"first")
    first = _catalog_record(missing, "generation-1")
    missing.unlink()
    valid_path = tmp_path / "valid.png"
    valid_path.write_bytes(b"second")
    second = _catalog_record(valid_path, "generation-2")
    catalog = _RandomCatalog([first, second])
    harness.feature.catalog = catalog

    result = harness.feature.process(_event("/zufall"), harness.account_id)

    assert result is not None
    assert catalog.invalidated == ["generation-1"]
    assert catalog.random_calls == 2
    assert [action.data for action in result.actions if isinstance(action, SendPhoto)] == [b"second"]


@pytest.mark.parametrize(
    "text",
    ["Wo ist dein Repo?", "Zeig das GitHub-Repository!", "ZEIG DEIN REPOSITORY"],
)
def test_repository_intent_accepts_only_allowlisted_free_text(tmp_path: Path, text: str) -> None:
    harness = _harness(tmp_path)

    result = harness.feature.process(_event(text), harness.account_id)

    assert repository_intent(text)
    assert result is not None
    reply = _texts(result)[0]
    assert harness.feature.config.repo_url in reply.text
    assert reply.buttons[0].url == harness.feature.config.repo_url


@pytest.mark.parametrize(
    "text",
    ["Ich arbeite in einem Repository.", "Wo ist dein Rehpo?", "Zeig GitHub Actions"],
)
def test_repository_intent_rejects_similar_nonmatching_text(text: str) -> None:
    assert repository_intent(text) is False


def test_configured_website_reply_uses_exact_validated_url(tmp_path: Path) -> None:
    harness = _harness(tmp_path, website_url="https://example.org/wirtel")

    result = harness.feature.process(_event("/webseite"), harness.account_id)

    assert result is not None
    reply = _texts(result)[0]
    assert "https://example.org/wirtel" in reply.text
    assert reply.buttons[0].url == "https://example.org/wirtel"


def test_help_is_full_copy_without_success_purr(tmp_path: Path) -> None:
    harness = _harness(tmp_path)

    result = harness.feature.process(_event("/help"), harness.account_id)

    assert result is not None
    assert _texts(result)[0].text == HELP_TEXT
    assert "sechs Storybilder" in HELP_TEXT
    assert "verschlüsselten Account-State" in HELP_TEXT
    assert _purrs(result) == []


def test_help_repo_and_missing_website_never_ask_for_petting(tmp_path: Path) -> None:
    harness = _harness(tmp_path, rng=lambda: 0.0, website_url=None)

    help_result = harness.feature.process(_event("/help"), harness.account_id)
    repo_result = harness.feature.process(_event("/repo"), harness.account_id)
    website_result = harness.feature.process(_event("/webseite"), harness.account_id)

    assert website_result is not None
    assert [action.text for action in _texts(website_result)] == [WEBSITE_MISSING_TEXT]
    for result in (help_result, repo_result, website_result):
        assert _purrs(result) == []
        assert _petting_questions(result) == []


def test_unknown_input_and_non_telegram_events_are_not_claimed(tmp_path: Path) -> None:
    harness = _harness(tmp_path)

    assert harness.feature.process(_event("/unbekannt"), harness.account_id) is None
    assert harness.feature.process(_event("freie Nachricht"), harness.account_id) is None
    assert harness.feature.process(_event("/menu", channel="signal"), harness.account_id) is None


@pytest.mark.parametrize(
    "command",
    [
        "/start",
        "/menu",
        "/bild",
        "/benachrichtigungen",
        "/story",
        "/zufall",
        "/geheimagent",
        "/webseite",
        "/cancel",
    ],
)
def test_private_commands_reject_group_use_without_success_purr(tmp_path: Path, command: str) -> None:
    harness = _harness(tmp_path)

    result = harness.feature.process(_event(command, chat_type="group", chat_id="-100"), harness.account_id)

    assert result is not None
    assert [action.text for action in _texts(result)] == ["Bitte privat."]
    assert _purrs(result) == []


def test_help_and_repo_remain_available_in_groups(tmp_path: Path) -> None:
    harness = _harness(tmp_path)

    help_result = harness.feature.process(_event("/help", chat_type="group", chat_id="-100"), harness.account_id)
    repo_result = harness.feature.process(_event("/repo", chat_type="group", chat_id="-100"), harness.account_id)

    assert help_result is not None
    assert repo_result is not None
    assert _texts(help_result)[0].text == HELP_TEXT
    repo_action = _texts(repo_result)[0]
    assert repo_action.buttons[0].url == GENERATOR_REPO_URL


def test_valid_mutating_input_gets_exactly_one_purr_and_cancel_clears_dialog(tmp_path: Path) -> None:
    harness = _harness(tmp_path)

    notifications = harness.feature.process(_event("/benachrichtigungen"), harness.account_id)
    no_dialog = harness.feature.process(_event("/cancel"), harness.account_id)
    harness.account_state.mutate(
        harness.account_id,
        lambda state: (
            replace(state, pending_dialog={"kind": "notifications", "step": "time"}),
            None,
        ),
    )
    cancelled = harness.feature.process(_event("/cancel"), harness.account_id)

    assert notifications is not None
    assert no_dialog is not None
    assert cancelled is not None
    assert len(_purrs(notifications)) == 1
    assert _purrs(no_dialog) == []
    assert len(_purrs(cancelled)) == 1
    assert harness.account_state.read(harness.account_id).pending_dialog is None


def test_notifications_activation_persists_restart_safe_local_time(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path)

    menu = harness.feature.process(_event("/benachrichtigungen"), harness.account_id)
    assert menu is not None
    assert [button.label for button in _texts(menu)[-1].buttons] == [
        "Aktivieren",
        "Ändern",
        "Status",
        "Deaktivieren",
    ]
    activate = _notification_token(menu, "Aktivieren")
    prompt = harness.feature.process(
        _event(activate, callback_query_id="cb-activate"),
        harness.account_id,
    )

    assert prompt is not None
    assert "HH:MM" in _texts(prompt)[0].text
    assert "Europe/Berlin" in _texts(prompt)[0].text
    assert harness.account_state.read(harness.account_id).pending_dialog == {
        "kind": "digest_time",
        "chat_id": "123",
        "expires_at_utc": (NOW + timedelta(minutes=15)).isoformat(),
        "mode": "activate",
        "subscription_version": 1,
    }

    confirmed = harness.feature.process(_event("08:30"), harness.account_id)

    assert confirmed is not None
    assert len(_purrs(confirmed)) == 1
    assert "08:30" in _texts(confirmed)[0].text
    persisted = WirtelprimpfAccountStateStore(harness.context.account_store).read(
        harness.account_id
    )
    assert persisted.pending_dialog is None
    assert persisted.subscription["enabled"] is True
    assert persisted.subscription["local_time"] == "08:30"
    assert persisted.subscription["version"] == 2


def test_notifications_invalid_time_keeps_dialog_without_purr(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    menu = harness.feature.process(_event("/benachrichtigungen"), harness.account_id)
    assert menu is not None
    activate = _notification_token(menu, "Aktivieren")
    assert (
        harness.feature.process(
            _event(activate, callback_query_id="cb-activate"),
            harness.account_id,
        )
        is not None
    )

    invalid = harness.feature.process(_event("8:7"), harness.account_id)

    assert invalid is not None
    assert "HH:MM" in _texts(invalid)[0].text
    assert _purrs(invalid) == []
    assert harness.account_state.read(harness.account_id).pending_dialog is not None


def test_notifications_status_and_deactivation_cancel_only_future_digest_jobs(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path)
    harness.account_state.mutate(
        harness.account_id,
        lambda state: (
            replace(
                state,
                subscription={
                    **state.subscription,
                    "enabled": True,
                    "local_time": "07:15",
                    "version": 4,
                },
            ),
            None,
        ),
    )
    for job_id in ("digest-future", "digest-running"):
        job = feature_module.WirtelprimpfJob(
            job_id=job_id,
            idempotency_key=job_id,
            kind="digest",
            due_at_utc=NOW.isoformat(),
            payload={"account_id": harness.account_id},
        )
        admission = harness.job_store.try_admit(
            job_id=job.job_id,
            idempotency_key=job.idempotency_key,
            capacity=8,
        )
        assert admission.status == "admitted"
        harness.job_store.finalize_admission(job)
    admitting = harness.job_store.try_admit(
        job_id="digest-admitting",
        idempotency_key="digest-admitting",
        capacity=8,
        kind="digest",
        payload={"account_id": harness.account_id, "subscription_version": 4},
    )
    assert admitting.status == "admitted"
    assert (
        harness.job_store.claim_next(
            worker_id="worker-1",
            now=NOW,
            lease_seconds=60,
        )
        is not None
    )

    menu = harness.feature.process(_event("/benachrichtigungen"), harness.account_id)
    assert menu is not None
    status = harness.feature.process(
        _event(_notification_token(menu, "Status"), callback_query_id="cb-status"),
        harness.account_id,
    )
    assert status is not None
    status_text = "\n".join(action.text for action in _texts(status))
    assert "07:15" in status_text
    assert "Europe/Berlin" in status_text
    assert "Nächster Termin" in status_text

    fresh_menu = harness.feature.process(
        _event("/benachrichtigungen"), harness.account_id
    )
    assert fresh_menu is not None
    disabled = harness.feature.process(
        _event(
            _notification_token(fresh_menu, "Deaktivieren"),
            callback_query_id="cb-disable",
        ),
        harness.account_id,
    )

    assert disabled is not None
    subscription = harness.account_state.read(harness.account_id).subscription
    assert subscription["enabled"] is False
    assert subscription["version"] == 5
    statuses = {job.job_id: job.status for job in harness.job_store.list_jobs()}
    assert sorted(statuses.values()) == ["cancelled", "cancelled", "running"]


def test_timezone_change_increments_subscription_version(tmp_path: Path) -> None:
    harness = _harness(tmp_path)

    updated = harness.account_state.set_timezone(harness.account_id, "UTC")

    assert updated.timezone == "UTC"
    assert updated.subscription["version"] == 2


def test_stale_notification_mutation_token_cannot_disable_newer_subscription(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path)
    menu = harness.feature.process(_event("/benachrichtigungen"), harness.account_id)
    assert menu is not None
    stale_disable = _notification_token(menu, "Deaktivieren")
    harness.account_state.mutate(
        harness.account_id,
        lambda state: (
            replace(
                state,
                subscription={
                    **state.subscription,
                    "enabled": True,
                    "local_time": "09:00",
                    "version": 2,
                },
            ),
            None,
        ),
    )

    result = harness.feature.process(
        _event(stale_disable, callback_query_id="cb-stale-disable"),
        harness.account_id,
    )

    assert result is not None
    assert EXPIRED_SELECTION_TEXT in "\n".join(action.text for action in _texts(result))
    subscription = harness.account_state.read(harness.account_id).subscription
    assert subscription["enabled"] is True
    assert subscription["version"] == 2


def test_callback_navigation_acks_schnurr_without_duplicate_chat_purr(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path)
    menu = harness.feature.process(_event("/menu"), harness.account_id)
    assert menu is not None
    token = next(
        button.text
        for button in _texts(menu)[0].buttons
        if button.label == "🔔 Benachrichtige mich automatisch"
    )

    result = harness.feature.process(
        _event(token, callback_query_id="cb-1", event_id="telegram:callback:cb-1"),
        harness.account_id,
    )

    assert result is not None
    assert result.actions[0] == AnswerCallbackQuery("cb-1", "Schnurr")
    assert _purrs(result) == []
    assert "Benachrichtig" in "\n".join(action.text for action in _texts(result))


def test_story_image_callback_has_one_acceptance_purr_total(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    menu = harness.feature.process(_event("/menu"), harness.account_id)
    assert menu is not None
    token = next(
        button.text
        for button in _texts(menu)[0].buttons
        if button.label == "🎨 Erzeuge ein neues Bild"
    )

    result = harness.feature.process(
        _event(token, callback_query_id="cb-story", event_id="telegram:callback:cb-story"),
        harness.account_id,
    )

    assert result is not None
    assert result.actions[0] == AnswerCallbackQuery("cb-story", "")
    assert [action.text for action in _texts(result)] == [
        "Schnurr … ich setze Morticia und Gomez in Bewegung."
    ]


def test_token_shaped_chat_message_without_callback_id_is_not_resolved_or_consumed(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    token = harness.callback_tokens.issue(
        account_id=harness.account_id,
        chat_id="123",
        action="menu.help",
        payload={},
        expires_at=NOW + timedelta(minutes=10),
        consume_once=True,
    )

    result = harness.feature.process(_event(token), harness.account_id)
    still_available = harness.callback_tokens.resolve_and_maybe_consume(
        account_id=harness.account_id,
        chat_id="123",
        callback_data=token,
        now=NOW,
    )

    assert result is None
    assert still_available.status == "resolved"
    assert still_available.action == "menu.help"


def test_invalid_callback_ends_spinner_without_success_purr(tmp_path: Path) -> None:
    harness = _harness(tmp_path, rng=lambda: 0.0)

    result = harness.feature.process(
        _event("wp1:" + ("z" * 22), callback_query_id="cb-expired"),
        harness.account_id,
    )

    assert result is not None
    assert result.actions[0] == AnswerCallbackQuery("cb-expired", "")
    assert [action.text for action in _texts(result)] == [EXPIRED_SELECTION_TEXT]
    assert _purrs(result) == []
    assert _petting_questions(result) == []


def test_real_expired_callback_ends_spinner_with_expiry_copy(tmp_path: Path) -> None:
    harness = _harness(tmp_path, rng=lambda: 0.0)
    token = harness.callback_tokens.issue(
        account_id=harness.account_id,
        chat_id="123",
        action="menu.story",
        payload={},
        expires_at=NOW + timedelta(minutes=1),
        consume_once=False,
    )
    harness.clock.current += timedelta(minutes=1)

    result = harness.feature.process(
        _event(token, callback_query_id="cb-expired-real"),
        harness.account_id,
    )

    assert result is not None
    assert result.actions[0] == AnswerCallbackQuery("cb-expired-real", "")
    assert [action.text for action in _texts(result)] == [EXPIRED_SELECTION_TEXT]
    assert _purrs(result) == []
    assert _petting_questions(result) == []


def test_unknown_resolved_action_fails_closed_without_success_dispatch(tmp_path: Path) -> None:
    harness = _harness(tmp_path, rng=lambda: 0.0)
    token = harness.callback_tokens.issue(
        account_id=harness.account_id,
        chat_id="123",
        action="menu.unknown",
        payload={},
        expires_at=NOW + timedelta(minutes=10),
        consume_once=True,
    )

    result = harness.feature.process(
        _event(token, callback_query_id="cb-unknown"),
        harness.account_id,
    )

    assert result is not None
    assert result.actions[0] == AnswerCallbackQuery("cb-unknown", "")
    assert [action.text for action in _texts(result)] == [EXPIRED_SELECTION_TEXT]
    assert _purrs(result) == []
    assert _petting_questions(result) == []


def test_petting_probability_and_seven_day_cooldown(tmp_path: Path) -> None:
    never = _harness(tmp_path / "never", rng=lambda: 0.99)
    eligible = _harness(tmp_path / "eligible", rng=lambda: 0.01)

    assert _petting_questions(never.feature.process(_event("/menu"), never.account_id)) == []
    first = eligible.feature.process(_event("/menu"), eligible.account_id)
    eligible.clock.current += timedelta(days=6)
    inside_cooldown = eligible.feature.process(_event("/menu"), eligible.account_id)
    eligible.clock.current += timedelta(days=1)
    after_cooldown = eligible.feature.process(_event("/menu"), eligible.account_id)

    assert len(_petting_questions(first)) == 1
    assert _petting_questions(inside_cooldown) == []
    assert len(_petting_questions(after_cooldown)) == 1
    assert eligible.account_state.read(eligible.account_id).petting["last_asked_at_utc"] == eligible.clock.current.isoformat()


def test_petting_cooldown_reservation_is_atomic_for_parallel_interactions(tmp_path: Path) -> None:
    barrier = threading.Barrier(2)

    def synchronized_rng() -> float:
        barrier.wait(timeout=5)
        return 0.01

    harness = _harness(tmp_path, rng=synchronized_rng)

    def process(index: int) -> object:
        return harness.feature.process(_event("/menu", event_id=f"telegram:{index}"), harness.account_id)

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(process, index) for index in range(2)]
        results = [future.result(timeout=10) for future in futures]

    assert sum(len(_petting_questions(result)) for result in results) == 1
    assert harness.account_state.read(harness.account_id).petting["last_asked_at_utc"] == NOW.isoformat()


def test_start_errors_digest_and_secret_deletion_never_ask_for_petting(tmp_path: Path) -> None:
    harness = _harness(tmp_path, rng=lambda: 0.0)

    start = harness.feature.process(_event("/start"), harness.account_id)
    error = harness.feature.process(
        _event("wp1:" + ("x" * 22), callback_query_id="cb-error"),
        harness.account_id,
    )
    internal_results = []
    for index, action in enumerate(("digest.deliver", "secret_agent.delete")):
        token = harness.callback_tokens.issue(
            account_id=harness.account_id,
            chat_id="123",
            action=action,
            payload={},
            expires_at=NOW + timedelta(minutes=10),
            consume_once=True,
        )
        internal_results.append(
            harness.feature.process(
                _event(token, callback_query_id=f"cb-{index}"),
                harness.account_id,
            )
        )

    assert _petting_questions(start) == []
    assert _petting_questions(error) == []
    assert all(_petting_questions(result) == [] for result in internal_results)


def test_telegram_commands_are_stable_ascii_names_with_german_descriptions(tmp_path: Path) -> None:
    harness = _harness(tmp_path)

    commands = harness.feature.telegram_commands()

    assert commands == (
        ("start", "Begrüßung und Einstieg"),
        ("menu", "Hauptmenü öffnen"),
        ("help", "Hilfe anzeigen"),
        ("bild", "Neues Storybild anfordern"),
        ("benachrichtigungen", "Tägliche Bilder verwalten"),
        ("story", "Gesamte Story ausgeben"),
        ("zufall", "Zufälliges Bild zeigen"),
        ("geheimagent", "Geheimagentenbild anfordern"),
        ("wirtelprimpf_daten_loeschen", "Meine Wirtelprimpf-Daten löschen"),
        ("repo", "Generatorcode zeigen"),
        ("webseite", "Webseite öffnen"),
        ("cancel", "Dialog abbrechen"),
    )
    assert all(re.fullmatch(r"[a-z0-9_]{1,32}", name) for name, _description in commands)


def test_feature_lifecycle_rebuilds_catalog_then_starts_and_stops_runner(tmp_path: Path) -> None:
    harness = _harness(tmp_path)

    harness.feature.start()
    harness.feature.stop()

    assert harness.lifecycle == ["catalog:rebuild", "runner:start", "runner:stop"]


def test_factory_returns_none_before_config_for_unsupported_instance_or_channel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _harness(tmp_path)

    def unexpected_config(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("unsupported feature context must not read Wirtelprimpf config")

    monkeypatch.setattr(feature_module.WirtelprimpfConfig, "from_env", classmethod(unexpected_config))

    assert build_wirtelprimpf_feature(replace(harness.context, instance_name="Demo")) is None
    assert build_wirtelprimpf_feature(replace(harness.context, channel="signal")) is None  # type: ignore[arg-type]


def test_factory_keeps_export_privacy_guard_when_feature_is_disabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _harness(tmp_path)
    route = "disabled-feature-route-secret"
    harness.context.account_store.write_agent_state(
        harness.account_id,
        {"wirtelprimpf": {"pending_dialog": {"chat_id": route}}},
    )
    monkeypatch.setattr(
        feature_module.WirtelprimpfConfig,
        "from_env",
        classmethod(lambda _cls, _instance_name, _env: WirtelprimpfConfig()),
    )

    feature = build_wirtelprimpf_feature(harness.context)

    assert feature is not None
    assert feature.status_lines(harness.account_id) == ()
    assert feature.telegram_commands() == ()
    assert feature.owned_agent_state_keys() == ("wirtelprimpf",)
    assert route not in repr(feature.account_export(harness.account_id).data)


def test_factory_wires_current_catalog_generator_and_runner_contracts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _harness(tmp_path)
    repo_path = tmp_path / "Wirtelprimpf-generator"
    archive_path = tmp_path / "archives" / "Wirtelprimpf-0001"
    config = WirtelprimpfConfig(
        enabled=True,
        repo_path=repo_path,
        repo_url=GENERATOR_REPO_URL,
        website_url=HUB_URL,
        worker_lease_seconds=1800,
    )
    job_store = object()
    catalog = object()
    generator_client = object()
    job_runner = RecordingRunner([])
    calls: dict[str, object] = {}

    monkeypatch.setattr(
        feature_module.WirtelprimpfConfig,
        "from_env",
        classmethod(lambda _cls, _instance_name, _env: config),
    )
    monkeypatch.setattr(
        feature_module.WirtelprimpfConfig,
        "validate_runtime_paths",
        lambda self: calls.setdefault("validated_config", self) and archive_path,
    )
    monkeypatch.setattr(
        feature_module.WirtelprimpfConfig,
        "active_archive_path",
        lambda _self: (_ for _ in ()).throw(
            AssertionError("feature must reuse the archive path returned by validation")
        ),
    )
    monkeypatch.setattr(
        feature_module.WirtelprimpfJobStore,
        "from_context",
        classmethod(lambda _cls, context: calls.setdefault("job_context", context) and job_store),
    )

    def build_catalog(repository_root: Path, database_path: Path) -> object:
        calls["catalog_args"] = (repository_root, database_path)
        return catalog

    def build_generator(received_config: WirtelprimpfConfig) -> object:
        calls["generator_config"] = received_config
        return generator_client

    def build_runner(**kwargs: object) -> object:
        calls["runner_kwargs"] = kwargs
        return job_runner

    monkeypatch.setattr(feature_module, "WirtelprimpfCatalog", build_catalog)
    monkeypatch.setattr(feature_module, "WirtelprimpfGeneratorClient", build_generator)
    monkeypatch.setattr(feature_module, "WirtelprimpfJobRunner", build_runner)

    feature = build_wirtelprimpf_feature(harness.context)

    assert isinstance(feature, WirtelprimpfFeature)
    assert feature.context is harness.context
    assert feature.config is config
    assert feature.job_store is job_store
    assert feature.catalog is catalog
    assert feature.job_runner is job_runner
    assert calls["validated_config"] is config
    assert calls["job_context"] is harness.context
    assert calls["catalog_args"] == (
        archive_path,
        harness.context.instance_dir / "data" / "runtime" / "wirtelprimpf" / "catalog.sqlite3",
    )
    assert calls["generator_config"] is config
    assert calls["runner_kwargs"] == {
        "job_store": job_store,
        "generator_client": generator_client,
        "slot": harness.context.adapter_slot,
        "lease_seconds": config.worker_lease_seconds,
        "catalog": catalog,
        "telegram_api": harness.context.api,
        "message_tracker": harness.context.message_tracker,
        "quota": feature.quota,
        "secret_agent_quota": feature.secret_agent_quota,
        "config": config,
    }
