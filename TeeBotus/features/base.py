from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from TeeBotus.runtime.accounts import AccountStore
from TeeBotus.runtime.actions import OutgoingAction
from TeeBotus.runtime.events import IncomingEvent
from TeeBotus.runtime.message_tracking import MessageTracker
from TeeBotus.runtime.state import RuntimeStateStore


@dataclass(frozen=True)
class FeatureResult:
    """Channel-neutral result returned by an optional runtime feature."""

    actions: tuple[OutgoingAction, ...]
    handled: bool = True
    suppress_notification_loudness_prompt: bool = True


@dataclass(frozen=True)
class FeatureAccountExport:
    section_name: str
    data: dict[str, Any]
    owned_agent_state_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class FeatureContext:
    """Runtime services made available to a feature factory."""

    instance_name: str
    channel: str
    adapter_slot: int
    instance_dir: Path
    account_store: AccountStore
    state_store: RuntimeStateStore
    api: object
    message_tracker: MessageTracker


class RuntimeFeature(Protocol):
    """Isolated extension point for instance-specific runtime behavior."""

    name: str

    def start(self) -> None: ...

    def stop(self) -> None: ...

    def process(self, event: IncomingEvent, account_id: str) -> FeatureResult | None: ...

    def status_lines(self, account_id: str) -> tuple[str, ...]: ...

    def telegram_commands(self) -> tuple[tuple[str, str], ...]: ...
