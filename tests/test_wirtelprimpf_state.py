from __future__ import annotations

import multiprocessing
from pathlib import Path

import pytest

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
