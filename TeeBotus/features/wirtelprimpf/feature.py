from __future__ import annotations

import os
import random
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

from TeeBotus.adapters.telegram import telegram_update_callback_query_id
from TeeBotus.features.base import FeatureContext, FeatureResult
from TeeBotus.features.wirtelprimpf.callbacks import CallbackTokenStore
from TeeBotus.features.wirtelprimpf.catalog import WirtelprimpfCatalog
from TeeBotus.features.wirtelprimpf.config import WIRTELPRIMPF_INSTANCE_NAME, WirtelprimpfConfig
from TeeBotus.features.wirtelprimpf.copy import (
    EXPIRED_SELECTION_TEXT,
    HELP_TEXT,
    IMAGE_MENU_TEXT,
    MENU_TEXT,
    NO_DIALOG_TEXT,
    NOTIFICATIONS_MENU_TEXT,
    PETTING_QUESTION_TEXT,
    PRIVATE_ONLY_TEXT,
    PURR_TEXT,
    RANDOM_MENU_TEXT,
    REPO_TEXT,
    SECRET_AGENT_MENU_TEXT,
    START_TEXT,
    STORY_MENU_TEXT,
    WEBSITE_MISSING_TEXT,
    WEBSITE_TEXT,
)
from TeeBotus.features.wirtelprimpf.generator_client import WirtelprimpfGeneratorClient
from TeeBotus.features.wirtelprimpf.models import WirtelprimpfAccountState
from TeeBotus.features.wirtelprimpf.state import WirtelprimpfAccountStateStore, WirtelprimpfJobStore
from TeeBotus.features.wirtelprimpf.worker import WirtelprimpfJobRunner
from TeeBotus.runtime.actions import AnswerCallbackQuery, MessageButton, SendText
from TeeBotus.runtime.events import IncomingEvent


_MENU_TOKEN_TTL = timedelta(minutes=15)
_MENU_ACTION_COMMANDS = {
    "menu.image": "bild",
    "menu.notifications": "benachrichtigungen",
    "menu.story": "story",
    "menu.random": "zufall",
    "menu.secret_agent": "geheimagent",
    "menu.help": "help",
}
_PRIVATE_COMMANDS = frozenset(
    {
        "start",
        "menu",
        "bild",
        "benachrichtigungen",
        "story",
        "zufall",
        "geheimagent",
        "webseite",
        "cancel",
    }
)
_TELEGRAM_COMMANDS = (
    ("start", "Begrüßung und Einstieg"),
    ("menu", "Hauptmenü öffnen"),
    ("help", "Hilfe anzeigen"),
    ("bild", "Neues Storybild anfordern"),
    ("benachrichtigungen", "Tägliche Bilder verwalten"),
    ("story", "Gesamte Story ausgeben"),
    ("zufall", "Zufälliges Bild zeigen"),
    ("geheimagent", "Geheimagentenbild anfordern"),
    ("repo", "Generatorcode zeigen"),
    ("webseite", "Webseite öffnen"),
    ("cancel", "Dialog abbrechen"),
)


class WirtelprimpfFeature:
    name = "wirtelprimpf"

    def __init__(
        self,
        *,
        context: FeatureContext,
        config: WirtelprimpfConfig,
        account_state: WirtelprimpfAccountStateStore,
        callback_tokens: CallbackTokenStore,
        job_store: WirtelprimpfJobStore | object,
        catalog: WirtelprimpfCatalog | object,
        job_runner: WirtelprimpfJobRunner | object,
        clock: Callable[[], datetime] | None = None,
        rng: Callable[[], float] | None = None,
    ) -> None:
        self.context = context
        self.config = config
        self.account_state = account_state
        self.callback_tokens = callback_tokens
        self.job_store = job_store
        self.catalog = catalog
        self.job_runner = job_runner
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._rng = rng or random.random

    def start(self) -> None:
        self.catalog.rebuild()  # type: ignore[union-attr]
        self.job_runner.start()  # type: ignore[union-attr]

    def stop(self) -> None:
        self.job_runner.stop()  # type: ignore[union-attr]

    def status_lines(self, account_id: str) -> tuple[str, ...]:
        return ()

    def telegram_commands(self) -> tuple[tuple[str, str], ...]:
        return _TELEGRAM_COMMANDS

    def process(self, event: IncomingEvent, account_id: str) -> FeatureResult | None:
        if event.channel != "telegram":
            return None
        callback_query_id = _callback_query_id(event)
        if callback_query_id and event.text.startswith("wp1:"):
            return self._process_callback(event, account_id, callback_query_id)
        if event.text.startswith("wp1:"):
            return None
        command = _command_name(event.text)
        if command is None or command not in {name for name, _description in _TELEGRAM_COMMANDS}:
            return None
        if event.chat_type != "private" and command in _PRIVATE_COMMANDS:
            return FeatureResult((SendText(event.chat_id, PRIVATE_ONLY_TEXT),))
        now = _aware_utc(self._clock())
        actions, petting_eligible = self._command_actions(
            command,
            event,
            account_id,
            now,
            callback_navigation=False,
        )
        return FeatureResult(tuple(self._with_petting(actions, event.chat_id, account_id, now, petting_eligible)))

    def _process_callback(
        self,
        event: IncomingEvent,
        account_id: str,
        callback_query_id: str,
    ) -> FeatureResult:
        if event.chat_type != "private":
            return FeatureResult(
                (
                    AnswerCallbackQuery(callback_query_id),
                    SendText(event.chat_id, PRIVATE_ONLY_TEXT),
                )
            )
        now = _aware_utc(self._clock())
        resolution = self.callback_tokens.resolve_and_maybe_consume(
            account_id=account_id,
            chat_id=event.chat_id,
            callback_data=event.text,
            now=now,
        )
        command = _MENU_ACTION_COMMANDS.get(resolution.action or "") if resolution.status == "resolved" else None
        if command is None:
            return FeatureResult(
                (
                    AnswerCallbackQuery(callback_query_id),
                    SendText(event.chat_id, EXPIRED_SELECTION_TEXT),
                )
            )
        actions, petting_eligible = self._command_actions(
            command,
            event,
            account_id,
            now,
            callback_navigation=True,
        )
        actions = [AnswerCallbackQuery(callback_query_id, "Schnurr"), *actions]
        return FeatureResult(tuple(self._with_petting(actions, event.chat_id, account_id, now, petting_eligible)))

    def _command_actions(
        self,
        command: str,
        event: IncomingEvent,
        account_id: str,
        now: datetime,
        *,
        callback_navigation: bool,
    ) -> tuple[list[Any], bool]:
        if command == "start":
            return [self._menu_action(event.chat_id, account_id, now, START_TEXT)], False
        if command == "menu":
            return [self._menu_action(event.chat_id, account_id, now, MENU_TEXT)], True
        if command == "help":
            return [SendText(event.chat_id, HELP_TEXT)], False
        if command == "bild":
            return [SendText(event.chat_id, IMAGE_MENU_TEXT)], True
        if command == "benachrichtigungen":
            actions = [SendText(event.chat_id, NOTIFICATIONS_MENU_TEXT)]
            if not callback_navigation:
                actions.insert(0, SendText(event.chat_id, PURR_TEXT))
            return actions, True
        if command == "story":
            return [SendText(event.chat_id, STORY_MENU_TEXT)], True
        if command == "zufall":
            return [SendText(event.chat_id, RANDOM_MENU_TEXT)], True
        if command == "geheimagent":
            return [SendText(event.chat_id, SECRET_AGENT_MENU_TEXT)], True
        if command == "repo":
            return [
                SendText(
                    event.chat_id,
                    REPO_TEXT,
                    buttons=(MessageButton("🐙 Repo", url=self.config.repo_url),),
                )
            ], False
        if command == "webseite":
            if self.config.website_url is None:
                return [SendText(event.chat_id, WEBSITE_MISSING_TEXT)], False
            return [
                SendText(
                    event.chat_id,
                    WEBSITE_TEXT,
                    buttons=(MessageButton("🌐 Webseite", url=self.config.website_url),),
                )
            ], False
        if command == "cancel":
            cancelled = self.account_state.mutate(account_id, _cancel_pending_dialog)
            if not cancelled:
                return [SendText(event.chat_id, NO_DIALOG_TEXT)], False
            return [SendText(event.chat_id, f"{PURR_TEXT} Dialog abgebrochen.")], True
        raise ValueError(f"unsupported Wirtelprimpf command: {command}")

    def _menu_action(self, chat_id: str, account_id: str, now: datetime, text: str) -> SendText:
        def token(label: str, action: str) -> MessageButton:
            return MessageButton(
                label,
                self.callback_tokens.issue(
                    account_id=account_id,
                    chat_id=chat_id,
                    action=action,
                    payload={},
                    expires_at=now + _MENU_TOKEN_TTL,
                    consume_once=False,
                ),
            )

        buttons = [
            token("🎨 Erzeuge ein neues Bild", "menu.image"),
            token("🔔 Benachrichtige mich automatisch", "menu.notifications"),
            token("📚 Gesamte Story ausgeben", "menu.story"),
            token("🎲 Zufälliges Bild", "menu.random"),
            token("🕵️ Geheimagent", "menu.secret_agent"),
            MessageButton("🐙 Zeige Repo", url=self.config.repo_url),
        ]
        if self.config.website_url is not None:
            buttons.append(MessageButton("🌐 Zeige Webseite", url=self.config.website_url))
        buttons.append(token("❓ Hilfe", "menu.help"))
        return SendText(chat_id, text, buttons=tuple(buttons))

    def _with_petting(
        self,
        actions: list[Any],
        chat_id: str,
        account_id: str,
        now: datetime,
        eligible: bool,
    ) -> list[Any]:
        if not eligible or self._rng() >= self.config.petting_probability:
            return actions
        reserved = self.account_state.reserve_petting_prompt(
            account_id,
            now=now,
            cooldown=timedelta(days=self.config.petting_cooldown_days),
        )
        if reserved:
            actions.append(SendText(chat_id, PETTING_QUESTION_TEXT))
        return actions


def build_wirtelprimpf_feature(context: FeatureContext) -> WirtelprimpfFeature | None:
    if context.instance_name != WIRTELPRIMPF_INSTANCE_NAME or context.channel != "telegram":
        return None
    config = WirtelprimpfConfig.from_env(context.instance_name, os.environ)
    if not config.enabled:
        return None
    config.validate_runtime_paths()
    assert config.repo_path is not None
    account_state = WirtelprimpfAccountStateStore(context.account_store)

    def clock() -> datetime:
        return datetime.now(timezone.utc)

    callback_tokens = CallbackTokenStore(account_state, clock=clock)
    job_store = WirtelprimpfJobStore.from_context(context)
    runtime_dir = context.instance_dir / "data" / "runtime" / "wirtelprimpf"
    catalog = WirtelprimpfCatalog(config.repo_path, runtime_dir / "catalog.sqlite3")
    generator_client = WirtelprimpfGeneratorClient(config)
    job_runner = WirtelprimpfJobRunner(
        job_store=job_store,
        generator_client=generator_client,
        slot=context.adapter_slot,
        lease_seconds=config.worker_lease_seconds,
        catalog=catalog,
        telegram_api=context.api,
        message_tracker=context.message_tracker,
    )
    return WirtelprimpfFeature(
        context=context,
        config=config,
        account_state=account_state,
        callback_tokens=callback_tokens,
        job_store=job_store,
        catalog=catalog,
        job_runner=job_runner,
        clock=clock,
    )


def _callback_query_id(event: IncomingEvent) -> str:
    if not isinstance(event.raw, dict):
        return ""
    return telegram_update_callback_query_id(event.raw)


def _command_name(text: str) -> str | None:
    stripped = str(text or "").strip()
    if not stripped.startswith("/"):
        return None
    token = stripped.split(maxsplit=1)[0][1:]
    command = token.split("@", maxsplit=1)[0].casefold()
    return command or None


def _cancel_pending_dialog(state: WirtelprimpfAccountState) -> tuple[WirtelprimpfAccountState, bool]:
    if state.pending_dialog is None:
        return state, False
    return replace(state, pending_dialog=None), True


def _aware_utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Wirtelprimpf feature clock must be timezone-aware")
    return value.astimezone(timezone.utc)
