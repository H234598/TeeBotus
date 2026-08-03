from __future__ import annotations

import multiprocessing
from pathlib import Path

import pytest

from TeeBotus.features.wirtelprimpf.models import WirtelprimpfAccountState, WirtelprimpfStateError
from TeeBotus.features.wirtelprimpf.state import WirtelprimpfAccountStateStore
from TeeBotus.runtime.accounts import (
    ACCOUNT_MEMORY_KEY_PURPOSE,
    AGENT_STATE_FILENAME,
    AccountStore,
    AccountStoreError,
    StaticSecretProvider,
    telegram_identity_key,
)
from TeeBotus.runtime.sqlite_memory import SQLiteAccountMemoryBackend, SQLiteMemoryConfig


TEST_SECRET = b"w" * 32


def _store(root: Path, *, memory_backend_enabled: bool = False) -> AccountStore:
    return AccountStore(
        root,
        "WirtelprimpfBot",
        StaticSecretProvider(TEST_SECRET),
        memory_backend_enabled=memory_backend_enabled,
    )


def _increment_agent_state(root: str, account_id: str, increments: int) -> None:
    store = _store(Path(root))
    for _index in range(increments):
        store.mutate_agent_state(
            account_id,
            lambda state: (
                {**state, "counter": int(state.get("counter", 0)) + 1},
                None,
            ),
        )


def test_mutate_agent_state_is_atomic_across_processes(tmp_path: Path) -> None:
    store = _store(tmp_path / "accounts")
    account_id = store.resolve_or_create_account(telegram_identity_key(42))
    context = multiprocessing.get_context("fork")
    processes = [
        context.Process(
            target=_increment_agent_state,
            args=(str(store.root), account_id, 10),
        )
        for _index in range(4)
    ]

    for process in processes:
        process.start()
    for process in processes:
        process.join(10)

    assert all(process.exitcode == 0 for process in processes)
    assert store.read_agent_state(account_id)["counter"] == 40


def test_mutate_agent_state_returns_domain_value_and_preserves_unrelated_keys(tmp_path: Path) -> None:
    store = _store(tmp_path / "accounts")
    account_id = store.resolve_or_create_account(telegram_identity_key(43))
    store.write_agent_state(account_id, {"other": {"enabled": True}, "counter": 1})

    result = store.mutate_agent_state(
        account_id,
        lambda state: (
            {**state, "counter": int(state["counter"]) + 1},
            "reservation-7",
        ),
    )

    assert result == "reservation-7"
    assert store.read_agent_state(account_id) == {
        "counter": 2,
        "other": {"enabled": True},
    }


def test_mutate_agent_state_exception_does_not_write_partial_state(tmp_path: Path) -> None:
    store = _store(tmp_path / "accounts")
    account_id = store.resolve_or_create_account(telegram_identity_key(44))
    store.write_agent_state(account_id, {"nested": {"value": "original"}})

    def fail_after_mutating_copy(state: dict[str, object]) -> tuple[dict[str, object], None]:
        nested = state["nested"]
        assert isinstance(nested, dict)
        nested["value"] = "partial"
        raise RuntimeError("mutator failed")

    with pytest.raises(RuntimeError, match="mutator failed"):
        store.mutate_agent_state(account_id, fail_after_mutating_copy)

    assert store.read_agent_state(account_id) == {"nested": {"value": "original"}}


def test_stale_subscription_pause_does_not_recreate_deleted_state(tmp_path: Path) -> None:
    store = _store(tmp_path / "accounts")
    account_id = store.resolve_or_create_account(telegram_identity_key(48))
    state_store = WirtelprimpfAccountStateStore(store)
    state_store.write(account_id, WirtelprimpfAccountState.from_mapping(None))
    state_store.delete(account_id)

    paused = state_store.pause_subscription(account_id, 1, "delivery failed")

    assert paused is False
    assert "wirtelprimpf" not in store.read_agent_state(account_id)


def test_mutation_failure_never_replaces_primary_with_empty_state(tmp_path: Path) -> None:
    store = _store(tmp_path / "accounts")
    account_id = store.resolve_or_create_account(telegram_identity_key(47))
    store.write_agent_state(account_id, {"nested": {"value": "original"}})
    primary = store.account_dir(account_id) / AGENT_STATE_FILENAME
    before = primary.read_bytes()
    before_state = store.read_agent_state(account_id)
    assert before
    assert before_state

    def fail_after_clearing_copy(state: dict[str, object]) -> tuple[dict[str, object], None]:
        state.clear()
        raise RuntimeError("mutator failed")

    with pytest.raises(RuntimeError, match="mutator failed"):
        store.mutate_agent_state(account_id, fail_after_clearing_copy)

    assert primary.read_bytes() == before
    assert store.read_agent_state(account_id) == before_state


@pytest.mark.parametrize(
    "invalid_result",
    [
        {"counter": 2},
        ({"counter": 2},),
        ("not-a-mapping", None),
    ],
)
def test_mutate_agent_state_rejects_invalid_mutator_result_without_writing(
    tmp_path: Path,
    invalid_result: object,
) -> None:
    store = _store(tmp_path / "accounts")
    account_id = store.resolve_or_create_account(telegram_identity_key(45))
    store.write_agent_state(account_id, {"counter": 1})

    with pytest.raises(AccountStoreError, match="mutator must return"):
        store.mutate_agent_state(account_id, lambda _state: invalid_result)  # type: ignore[arg-type]

    assert store.read_agent_state(account_id) == {"counter": 1}


def test_mutate_agent_state_uses_sqlite_collection_backend(tmp_path: Path) -> None:
    store = _store(tmp_path / "accounts", memory_backend_enabled=True)
    store._account_memory_backend = SQLiteAccountMemoryBackend(
        instance_name=store.instance_name,
        provider=store.secret_provider,
        purpose=ACCOUNT_MEMORY_KEY_PURPOSE,
        config=SQLiteMemoryConfig(path=tmp_path / "memory.sqlite3"),
    )
    account_id = store.resolve_or_create_account(telegram_identity_key(46))

    result = store.mutate_agent_state(
        account_id,
        lambda state: ({**state, "backend": "sqlite"}, 7),
    )

    assert result == 7
    assert store.read_agent_state(account_id)["backend"] == "sqlite"


def test_missing_account_state_returns_defaults_without_recreating_deleted_substate(
    tmp_path: Path,
) -> None:
    account_store = _store(tmp_path / "accounts")
    account_id = account_store.resolve_or_create_account(telegram_identity_key(50))

    state = WirtelprimpfAccountStateStore(account_store).read(account_id)

    assert state.schema_version == 1
    assert state.timezone == "Europe/Berlin"
    assert state.subscription["enabled"] is False
    assert state.subscription["local_time"] == "08:00"
    assert state.subscription["last_completed_local_date"] is None
    assert state.story_quota["reservations"] == []
    assert state.secret_agent["active_reservation"] is None
    assert state.callback_tokens == {}
    assert "wirtelprimpf" not in account_store.read_agent_state(account_id)


def test_canonical_account_state_read_does_not_rewrite_encrypted_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account_store = _store(tmp_path / "accounts")
    account_id = account_store.resolve_or_create_account(telegram_identity_key(58))
    canonical = WirtelprimpfAccountState().to_mapping()
    account_store.write_agent_state(account_id, {"other": {"keep": True}, "wirtelprimpf": canonical})

    def unexpected_mutation(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("canonical read must not mutate encrypted state")

    monkeypatch.setattr(account_store, "mutate_agent_state", unexpected_mutation)

    state = WirtelprimpfAccountStateStore(account_store).read(account_id)

    assert state.to_mapping() == canonical


def test_migration_rechecks_current_state_and_preserves_concurrent_future_schema(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account_store = _store(tmp_path / "accounts")
    account_id = account_store.resolve_or_create_account(telegram_identity_key(59))
    account_store.write_agent_state(
        account_id,
        {"other": {"keep": True}, "wirtelprimpf": {}},
    )
    original_mutate = account_store.mutate_agent_state
    future = {"other": {"keep": True}, "wirtelprimpf": {"schema_version": 2, "opaque": "keep"}}

    def concurrent_mutation(account: str, mutator: object) -> object:
        account_store.write_agent_state(account, future)
        return original_mutate(account, mutator)  # type: ignore[arg-type]

    monkeypatch.setattr(account_store, "mutate_agent_state", concurrent_mutation)

    with pytest.raises(WirtelprimpfStateError, match="unsupported schema_version"):
        WirtelprimpfAccountStateStore(account_store).read(account_id)

    assert account_store.read_agent_state(account_id) == future


def test_account_state_migration_preserves_unrelated_agent_keys(tmp_path: Path) -> None:
    account_store = _store(tmp_path / "accounts")
    account_id = account_store.resolve_or_create_account(telegram_identity_key(51))
    account_store.write_agent_state(
        account_id,
        {"schema_version": 1, "other": {"x": 1}, "wirtelprimpf": {}},
    )

    state = WirtelprimpfAccountStateStore(account_store).read(account_id)

    assert state.schema_version == 1
    persisted = account_store.read_agent_state(account_id)
    assert persisted["schema_version"] == 1
    assert persisted["other"] == {"x": 1}
    assert persisted["wirtelprimpf"]["schema_version"] == 1


def test_schema_zero_migration_preserves_known_and_unknown_feature_keys(tmp_path: Path) -> None:
    account_store = _store(tmp_path / "accounts")
    account_id = account_store.resolve_or_create_account(telegram_identity_key(52))
    account_store.write_agent_state(
        account_id,
        {
            "other": {"keep": True},
            "wirtelprimpf": {
                "schema_version": 0,
                "timezone": "Europe/Vienna",
                "subscription": {"enabled": True, "local_time": "09:15", "custom": "keep"},
                "extension": {"future": "keep"},
            },
        },
    )

    state = WirtelprimpfAccountStateStore(account_store).read(account_id)

    assert state.schema_version == 1
    assert state.timezone == "Europe/Vienna"
    assert state.subscription["enabled"] is True
    assert state.subscription["local_time"] == "09:15"
    persisted = account_store.read_agent_state(account_id)
    assert persisted["other"] == {"keep": True}
    assert persisted["wirtelprimpf"]["subscription"]["custom"] == "keep"
    assert persisted["wirtelprimpf"]["extension"] == {"future": "keep"}


def test_future_account_state_schema_fails_closed_without_overwrite(tmp_path: Path) -> None:
    account_store = _store(tmp_path / "accounts")
    account_id = account_store.resolve_or_create_account(telegram_identity_key(53))
    original = {
        "other": {"keep": True},
        "wirtelprimpf": {"schema_version": 99, "future": {"opaque": True}},
    }
    account_store.write_agent_state(account_id, original)

    with pytest.raises(WirtelprimpfStateError, match="unsupported schema_version"):
        WirtelprimpfAccountStateStore(account_store).read(account_id)

    assert account_store.read_agent_state(account_id) == original


@pytest.mark.parametrize(
    "invalid_feature_state",
    [
        "not-an-object",
        {"schema_version": "1"},
        {"schema_version": 1, "subscription": []},
        {"schema_version": 1, "callback_tokens": []},
        {"schema_version": 1, "story_quota": {"reservations": {}}},
    ],
)
def test_invalid_account_state_fails_closed_without_empty_overwrite(
    tmp_path: Path,
    invalid_feature_state: object,
) -> None:
    account_store = _store(tmp_path / "accounts")
    account_id = account_store.resolve_or_create_account(telegram_identity_key(54))
    original = {"other": {"keep": True}, "wirtelprimpf": invalid_feature_state}
    account_store.write_agent_state(account_id, original)

    with pytest.raises(WirtelprimpfStateError):
        WirtelprimpfAccountStateStore(account_store).read(account_id)

    assert account_store.read_agent_state(account_id) == original


def test_account_state_write_changes_only_wirtelprimpf_subschema(tmp_path: Path) -> None:
    account_store = _store(tmp_path / "accounts")
    account_id = account_store.resolve_or_create_account(telegram_identity_key(55))
    account_store.write_agent_state(account_id, {"other": {"keep": True}})
    state = WirtelprimpfAccountState.from_mapping(
        {"schema_version": 1, "timezone": "Europe/Zurich"}
    )

    WirtelprimpfAccountStateStore(account_store).write(account_id, state)

    persisted = account_store.read_agent_state(account_id)
    assert persisted["other"] == {"keep": True}
    assert persisted["wirtelprimpf"]["timezone"] == "Europe/Zurich"


def test_account_state_write_rejects_invalid_constructed_state_without_overwrite(tmp_path: Path) -> None:
    account_store = _store(tmp_path / "accounts")
    account_id = account_store.resolve_or_create_account(telegram_identity_key(57))
    original = {"other": {"keep": True}}
    account_store.write_agent_state(account_id, original)
    invalid = WirtelprimpfAccountState(subscription={"enabled": "yes"})  # type: ignore[arg-type]

    with pytest.raises(WirtelprimpfStateError, match="subscription.enabled"):
        WirtelprimpfAccountStateStore(account_store).write(account_id, invalid)

    assert account_store.read_agent_state(account_id) == original


def test_account_state_mutation_returns_domain_value_and_isolated_copy(tmp_path: Path) -> None:
    account_store = _store(tmp_path / "accounts")
    account_id = account_store.resolve_or_create_account(telegram_identity_key(56))
    feature_store = WirtelprimpfAccountStateStore(account_store)

    def enable_digest(state: WirtelprimpfAccountState) -> tuple[WirtelprimpfAccountState, str]:
        mapping = state.to_mapping()
        mapping["subscription"]["enabled"] = True
        return WirtelprimpfAccountState.from_mapping(mapping), "enabled"

    result = feature_store.mutate(account_id, enable_digest)

    assert result == "enabled"
    assert feature_store.read(account_id).subscription["enabled"] is True
