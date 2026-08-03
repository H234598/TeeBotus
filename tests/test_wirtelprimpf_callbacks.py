from __future__ import annotations

import re
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from math import inf, nan
from pathlib import Path

import pytest

from TeeBotus.features.wirtelprimpf.callbacks import CallbackTokenStore
from TeeBotus.features.wirtelprimpf.state import WirtelprimpfAccountStateStore
from TeeBotus.runtime.accounts import AccountStore, StaticSecretProvider, telegram_identity_key


NOW = datetime(2026, 8, 3, 12, 0, tzinfo=timezone.utc)


@dataclass
class MutableClock:
    current: datetime = NOW

    def __call__(self) -> datetime:
        return self.current


def _stores(root: Path, *, clock: MutableClock | None = None) -> tuple[AccountStore, WirtelprimpfAccountStateStore, CallbackTokenStore, str]:
    account_store = AccountStore(
        root / "accounts",
        "WirtelprimpfBot",
        StaticSecretProvider(b"c" * 32),
    )
    account_id = account_store.resolve_or_create_account(telegram_identity_key(42))
    state_store = WirtelprimpfAccountStateStore(account_store)
    callback_store = CallbackTokenStore(state_store, clock=clock or MutableClock())
    return account_store, state_store, callback_store, account_id


def test_callback_token_is_opaque_bounded_and_resolves_copied_payload(tmp_path: Path) -> None:
    _account_store, _state_store, callback_store, account_id = _stores(tmp_path)
    payload = {"selection": "morticia", "nested": {"page": 2}}

    token = callback_store.issue(
        account_id=account_id,
        chat_id="123",
        action="menu.secret_agent",
        payload=payload,
        expires_at=NOW + timedelta(minutes=10),
        consume_once=False,
    )
    payload["selection"] = "changed"
    resolution = callback_store.resolve_and_maybe_consume(
        account_id=account_id,
        chat_id="123",
        callback_data=token,
        now=NOW,
    )
    assert resolution.payload is not None
    assert resolution.payload == {"selection": "morticia", "nested": {"page": 2}}
    resolution.payload["nested"]["page"] = 99
    second = callback_store.resolve_and_maybe_consume(
        account_id=account_id,
        chat_id="123",
        callback_data=token,
        now=NOW + timedelta(seconds=1),
    )

    assert token.startswith("wp1:")
    assert re.fullmatch(r"wp1:[A-Za-z0-9_-]{22}", token)
    assert len(token.encode("utf-8")) <= 64
    assert "menu.secret_agent" not in token
    assert "morticia" not in token
    assert resolution.status == "resolved"
    assert resolution.action == "menu.secret_agent"
    assert second.payload == {"selection": "morticia", "nested": {"page": 2}}


def test_wrong_account_and_chat_cannot_resolve_or_consume_token(tmp_path: Path) -> None:
    account_store, _state_store, callback_store, account_id = _stores(tmp_path)
    other_account_id = account_store.resolve_or_create_account(telegram_identity_key(99))
    token = callback_store.issue(
        account_id=account_id,
        chat_id="123",
        action="menu.image",
        payload={"page": 1},
        expires_at=NOW + timedelta(minutes=10),
        consume_once=True,
    )

    wrong_account = callback_store.resolve_and_maybe_consume(
        account_id=other_account_id,
        chat_id="123",
        callback_data=token,
        now=NOW,
    )
    wrong_chat = callback_store.resolve_and_maybe_consume(
        account_id=account_id,
        chat_id="999",
        callback_data=token,
        now=NOW,
    )
    correct = callback_store.resolve_and_maybe_consume(
        account_id=account_id,
        chat_id="123",
        callback_data=token,
        now=NOW,
    )

    assert wrong_account.status == "not_found"
    assert wrong_chat.status == "not_found"
    assert correct.status == "resolved"
    assert correct.action == "menu.image"


def test_expired_callback_is_reported_and_pruned(tmp_path: Path) -> None:
    _account_store, state_store, callback_store, account_id = _stores(tmp_path)
    token = callback_store.issue(
        account_id=account_id,
        chat_id="123",
        action="menu.story",
        payload={},
        expires_at=NOW + timedelta(seconds=5),
        consume_once=False,
    )

    resolution = callback_store.resolve_and_maybe_consume(
        account_id=account_id,
        chat_id="123",
        callback_data=token,
        now=NOW + timedelta(seconds=5),
    )

    assert resolution.status == "expired"
    assert resolution.action is None
    assert resolution.payload is None
    assert token not in state_store.read(account_id).callback_tokens


def test_consume_once_token_resolves_exactly_once_under_concurrency(tmp_path: Path) -> None:
    _account_store, _state_store, callback_store, account_id = _stores(tmp_path)
    token = callback_store.issue(
        account_id=account_id,
        chat_id="123",
        action="menu.notifications",
        payload={"enabled": True},
        expires_at=NOW + timedelta(minutes=10),
        consume_once=True,
    )
    barrier = threading.Barrier(2)

    def resolve() -> str:
        barrier.wait()
        return callback_store.resolve_and_maybe_consume(
            account_id=account_id,
            chat_id="123",
            callback_data=token,
            now=NOW,
        ).status

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(resolve) for _index in range(2)]
        statuses = sorted(future.result() for future in futures)

    assert statuses == ["not_found", "resolved"]


def test_reusable_navigation_token_resolves_until_expiry(tmp_path: Path) -> None:
    _account_store, _state_store, callback_store, account_id = _stores(tmp_path)
    token = callback_store.issue(
        account_id=account_id,
        chat_id="123",
        action="menu.help",
        payload={"page": 3},
        expires_at=NOW + timedelta(minutes=10),
        consume_once=False,
    )

    statuses = [
        callback_store.resolve_and_maybe_consume(
            account_id=account_id,
            chat_id="123",
            callback_data=token,
            now=when,
        ).status
        for when in (NOW, NOW + timedelta(minutes=9), NOW + timedelta(minutes=10))
    ]

    assert statuses == ["resolved", "resolved", "expired"]


def test_invalid_callback_prefix_does_not_mutate_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _account_store, state_store, callback_store, account_id = _stores(tmp_path)

    def unexpected_mutation(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("invalid callback prefix must not mutate account state")

    monkeypatch.setattr(state_store, "mutate", unexpected_mutation)

    resolution = callback_store.resolve_and_maybe_consume(
        account_id=account_id,
        chat_id="123",
        callback_data="other:token",
        now=NOW,
    )

    assert resolution.status == "not_found"
    assert resolution.action is None
    assert resolution.payload is None


@pytest.mark.parametrize(
    "payload",
    [
        {"path": "/home/ada/private.png"},
        {"nested": [{"path": "C:\\Users\\Ada\\private.png"}]},
        {"nested": [{"path": r"\\server\share\private.png"}]},
    ],
)
def test_callback_payload_rejects_absolute_paths(tmp_path: Path, payload: dict[str, object]) -> None:
    _account_store, _state_store, callback_store, account_id = _stores(tmp_path)

    with pytest.raises(ValueError, match="absolute path"):
        callback_store.issue(
            account_id=account_id,
            chat_id="123",
            action="menu.image",
            payload=payload,
            expires_at=NOW + timedelta(minutes=10),
            consume_once=False,
        )


@pytest.mark.parametrize(
    "payload",
    [
        {"nested": {1: "non-string-key"}},
        {"value": object()},
        {"value": Path("relative/private.png")},
        {"value": (1, 2)},
        {"value": nan},
        {"value": inf},
        {"value": -inf},
    ],
)
def test_callback_payload_rejects_values_outside_recursive_json_contract(
    tmp_path: Path,
    payload: object,
) -> None:
    _account_store, _state_store, callback_store, account_id = _stores(tmp_path)

    with pytest.raises(ValueError, match="JSON-compatible"):
        callback_store.issue(
            account_id=account_id,
            chat_id="123",
            action="menu.image",
            payload=payload,  # type: ignore[arg-type]
            expires_at=NOW + timedelta(minutes=10),
            consume_once=False,
        )


def test_callback_payload_accepts_recursive_json_scalars_and_lists(tmp_path: Path) -> None:
    _account_store, _state_store, callback_store, account_id = _stores(tmp_path)
    payload = {
        "nothing": None,
        "enabled": True,
        "count": 7,
        "ratio": 1.5,
        "label": "normal",
        "items": [1, "two", False, None, {"nested": 0}],
    }

    token = callback_store.issue(
        account_id=account_id,
        chat_id="123",
        action="menu.image",
        payload=payload,
        expires_at=NOW + timedelta(minutes=10),
        consume_once=False,
    )

    assert callback_store.resolve_and_maybe_consume(
        account_id=account_id,
        chat_id="123",
        callback_data=token,
        now=NOW,
    ).payload == payload


def test_callback_expiry_normalizes_aware_offsets_to_utc(tmp_path: Path) -> None:
    _account_store, state_store, callback_store, account_id = _stores(tmp_path)
    plus_two = timezone(timedelta(hours=2))
    token = callback_store.issue(
        account_id=account_id,
        chat_id="123",
        action="menu.help",
        payload={},
        expires_at=datetime(2026, 8, 3, 14, 10, tzinfo=plus_two),
        consume_once=False,
    )

    before_expiry = callback_store.resolve_and_maybe_consume(
        account_id=account_id,
        chat_id="123",
        callback_data=token,
        now=datetime(2026, 8, 3, 14, 9, tzinfo=plus_two),
    )
    persisted = state_store.read(account_id).callback_tokens[token]

    assert before_expiry.status == "resolved"
    assert persisted["expires_at_utc"] == "2026-08-03T12:10:00+00:00"
    assert callback_store.resolve_and_maybe_consume(
        account_id=account_id,
        chat_id="123",
        callback_data=token,
        now=datetime(2026, 8, 3, 12, 10, tzinfo=timezone.utc),
    ).status == "expired"


def test_callback_store_rejects_naive_expiry_and_resolution_times(tmp_path: Path) -> None:
    _account_store, _state_store, callback_store, account_id = _stores(tmp_path)

    with pytest.raises(ValueError, match="timezone-aware"):
        callback_store.issue(
            account_id=account_id,
            chat_id="123",
            action="menu.help",
            payload={},
            expires_at=datetime(2026, 8, 3, 12, 10),
            consume_once=False,
        )

    token = callback_store.issue(
        account_id=account_id,
        chat_id="123",
        action="menu.help",
        payload={},
        expires_at=NOW + timedelta(minutes=10),
        consume_once=True,
    )
    with pytest.raises(ValueError, match="timezone-aware"):
        callback_store.resolve_and_maybe_consume(
            account_id=account_id,
            chat_id="123",
            callback_data=token,
            now=datetime(2026, 8, 3, 12, 1),
        )

    assert callback_store.resolve_and_maybe_consume(
        account_id=account_id,
        chat_id="123",
        callback_data=token,
        now=NOW,
    ).status == "resolved"


@pytest.mark.parametrize(
    "expires_at",
    [NOW, NOW - timedelta(seconds=1)],
)
def test_callback_store_rejects_non_future_expiry(tmp_path: Path, expires_at: datetime) -> None:
    _account_store, state_store, callback_store, account_id = _stores(tmp_path)

    with pytest.raises(ValueError, match="after issue time"):
        callback_store.issue(
            account_id=account_id,
            chat_id="123",
            action="menu.help",
            payload={},
            expires_at=expires_at,
            consume_once=False,
        )

    assert state_store.read(account_id).callback_tokens == {}


def test_malformed_stored_token_keys_never_resolve_and_are_pruned(tmp_path: Path) -> None:
    _account_store, state_store, callback_store, account_id = _stores(tmp_path)
    valid_token = callback_store.issue(
        account_id=account_id,
        chat_id="123",
        action="menu.help",
        payload={"page": 1},
        expires_at=NOW + timedelta(minutes=10),
        consume_once=False,
    )
    entry = state_store.read(account_id).callback_tokens[valid_token]
    malformed_tokens = (
        "wp1:" + ("a" * 23),
        "wp1:" + ("a" * 21) + "!",
    )
    state_store.mutate(
        account_id,
        lambda state: (
            replace(
                state,
                callback_tokens={token: entry for token in malformed_tokens},
            ),
            None,
        ),
    )

    for token in malformed_tokens:
        assert callback_store.resolve_and_maybe_consume(
            account_id=account_id,
            chat_id="123",
            callback_data=token,
            now=NOW,
        ).status == "not_found"

    callback_store.issue(
        account_id=account_id,
        chat_id="123",
        action="menu.image",
        payload={},
        expires_at=NOW + timedelta(minutes=10),
        consume_once=False,
    )

    assert all(token not in state_store.read(account_id).callback_tokens for token in malformed_tokens)


def test_callback_store_prunes_oldest_tokens_to_account_limit(tmp_path: Path) -> None:
    clock = MutableClock()
    _account_store, state_store, callback_store, account_id = _stores(tmp_path, clock=clock)
    tokens: list[str] = []
    for index in range(65):
        tokens.append(
            callback_store.issue(
                account_id=account_id,
                chat_id="123",
                action="menu.image",
                payload={"page": index},
                expires_at=NOW + timedelta(days=1),
                consume_once=False,
            )
        )
        clock.current += timedelta(seconds=1)

    persisted = state_store.read(account_id).callback_tokens

    assert len(persisted) == 64
    assert tokens[0] not in persisted
    assert tokens[-1] in persisted
