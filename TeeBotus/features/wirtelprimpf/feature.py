from __future__ import annotations

import math
import os
import random
import re
import unicodedata
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast
from uuid import NAMESPACE_URL, uuid4, uuid5
from random import SystemRandom
from zoneinfo import ZoneInfo

from TeeBotus.adapters.telegram import telegram_update_callback_query_id
from TeeBotus.features.base import FeatureAccountExport, FeatureContext, FeatureResult
from TeeBotus.features.wirtelprimpf.callbacks import CallbackTokenStore
from TeeBotus.features.wirtelprimpf.catalog import (
    CatalogError,
    CatalogValidationError,
    WirtelprimpfCatalog,
)
from TeeBotus.features.wirtelprimpf.config import WIRTELPRIMPF_INSTANCE_NAME, WirtelprimpfConfig
from TeeBotus.features.wirtelprimpf.copy import (
    EXPIRED_SELECTION_TEXT,
    HELP_TEXT,
    MENU_TEXT,
    NO_DIALOG_TEXT,
    NOTIFICATIONS_INVALID_TIME_TEXT,
    NOTIFICATIONS_MENU_TEXT,
    NOTIFICATIONS_TIME_PROMPT,
    PETTING_QUESTION_TEXT,
    PRIVATE_ONLY_TEXT,
    PURR_TEXT,
    RANDOM_CAPTION,
    RANDOM_EMPTY_TEXT,
    RANDOM_UNAVAILABLE_TEXT,
    REPO_TEXT,
    SECRET_BUSY_TEXT,
    SECRET_AGENT_MENU_TEXT,
    START_TEXT,
    STORY_EMPTY_TEXT,
    STORY_EXPORT_ACCEPTED_TEXT,
    STORY_MENU_TEXT,
    STORY_UNAVAILABLE_TEXT,
    WEBSITE_MISSING_TEXT,
    WEBSITE_TEXT,
)
from TeeBotus.features.wirtelprimpf.exports import (
    StoryExportError,
    parse_story_volume_id,
    story_page,
    story_volume_roman,
)
from TeeBotus.features.wirtelprimpf.generator_client import WirtelprimpfGeneratorClient
from TeeBotus.features.wirtelprimpf.models import (
    GeneratorCat,
    GeneratorRequest,
    WirtelprimpfAccountState,
    WirtelprimpfJob,
)
from TeeBotus.features.wirtelprimpf.quota import SecretAgentQuotaService, StoryQuotaService
from TeeBotus.features.wirtelprimpf.scheduling import (
    DigestSubscription,
    SchedulingError,
    next_subscription_run,
    parse_local_time,
)
from TeeBotus.features.wirtelprimpf.status import (
    build_wirtelprimpf_account_export,
    build_wirtelprimpf_status,
)
from TeeBotus.features.wirtelprimpf.state import (
    WIRTELPRIMPF_STATE_KEY,
    WirtelprimpfAccountStateStore,
    WirtelprimpfJobStore,
    delete_wirtelprimpf_account_data,
    recover_wirtelprimpf_account_data_deletions,
)
from TeeBotus.features.wirtelprimpf.worker import WirtelprimpfJobRunner
from TeeBotus.runtime.actions import AnswerCallbackQuery, MessageButton, SendPhoto, SendText
from TeeBotus.runtime.events import IncomingEvent


_MENU_TOKEN_TTL = timedelta(minutes=15)
_ADMISSION_LEASE_SECONDS = 300
_STORY_ACCEPTED_TEXT = "Schnurr … ich setze Morticia und Gomez in Bewegung."
_SECRET_AGENT_ACCEPTED_TEXT = "Schnurr. Geheimagent ist unterwegs."
_QUEUE_FULL_TEXT = "Miau. Die Zeichenstube ist gerade voll. Versuche es später erneut."
_REPOSITORY_INTENTS = frozenset(
    {
        "wo ist dein repo",
        "wo ist dein repository",
        "zeig dein repo",
        "zeig dein repository",
        "zeig das github repository",
    }
)
_IMAGE_CONTENT_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
_MENU_ACTION_COMMANDS = {
    "menu.image": "bild",
    "menu.notifications": "benachrichtigungen",
    "menu.story": "story",
    "menu.random": "zufall",
    "menu.secret_agent": "geheimagent",
    "menu.data_delete": "wirtelprimpf_daten_loeschen",
    "menu.help": "help",
}
_NOTIFICATION_ACTIONS = frozenset(
    {
        "notifications.activate",
        "notifications.change",
        "notifications.status",
        "notifications.disable",
    }
)
_STORY_ACTIONS = frozenset({"story.page", "story.select", "story.export"})
_SECRET_AGENT_ACTIONS = frozenset({"secret_agent.generate"})
_DATA_DELETE_ACTIONS = frozenset({"data_delete.confirm", "data_delete.cancel"})
_PRIVATE_COMMANDS = frozenset(
    {
        "start",
        "menu",
        "bild",
        "benachrichtigungen",
        "story",
        "zufall",
        "geheimagent",
        "wirtelprimpf_daten_loeschen",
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
    ("wirtelprimpf_daten_loeschen", "Meine Wirtelprimpf-Daten löschen"),
    ("repo", "Generatorcode zeigen"),
    ("webseite", "Webseite öffnen"),
    ("cancel", "Dialog abbrechen"),
)


class WirtelprimpfPrivacyGuard:
    """Keep feature-owned state private while interactive behavior is disabled."""

    name = "wirtelprimpf"

    def __init__(self, context: FeatureContext) -> None:
        self.context = context

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def process(self, event: IncomingEvent, account_id: str) -> FeatureResult | None:
        return None

    def status_lines(self, account_id: str) -> tuple[str, ...]:
        return ()

    def telegram_commands(self) -> tuple[tuple[str, str], ...]:
        return ()

    def owned_agent_state_keys(self) -> tuple[str, ...]:
        return (WIRTELPRIMPF_STATE_KEY,)

    def account_export(self, account_id: str) -> FeatureAccountExport:
        return build_wirtelprimpf_account_export(
            self.context.account_store,
            account_id,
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
        quota: StoryQuotaService,
        secret_agent_quota: SecretAgentQuotaService,
        catalog: WirtelprimpfCatalog | object,
        job_runner: WirtelprimpfJobRunner | object,
        clock: Callable[[], datetime] | None = None,
        rng: Callable[[], float] | None = None,
        catalog_rng: Any | None = None,
        secret_agent_rng: Any | None = None,
    ) -> None:
        self.context = context
        self.config = config
        self.account_state = account_state
        self.callback_tokens = callback_tokens
        self.job_store = job_store
        self.quota = quota
        self.secret_agent_quota = secret_agent_quota
        self.catalog = catalog
        self.job_runner = job_runner
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._rng = rng or random.random
        self._catalog_rng = catalog_rng or SystemRandom()
        self._secret_agent_rng = secret_agent_rng or SystemRandom()

    def start(self) -> None:
        recover_wirtelprimpf_account_data_deletions(
            self.context.account_store,
            cast(WirtelprimpfJobStore, self.job_store),
        )
        self.catalog.rebuild()  # type: ignore[union-attr]
        self.job_runner.start()  # type: ignore[union-attr]

    def stop(self) -> None:
        self.job_runner.stop()  # type: ignore[union-attr]

    def status_lines(self, account_id: str) -> tuple[str, ...]:
        status = build_wirtelprimpf_status(
            self.config,
            account_store=self.context.account_store,
            job_store=cast(WirtelprimpfJobStore, self.job_store),
            catalog=cast(WirtelprimpfCatalog, self.catalog),
            generator_client=cast(
                WirtelprimpfGeneratorClient,
                getattr(self.job_runner, "generator_client", object()),
            ),
            worker_lock_path=cast(
                Path | None,
                getattr(self.job_runner, "worker_lock_path", None),
            ),
            now=_aware_utc(self._clock()),
        )
        return ("[Wirtelprimpf]", *status.render().splitlines())

    def telegram_commands(self) -> tuple[tuple[str, str], ...]:
        return _TELEGRAM_COMMANDS

    def owned_agent_state_keys(self) -> tuple[str, ...]:
        return (WIRTELPRIMPF_STATE_KEY,)

    def account_export(self, account_id: str) -> FeatureAccountExport:
        return build_wirtelprimpf_account_export(
            self.context.account_store,
            account_id,
        )

    def process(self, event: IncomingEvent, account_id: str) -> FeatureResult | None:
        if event.channel != "telegram":
            return None
        callback_query_id = _callback_query_id(event)
        if callback_query_id and event.text.startswith("wp1:"):
            return self._process_callback(event, account_id, callback_query_id)
        if event.text.startswith("wp1:"):
            return None
        if repository_intent(event.text):
            return FeatureResult(tuple(self._repo_actions(event.chat_id)))
        command = _command_name(event.text)
        if command is None:
            if event.chat_type == "private":
                dialog_result = self._process_dialog_input(
                    event, account_id, _aware_utc(self._clock())
                )
                if dialog_result is not None:
                    return dialog_result
            return None
        if command not in {name for name, _description in _TELEGRAM_COMMANDS}:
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
        action = resolution.action or "" if resolution.status == "resolved" else ""
        command = _MENU_ACTION_COMMANDS.get(action)
        if (
            command is None
            and action not in _NOTIFICATION_ACTIONS
            and action not in _STORY_ACTIONS
            and action not in _SECRET_AGENT_ACTIONS
            and action not in _DATA_DELETE_ACTIONS
        ):
            return FeatureResult(
                (
                    AnswerCallbackQuery(callback_query_id),
                    SendText(event.chat_id, EXPIRED_SELECTION_TEXT),
                )
            )
        if action in _NOTIFICATION_ACTIONS:
            actions = self._notification_callback_actions(
                action,
                event,
                account_id,
                now,
                _subscription_version(resolution.payload),
            )
            return FeatureResult(
                (AnswerCallbackQuery(callback_query_id, "Schnurr"), *actions)
            )
        if action in _STORY_ACTIONS:
            actions = self._story_callback_actions(
                action,
                resolution.payload,
                event,
                account_id,
                now,
            )
            ack_text = ""
            if action != "story.export" and not any(
                isinstance(item, SendText)
                and item.text in {EXPIRED_SELECTION_TEXT, STORY_UNAVAILABLE_TEXT}
                for item in actions
            ):
                ack_text = "Schnurr"
            return FeatureResult((AnswerCallbackQuery(callback_query_id, ack_text), *actions))
        if action in _SECRET_AGENT_ACTIONS:
            actions = self._secret_agent_callback_actions(
                resolution.payload,
                event,
                account_id,
                now,
            )
            return FeatureResult((AnswerCallbackQuery(callback_query_id), *actions))
        if action in _DATA_DELETE_ACTIONS:
            actions = self._data_delete_callback_actions(
                action,
                resolution.payload,
                account_id,
                event.chat_id,
            )
            return FeatureResult((AnswerCallbackQuery(callback_query_id), *actions))
        assert command is not None
        actions, petting_eligible = self._command_actions(
            command,
            event,
            account_id,
            now,
            callback_navigation=True,
        )
        ack_text = "" if command == "bild" else "Schnurr"
        if command == "story" and any(
            isinstance(item, SendText) and item.text == STORY_UNAVAILABLE_TEXT
            for item in actions
        ):
            ack_text = ""
        actions = [AnswerCallbackQuery(callback_query_id, ack_text), *actions]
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
            return self._admit_story_image(event, account_id, now), False
        if command == "benachrichtigungen":
            actions = [self._notifications_action(event.chat_id, account_id, now)]
            if not callback_navigation:
                actions.insert(0, SendText(event.chat_id, PURR_TEXT))
            return actions, True
        if command == "story":
            return [self._story_page_action(event.chat_id, account_id, now, 0)], True
        if command == "zufall":
            return self._random_image_actions(event.chat_id), True
        if command == "geheimagent":
            return [self._secret_agent_menu_action(event.chat_id, account_id, now)], True
        if command == "wirtelprimpf_daten_loeschen":
            return [self._data_delete_confirmation_action(event.chat_id, account_id, now)], False
        if command == "repo":
            return self._repo_actions(event.chat_id), False
        if command == "webseite":
            return self._website_actions(event.chat_id), False
        if command == "cancel":
            cancelled = self.account_state.mutate(account_id, _cancel_pending_dialog)
            if not cancelled:
                return [SendText(event.chat_id, NO_DIALOG_TEXT)], False
            return [SendText(event.chat_id, f"{PURR_TEXT} Dialog abgebrochen.")], True
        raise ValueError(f"unsupported Wirtelprimpf command: {command}")

    def _story_page_action(
        self,
        chat_id: str,
        account_id: str,
        now: datetime,
        page_number: int,
    ) -> SendText:
        try:
            volumes = tuple(self.catalog.story_volumes())  # type: ignore[union-attr]
            page = story_page(volumes, page_number)
        except AttributeError:
            volumes = ()
            page = story_page(volumes, 0)
        except (CatalogError, StoryExportError):
            return SendText(chat_id, STORY_UNAVAILABLE_TEXT)
        if not page.entries:
            return SendText(chat_id, f"{STORY_MENU_TEXT}\n{STORY_EMPTY_TEXT}")

        def token(label: str, action: str, payload: dict[str, object]) -> MessageButton:
            return MessageButton(
                label,
                self.callback_tokens.issue(
                    account_id=account_id,
                    chat_id=chat_id,
                    action=action,
                    payload=payload,
                    expires_at=now + _MENU_TOKEN_TTL,
                    consume_once=False,
                ),
            )

        buttons = [
            token(
                f"Band {story_volume_roman(entry.volume.volume)}: {entry.volume.title} "
                f"({'aktiv' if entry.status == 'active' else 'abgeschlossen'})",
                "story.select",
                {"volume_id": entry.volume_id},
            )
            for entry in page.entries
        ]
        if page.has_previous:
            buttons.append(token("Zurück", "story.page", {"page": page.page - 1}))
        if page.has_next:
            buttons.append(token("Weiter", "story.page", {"page": page.page + 1}))
        return SendText(
            chat_id,
            f"{STORY_MENU_TEXT}\nSeite {page.page + 1}/{page.total_pages}",
            buttons=tuple(buttons),
        )

    def _story_callback_actions(
        self,
        action: str,
        payload: dict[str, Any] | None,
        event: IncomingEvent,
        account_id: str,
        now: datetime,
    ) -> list[Any]:
        if action == "story.page":
            if not isinstance(payload, dict) or set(payload) != {"page"}:
                return [SendText(event.chat_id, EXPIRED_SELECTION_TEXT)]
            page_number = payload["page"]
            if isinstance(page_number, bool) or not isinstance(page_number, int):
                return [SendText(event.chat_id, EXPIRED_SELECTION_TEXT)]
            return [self._story_page_action(event.chat_id, account_id, now, page_number)]
        if not isinstance(payload, dict):
            return [SendText(event.chat_id, EXPIRED_SELECTION_TEXT)]
        expected_fields = {"volume_id"} if action == "story.select" else {"volume_id", "with_images"}
        if set(payload) != expected_fields:
            return [SendText(event.chat_id, EXPIRED_SELECTION_TEXT)]
        volume_id = payload.get("volume_id")
        if not isinstance(volume_id, str):
            return [SendText(event.chat_id, EXPIRED_SELECTION_TEXT)]
        try:
            volume_number = parse_story_volume_id(volume_id)
            volumes = tuple(self.catalog.story_volumes())  # type: ignore[union-attr]
        except (AttributeError, CatalogError, StoryExportError, TypeError):
            return [SendText(event.chat_id, STORY_UNAVAILABLE_TEXT)]
        volume = next((item for item in volumes if item.volume == volume_number), None)
        if volume is None:
            return [SendText(event.chat_id, STORY_UNAVAILABLE_TEXT)]
        if action == "story.select":
            def token(label: str, with_images: bool) -> MessageButton:
                return MessageButton(
                    label,
                    self.callback_tokens.issue(
                        account_id=account_id,
                        chat_id=event.chat_id,
                        action="story.export",
                        payload={"volume_id": volume_id, "with_images": with_images},
                        expires_at=now + _MENU_TOKEN_TTL,
                        consume_once=True,
                    ),
                )

            return [
                SendText(
                    event.chat_id,
                    f"Band {story_volume_roman(volume.volume)}: {volume.title}",
                    buttons=(token("Ohne Bilder", False), token("Mit Bildern", True)),
                )
            ]
        with_images = payload.get("with_images")
        if not isinstance(with_images, bool):
            return [SendText(event.chat_id, EXPIRED_SELECTION_TEXT)]
        return self._admit_story_export(
            event,
            account_id,
            now,
            volume_id=volume_id,
            with_images=with_images,
        )

    def _admit_story_export(
        self,
        event: IncomingEvent,
        account_id: str,
        now: datetime,
        *,
        volume_id: str,
        with_images: bool,
    ) -> list[Any]:
        if not isinstance(self.job_store, WirtelprimpfJobStore):
            raise RuntimeError("Wirtelprimpf story export admission requires a job store")
        job_id = f"story-export-{uuid5(NAMESPACE_URL, f'wirtelprimpf-story-export:{event.event_id}').hex}"
        job_payload = {
            "account_id": account_id,
            "chat_id": event.chat_id,
            "identity_key": event.identity_key,
            "adapter_slot": event.adapter_slot,
            "volume_id": volume_id,
            "with_images": with_images,
        }
        admission = self.job_store.try_admit(
            job_id=job_id,
            idempotency_key=event.event_id,
            capacity=self.config.queue_capacity,
            kind="story_export",
            payload=job_payload,
            now=now,
            admission_lease_seconds=_ADMISSION_LEASE_SECONDS,
        )
        if admission.status == "full":
            return [SendText(event.chat_id, _QUEUE_FULL_TEXT)]
        owns_admission = admission.status == "admitted"
        canonical_job_id = admission.job_id if owns_admission else admission.existing_job_id
        if canonical_job_id is None:
            raise RuntimeError("Wirtelprimpf admission returned no job ID")
        placeholder = self.job_store.get(canonical_job_id)
        if not owns_admission and placeholder.status != "admitting":
            return []
        try:
            self.job_store.finalize_admission(
                WirtelprimpfJob(
                    job_id=canonical_job_id,
                    idempotency_key=event.event_id,
                    kind="story_export",
                    created_at_utc=placeholder.created_at_utc,
                    due_at_utc=now.isoformat(),
                    payload=job_payload,
                )
            )
        except Exception:
            if owns_admission:
                self.job_store.cancel_admission(
                    canonical_job_id,
                    "story export admission finalization failed",
                )
            raise
        self.job_runner.wake()  # type: ignore[union-attr]
        return [SendText(event.chat_id, STORY_EXPORT_ACCEPTED_TEXT)]

    def _notifications_action(
        self,
        chat_id: str,
        account_id: str,
        now: datetime,
    ) -> SendText:
        subscription_version = int(
            self.account_state.read(account_id).subscription["version"]
        )

        def token(label: str, action: str) -> MessageButton:
            return MessageButton(
                label,
                self.callback_tokens.issue(
                    account_id=account_id,
                    chat_id=chat_id,
                    action=action,
                    payload={"subscription_version": subscription_version},
                    expires_at=now + _MENU_TOKEN_TTL,
                    consume_once=True,
                ),
            )

        return SendText(
            chat_id,
            NOTIFICATIONS_MENU_TEXT,
            buttons=(
                token("Aktivieren", "notifications.activate"),
                token("Ändern", "notifications.change"),
                token("Status", "notifications.status"),
                token("Deaktivieren", "notifications.disable"),
            ),
        )

    def _notification_callback_actions(
        self,
        action: str,
        event: IncomingEvent,
        account_id: str,
        now: datetime,
        expected_version: int | None,
    ) -> list[Any]:
        if action in {"notifications.activate", "notifications.change"}:
            if expected_version is None:
                return [SendText(event.chat_id, EXPIRED_SELECTION_TEXT)]
            mode = action.rsplit(".", maxsplit=1)[1]

            def open_dialog(
                state: WirtelprimpfAccountState,
            ) -> tuple[
                WirtelprimpfAccountState,
                WirtelprimpfAccountState | None,
            ]:
                if state.subscription["version"] != expected_version:
                    return state, None
                updated = replace(
                    state,
                    pending_dialog={
                        "kind": "digest_time",
                        "chat_id": event.chat_id,
                        "expires_at_utc": (now + _MENU_TOKEN_TTL).isoformat(),
                        "mode": mode,
                        "subscription_version": expected_version,
                    },
                )
                return updated, updated

            state = self.account_state.mutate(account_id, open_dialog)
            if state is None:
                return [SendText(event.chat_id, EXPIRED_SELECTION_TEXT)]
            return [
                SendText(
                    event.chat_id,
                    NOTIFICATIONS_TIME_PROMPT.format(timezone=state.timezone),
                )
            ]
        if action == "notifications.status":
            state = self.account_state.read(account_id)
            subscription = _digest_subscription(state)
            status = "aktiv" if subscription.enabled else "deaktiviert"
            next_run = "—"
            if subscription.enabled and subscription.paused_reason is None:
                next_run = (
                    next_subscription_run(subscription, now)
                    .astimezone(ZoneInfo(state.timezone))
                    .strftime("%Y-%m-%d %H:%M %Z")
                )
            paused = subscription.paused_reason or "nein"
            return [
                SendText(
                    event.chat_id,
                    "\n".join(
                        (
                            f"Status: {status}",
                            f"Uhrzeit: {state.subscription['local_time']}",
                            f"Zeitzone: {state.timezone}",
                            f"Nächster Termin: {next_run}",
                            f"Pausiert: {paused}",
                        )
                    ),
                )
            ]
        if action == "notifications.disable":
            if expected_version is None:
                return [SendText(event.chat_id, EXPIRED_SELECTION_TEXT)]

            def disable(
                state: WirtelprimpfAccountState,
            ) -> tuple[WirtelprimpfAccountState, bool]:
                if state.subscription["version"] != expected_version:
                    return state, False
                subscription = dict(state.subscription)
                subscription.update(
                    enabled=False,
                    paused_reason=None,
                    version=int(subscription["version"]) + 1,
                )
                return replace(
                    state, subscription=subscription, pending_dialog=None
                ), True

            if not self.account_state.mutate(account_id, disable):
                return [SendText(event.chat_id, EXPIRED_SELECTION_TEXT)]
            cancel = getattr(self.job_store, "cancel_pending_digest_jobs", None)
            if callable(cancel):
                cancel(account_id, "digest subscription disabled")
            return [SendText(event.chat_id, "Benachrichtigungen deaktiviert.")]
        raise ValueError(f"unsupported notification action: {action}")

    def _process_dialog_input(
        self,
        event: IncomingEvent,
        account_id: str,
        now: datetime,
    ) -> FeatureResult | None:
        state = self.account_state.read(account_id)
        pending = state.pending_dialog
        if not isinstance(pending, dict) or pending.get("kind") != "digest_time":
            return None
        try:
            expires_at = datetime.fromisoformat(str(pending.get("expires_at_utc")))
            expires_at = _aware_utc(expires_at)
        except (TypeError, ValueError):
            self.account_state.mutate(
                account_id, lambda current: _clear_dialog(current, pending)
            )
            return None
        if pending.get("chat_id") != event.chat_id or expires_at <= now:
            if expires_at <= now:
                self.account_state.mutate(
                    account_id, lambda current: _clear_dialog(current, pending)
                )
            return None
        try:
            local_time = parse_local_time(event.text.strip())
        except SchedulingError:
            return FeatureResult(
                (SendText(event.chat_id, NOTIFICATIONS_INVALID_TIME_TEXT),)
            )
        canonical = local_time.strftime("%H:%M")

        def persist(
            current: WirtelprimpfAccountState,
        ) -> tuple[WirtelprimpfAccountState, bool]:
            if current.pending_dialog != pending:
                return current, False
            if current.subscription["version"] != pending.get(
                "subscription_version"
            ):
                return replace(current, pending_dialog=None), False
            subscription = dict(current.subscription)
            subscription.update(
                enabled=True,
                local_time=canonical,
                paused_reason=None,
                version=int(subscription["version"]) + 1,
            )
            return replace(
                current, subscription=subscription, pending_dialog=None
            ), True

        if not self.account_state.mutate(account_id, persist):
            return FeatureResult((SendText(event.chat_id, EXPIRED_SELECTION_TEXT),))
        updated = self.account_state.read(account_id)
        next_run = (
            next_subscription_run(_digest_subscription(updated), now)
            .astimezone(ZoneInfo(updated.timezone))
            .strftime("%Y-%m-%d %H:%M %Z")
        )
        return FeatureResult(
            (
                SendText(
                    event.chat_id,
                    f"{PURR_TEXT} Tägliches Bild um {canonical}. Nächster Termin: {next_run}.",
                ),
            )
        )

    def _admit_story_image(
        self,
        event: IncomingEvent,
        account_id: str,
        now: datetime,
    ) -> list[Any]:
        if not isinstance(self.job_store, WirtelprimpfJobStore):
            raise RuntimeError("Wirtelprimpf story admission requires a job store")
        job_id = f"story-{uuid5(NAMESPACE_URL, f'wirtelprimpf-job:{event.event_id}').hex}"
        admission = self.job_store.try_admit(
            job_id=job_id,
            idempotency_key=event.event_id,
            capacity=self.config.queue_capacity,
            payload={"account_id": account_id},
            now=now,
            admission_lease_seconds=_ADMISSION_LEASE_SECONDS,
        )
        if admission.status == "full":
            return [SendText(event.chat_id, _QUEUE_FULL_TEXT)]

        owns_admission = admission.status == "admitted"
        canonical_job_id = admission.job_id if owns_admission else admission.existing_job_id
        if canonical_job_id is None:
            raise RuntimeError("Wirtelprimpf admission returned no job ID")
        placeholder = self.job_store.get(canonical_job_id)
        if not owns_admission and placeholder.status != "admitting":
            return []

        decision = self.quota.reserve(
            account_id,
            idempotency_key=event.event_id,
            now=now,
        )
        if not decision.allowed:
            if owns_admission:
                self.job_store.cancel_admission(canonical_job_id, "story quota denied")
            return [SendText(event.chat_id, _quota_denied_text(decision.next_allowed_at, now))]

        request_id = str(uuid5(NAMESPACE_URL, f"wirtelprimpf-request:{canonical_job_id}"))
        request = GeneratorRequest(
            schema_version=1,
            request_id=request_id,
            operation="story",
            secret_agent_cat=None,
            requested_at_utc=placeholder.created_at_utc,
            publish=True,
        )
        job = WirtelprimpfJob(
            job_id=canonical_job_id,
            idempotency_key=event.event_id,
            request=request,
            job_dir=str(self.job_store.runtime_dir / "requests" / canonical_job_id),
            created_at_utc=placeholder.created_at_utc,
            payload={
                "account_id": account_id,
                "chat_id": event.chat_id,
                "quota_reservation_id": decision.reservation_id,
            },
        )
        try:
            self.job_store.finalize_admission(job)
        except CatalogError:
            if owns_admission and self.job_store.cancel_admission(
                canonical_job_id,
                "story admission finalization failed",
            ):
                self.quota.finalize(
                    account_id,
                    decision.reservation_id,
                    provider_request_started=False,
                    now=now,
                )
            raise
        self.job_runner.wake()  # type: ignore[union-attr]
        return [SendText(event.chat_id, _STORY_ACCEPTED_TEXT)]

    def _secret_agent_menu_action(
        self,
        chat_id: str,
        account_id: str,
        now: datetime,
    ) -> SendText:
        def token(label: str, mode: str) -> MessageButton:
            return MessageButton(
                label,
                self.callback_tokens.issue(
                    account_id=account_id,
                    chat_id=chat_id,
                    action="secret_agent.generate",
                    payload={"protection_mode": mode},
                    expires_at=now + _MENU_TOKEN_TTL,
                    consume_once=True,
                ),
            )

        return SendText(
            chat_id,
            SECRET_AGENT_MENU_TEXT,
            buttons=(
                token("⏱ Nach 60 Sekunden löschen", "delete_after_60"),
                token("👁 Bestmöglicher Sichtschutz", "best_effort"),
            ),
        )

    def _secret_agent_callback_actions(
        self,
        payload: dict[str, Any] | None,
        event: IncomingEvent,
        account_id: str,
        now: datetime,
    ) -> list[Any]:
        if not isinstance(payload, dict) or set(payload) != {"protection_mode"}:
            return [SendText(event.chat_id, EXPIRED_SELECTION_TEXT)]
        mode = payload.get("protection_mode")
        if mode not in {"delete_after_60", "best_effort"}:
            return [SendText(event.chat_id, EXPIRED_SELECTION_TEXT)]
        return self._admit_secret_agent(event, account_id, now, protection_mode=mode)

    def _admit_secret_agent(
        self,
        event: IncomingEvent,
        account_id: str,
        now: datetime,
        *,
        protection_mode: str,
    ) -> list[Any]:
        if not isinstance(self.job_store, WirtelprimpfJobStore):
            raise RuntimeError("Wirtelprimpf secret-agent admission requires a job store")
        job_id = f"secret-agent-{uuid5(NAMESPACE_URL, f'wirtelprimpf-secret-agent:{event.event_id}').hex}"
        cats = ("morticia", "gomez")
        selected_cat = self._secret_agent_rng.choice(cats)
        if selected_cat not in cats:
            raise RuntimeError("secret-agent RNG returned an unsupported cat")
        admission = self.job_store.try_admit(
            job_id=job_id,
            idempotency_key=event.event_id,
            capacity=self.config.queue_capacity,
            payload={
                "account_id": account_id,
                "protection_mode": protection_mode,
                "secret_agent_cat": selected_cat,
            },
            now=now,
            admission_lease_seconds=_ADMISSION_LEASE_SECONDS,
        )
        if admission.status == "full":
            return [SendText(event.chat_id, _QUEUE_FULL_TEXT)]

        owns_admission = admission.status == "admitted"
        canonical_job_id = admission.job_id if owns_admission else admission.existing_job_id
        if canonical_job_id is None:
            raise RuntimeError("Wirtelprimpf admission returned no job ID")
        placeholder = self.job_store.get(canonical_job_id)
        if not owns_admission and placeholder.status != "admitting":
            return []
        cat = placeholder.payload.get("secret_agent_cat")
        admitted_mode = placeholder.payload.get("protection_mode")
        if cat not in cats or admitted_mode not in {"delete_after_60", "best_effort"}:
            raise RuntimeError("secret-agent admission payload is invalid")

        timezone_name = self.account_state.read(account_id).timezone
        decision = self.secret_agent_quota.reserve(
            account_id,
            idempotency_key=event.event_id,
            timezone_name=timezone_name,
            now=now,
        )
        if not decision.allowed:
            if owns_admission:
                self.job_store.cancel_admission(canonical_job_id, "secret-agent quota denied")
            return [SendText(event.chat_id, SECRET_BUSY_TEXT)]

        checked_cat = cast(GeneratorCat, cat)
        request = GeneratorRequest(
            schema_version=1,
            request_id=str(
                uuid5(NAMESPACE_URL, f"wirtelprimpf-secret-request:{canonical_job_id}")
            ),
            operation="secret_agent",
            secret_agent_cat=checked_cat,
            requested_at_utc=placeholder.created_at_utc,
            publish=False,
        )
        job = WirtelprimpfJob(
            job_id=canonical_job_id,
            idempotency_key=event.event_id,
            request=request,
            job_dir=str(self.job_store.runtime_dir / "requests" / canonical_job_id),
            created_at_utc=placeholder.created_at_utc,
            payload={
                "account_id": account_id,
                "chat_id": event.chat_id,
                "identity_key": event.identity_key,
                "adapter_slot": event.adapter_slot,
                "quota_reservation_id": decision.reservation_id,
                "timezone_name": timezone_name,
                "protection_mode": admitted_mode,
            },
        )
        try:
            self.job_store.finalize_admission(job)
        except Exception:
            if owns_admission and self.job_store.cancel_admission(
                canonical_job_id,
                "secret-agent admission finalization failed",
            ):
                self.secret_agent_quota.finalize(
                    account_id,
                    decision.reservation_id,
                    provider_request_started=False,
                    timezone_name=timezone_name,
                    now=now,
                )
            raise
        self.job_runner.wake()  # type: ignore[union-attr]
        return [SendText(event.chat_id, _SECRET_AGENT_ACCEPTED_TEXT)]

    def _random_image_actions(self, chat_id: str) -> list[Any]:
        rebuilt = False
        for _attempt in range(2):
            try:
                record = self.catalog.random_normal_image(rng=self._catalog_rng)  # type: ignore[union-attr]
            except CatalogError:
                if rebuilt or not self._rebuild_catalog():
                    return [SendText(chat_id, RANDOM_UNAVAILABLE_TEXT)]
                rebuilt = True
                continue
            if record is None:
                return [SendText(chat_id, RANDOM_EMPTY_TEXT)]
            try:
                data = self.catalog.read_verified_image(  # type: ignore[union-attr]
                    record,
                    max_bytes=self.config.max_photo_bytes,
                )
                assert record.image_path is not None
                content_type = _IMAGE_CONTENT_TYPES.get(record.image_path.suffix.casefold())
                if content_type is None:
                    raise CatalogValidationError("random image extension is unsupported")
            except (CatalogValidationError, OSError):
                try:
                    self.catalog.invalidate(  # type: ignore[union-attr]
                        record.generation_id,
                        "image unavailable during random delivery",
                    )
                except CatalogError:
                    if not rebuilt:
                        rebuilt = self._rebuild_catalog()
                continue
            return [
                SendPhoto(
                    chat_id,
                    data,
                    filename=record.image_path.name,
                    content_type=content_type,
                    caption=RANDOM_CAPTION,
                )
            ]
        return [SendText(chat_id, RANDOM_UNAVAILABLE_TEXT)]

    def _rebuild_catalog(self) -> bool:
        try:
            self.catalog.rebuild()  # type: ignore[union-attr]
        except Exception:
            return False
        return True

    def _repo_actions(self, chat_id: str) -> list[Any]:
        return [
            SendText(
                chat_id,
                f"{REPO_TEXT}\n{self.config.repo_url}",
                buttons=(MessageButton("🐙 Repo", url=self.config.repo_url),),
            )
        ]

    def _website_actions(self, chat_id: str) -> list[Any]:
        if self.config.website_url is None:
            return [SendText(chat_id, WEBSITE_MISSING_TEXT)]
        return [
            SendText(
                chat_id,
                f"{WEBSITE_TEXT}\n{self.config.website_url}",
                buttons=(MessageButton("🌐 Webseite", url=self.config.website_url),),
            )
        ]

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
            token("Meine Wirtelprimpf-Daten löschen", "menu.data_delete"),
            MessageButton("🐙 Zeige Repo", url=self.config.repo_url),
        ]
        if self.config.website_url is not None:
            buttons.append(MessageButton("🌐 Zeige Webseite", url=self.config.website_url))
        buttons.append(token("❓ Hilfe", "menu.help"))
        return SendText(chat_id, text, buttons=tuple(buttons))

    def _data_delete_confirmation_action(
        self,
        chat_id: str,
        account_id: str,
        now: datetime,
    ) -> SendText:
        confirmation_id = uuid4().hex

        def arm(
            state: WirtelprimpfAccountState,
        ) -> tuple[WirtelprimpfAccountState, None]:
            return replace(
                state,
                pending_dialog={
                    "kind": "data_delete",
                    "confirmation_id": confirmation_id,
                },
            ), None

        self.account_state.mutate(account_id, arm)

        def token(label: str, action: str) -> MessageButton:
            return MessageButton(
                label,
                self.callback_tokens.issue(
                    account_id=account_id,
                    chat_id=chat_id,
                    action=action,
                    payload={"confirmation_id": confirmation_id},
                    expires_at=now + _MENU_TOKEN_TTL,
                    consume_once=True,
                ),
            )

        return SendText(
            chat_id,
            "Wirklich alle gespeicherten Wirtelprimpf-Accountdaten löschen? "
            "Bereits gesendete Telegramnachrichten und gemeinsame Repositorybilder "
            "werden nicht gelöscht.",
            buttons=(
                token("Ja, Wirtelprimpf-Daten löschen", "data_delete.confirm"),
                token("Abbrechen", "data_delete.cancel"),
            ),
        )

    def _data_delete_callback_actions(
        self,
        action: str,
        payload: object,
        account_id: str,
        chat_id: str,
    ) -> list[SendText]:
        confirmation_id = (
            payload.get("confirmation_id")
            if isinstance(payload, dict) and set(payload) == {"confirmation_id"}
            else None
        )
        if not isinstance(confirmation_id, str) or not confirmation_id:
            return [SendText(chat_id, EXPIRED_SELECTION_TEXT)]

        def consume_dialog(
            state: WirtelprimpfAccountState,
        ) -> tuple[WirtelprimpfAccountState, bool]:
            pending = state.pending_dialog
            if (
                not isinstance(pending, dict)
                or pending.get("kind") != "data_delete"
                or pending.get("confirmation_id") != confirmation_id
            ):
                return state, False
            return replace(state, pending_dialog=None), True

        if not self.account_state.mutate_if_present(
            account_id,
            consume_dialog,
            missing_result=False,
        ):
            return [SendText(chat_id, EXPIRED_SELECTION_TEXT)]
        if action == "data_delete.cancel":
            return [SendText(chat_id, "Löschung abgebrochen.")]

        result = delete_wirtelprimpf_account_data(
            self.context.account_store,
            cast(WirtelprimpfJobStore, self.job_store),
            account_id,
        )
        pending_note = (
            " Laufende Arbeiten werden gestoppt."
            if result.pending_running_job_count
            else ""
        )
        delete_note = (
            " Vorgemerkte Geheimagenten-Löschungen bleiben bis zum Löschversuch erhalten."
            if result.retained_delete_job_count
            else ""
        )
        return [
            SendText(
                chat_id,
                "Wirtelprimpf-Accountdaten gelöscht."
                f"{pending_note}{delete_note} Bereits gesendete Telegramnachrichten und "
                "gemeinsame Repositorybilder wurden nicht gelöscht.",
            )
        ]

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


def build_wirtelprimpf_feature(
    context: FeatureContext,
) -> WirtelprimpfFeature | WirtelprimpfPrivacyGuard | None:
    if context.instance_name != WIRTELPRIMPF_INSTANCE_NAME or context.channel != "telegram":
        return None
    config = WirtelprimpfConfig.from_env(context.instance_name, os.environ)
    if not config.enabled:
        return WirtelprimpfPrivacyGuard(context)
    archive_path = config.validate_runtime_paths()
    assert archive_path is not None
    assert config.repo_path is not None
    account_state = WirtelprimpfAccountStateStore(context.account_store)

    def clock() -> datetime:
        return datetime.now(timezone.utc)

    callback_tokens = CallbackTokenStore(account_state, clock=clock)
    job_store = WirtelprimpfJobStore.from_context(context)
    active_idempotency_key = getattr(job_store, "is_active_idempotency_key", None)
    quota = StoryQuotaService(
        account_state,
        max_count=config.max_per_hour,
        window=timedelta(seconds=config.rate_window_seconds),
        active_idempotency_key=(
            active_idempotency_key if callable(active_idempotency_key) else None
        ),
    )
    secret_agent_quota = SecretAgentQuotaService(
        account_state,
        max_per_day=config.secret_agent_max_per_day,
        active_idempotency_key=(
            active_idempotency_key if callable(active_idempotency_key) else None
        ),
    )
    runtime_dir = context.instance_dir / "data" / "runtime" / "wirtelprimpf"
    catalog = WirtelprimpfCatalog(archive_path, runtime_dir / "catalog.sqlite3")
    generator_client = WirtelprimpfGeneratorClient(config)
    job_runner = WirtelprimpfJobRunner(
        job_store=job_store,
        generator_client=generator_client,
        slot=context.adapter_slot,
        lease_seconds=config.worker_lease_seconds,
        catalog=catalog,
        telegram_api=context.api,
        message_tracker=context.message_tracker,
        quota=quota,
        secret_agent_quota=secret_agent_quota,
        config=config,
    )
    return WirtelprimpfFeature(
        context=context,
        config=config,
        account_state=account_state,
        callback_tokens=callback_tokens,
        job_store=job_store,
        quota=quota,
        secret_agent_quota=secret_agent_quota,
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


def repository_intent(text: str) -> bool:
    normalized = unicodedata.normalize("NFKD", str(text or "").casefold())
    plain = "".join(character for character in normalized if not unicodedata.combining(character))
    phrase = " ".join(re.findall(r"[a-z0-9]+", plain))
    return phrase in _REPOSITORY_INTENTS


def _cancel_pending_dialog(state: WirtelprimpfAccountState) -> tuple[WirtelprimpfAccountState, bool]:
    if state.pending_dialog is None:
        return state, False
    return replace(state, pending_dialog=None), True


def _clear_dialog(
    state: WirtelprimpfAccountState,
    expected: dict[str, Any],
) -> tuple[WirtelprimpfAccountState, bool]:
    if state.pending_dialog != expected:
        return state, False
    return replace(state, pending_dialog=None), True


def _digest_subscription(state: WirtelprimpfAccountState) -> DigestSubscription:
    completed_raw = state.subscription.get("last_completed_local_date")
    return DigestSubscription(
        enabled=bool(state.subscription["enabled"]),
        local_time=parse_local_time(str(state.subscription["local_time"])),
        timezone_name=state.timezone,
        last_completed_local_date=(
            None if completed_raw is None else date.fromisoformat(str(completed_raw))
        ),
        paused_reason=(
            None
            if state.subscription.get("paused_reason") is None
            else str(state.subscription["paused_reason"])
        ),
        version=int(state.subscription["version"]),
    )


def _subscription_version(payload: object) -> int | None:
    if not isinstance(payload, dict):
        return None
    version = payload.get("subscription_version")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        return None
    return version


def _aware_utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Wirtelprimpf feature clock must be timezone-aware")
    return value.astimezone(timezone.utc)


def _quota_denied_text(next_allowed_at: datetime | None, now: datetime) -> str:
    if next_allowed_at is None:
        return "Miau. Sechs Storybilder sind belegt. Versuche es später erneut."
    seconds = max(0.0, (next_allowed_at - now).total_seconds())
    minutes = max(1, math.ceil(seconds / 60))
    return f"Miau. Deine sechs Storybilder sind belegt. Versuche es in {minutes} Minuten erneut."
