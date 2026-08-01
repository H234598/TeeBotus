from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from TeeBotus.core.version_notifications import (
    _normalize_state,
    _normalize_version_key,
    _write_state,
    build_version_notification_text,
    github_has_version,
    github_repo_url,
    notify_recent_telegram_users_for_version,
    recent_telegram_recipients,
    _clear_sql_state_collection,
    _load_identity_map,
    _sql_state_collection_has_rows,
)
from TeeBotus.core.status import (
    account_identity_health_lines,
    account_memory_index_health_lines,
    account_secret_health_lines,
    build_status_reply,
    codex_history_status_lines,
    github_commit_history_url,
    mcp_tool_status_lines,
    _fallback_model_list,
    _proactive_agent_status_lines,
    _runtime_status_count_label,
    _runtime_status_sequence_label,
    _sequence_status_attr,
    _status_bool,
    _account_metadata_health_lines,
    _account_memory_fallback_warning,
    _status_database_account_ids,
)
from TeeBotus.runtime.accounts import (
    ACCOUNT_KEYRING_FILENAME,
    ACCOUNT_MEMORY_KEY_PURPOSE,
    INSTANCE_MAPPING_KEY_PURPOSE,
    INSTANCE_STATE_ACCOUNT_ID,
    AccountStore,
    AccountStoreError,
    SecretToolInstanceSecretProvider,
    StaticSecretProvider,
    _instance_secret_fingerprint,
)
from TeeBotus.runtime.sqlite_memory import SQLiteAccountMemoryBackend, SQLiteMemoryConfig


def _store(tmp_path: Path) -> AccountStore:
    return AccountStore(
        tmp_path / "instances" / "Demo" / "data" / "accounts",
        "Demo",
        secret_provider=StaticSecretProvider(b"x" * 32),
    )


def _make_instance(tmp_path: Path) -> None:
    instance_dir = tmp_path / "instances" / "Demo"
    instance_dir.mkdir(parents=True, exist_ok=True)
    (instance_dir / "Bot_Verhalten.md").write_text("", encoding="utf-8")


def test_version_notification_sql_helpers_hold_instance_state_lock(tmp_path: Path) -> None:
    store = _store(tmp_path)
    lock_states: list[str] = []

    class Backend:
        def read_collection(self, _account_id: str, _collection: str) -> list[dict[str, object]]:
            assert lock_states == [INSTANCE_STATE_ACCOUNT_ID]
            return [{"versions": {"1.0.0": {}}}]

        def write_collection(self, _account_id: str, _collection: str, _rows: list[dict[str, object]]) -> None:
            assert lock_states == [INSTANCE_STATE_ACCOUNT_ID]

    @contextmanager
    def recording_lock(account_id: str):
        lock_states.append(account_id)
        try:
            yield
        finally:
            lock_states.pop()

    store._account_memory_backend = Backend()
    with patch.object(store, "account_memory_lock", recording_lock):
        assert _sql_state_collection_has_rows(store) is True
        _clear_sql_state_collection(store)

    assert lock_states == []


def test_version_notification_identity_reads_hold_identity_lock(tmp_path: Path) -> None:
    store = _store(tmp_path)
    lock_states: list[bool] = []
    original_load_identities = store._load_identities

    class RecordingLock:
        def __enter__(self):
            lock_states.append(True)
            return self

        def __exit__(self, _exc_type, _exc_value, _traceback):
            lock_states.pop()
            return False

    def load_identities():
        assert lock_states == [True]
        return original_load_identities()

    with patch.object(store, "account_identity_lock", return_value=RecordingLock()), patch.object(
        store,
        "_load_identities",
        side_effect=load_identities,
    ):
        assert _load_identity_map(store) == {}

    assert lock_states == []


class FakeSecretStatusProvider:
    def __init__(self, present: set[str] | None = None, errors: dict[str, str] | None = None, **_kwargs: object) -> None:
        self.present = set(present or ())
        self.errors = dict(errors or {})

    def has_secret(self, _instance_name: str, purpose: str) -> bool:
        if purpose in self.errors:
            raise AccountStoreError(self.errors[purpose])
        return purpose in self.present

    def get_secret(self, _instance_name: str, purpose: str) -> bytes:
        if not self.has_secret(_instance_name, purpose):
            raise AccountStoreError(f"instance secret is missing for purpose={purpose}")
        return b"x" * 32


class FlakyRequiredSecretProvider:
    def has_secret(self, _instance_name: str, purpose: str) -> bool:
        return purpose == INSTANCE_MAPPING_KEY_PURPOSE

    def get_secret(self, _instance_name: str, purpose: str) -> bytes:
        if purpose in {INSTANCE_MAPPING_KEY_PURPOSE, ACCOUNT_MEMORY_KEY_PURPOSE}:
            return b"x" * 32
        raise AccountStoreError(f"instance secret is missing for purpose={purpose}")


def test_account_identity_health_warns_when_signal_runtime_has_no_linked_identity(tmp_path: Path, monkeypatch) -> None:
    _make_instance(tmp_path)
    monkeypatch.setattr("TeeBotus.core.status.SecretToolInstanceSecretProvider", lambda **_kwargs: StaticSecretProvider(b"x" * 32))
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    env = {
        "TELEGRAM_BOT_TOKEN_DEMO": "telegram-token",
        "SIGNAL_BOT_SERVICE_DEMO": "127.0.0.1:8080",
        "SIGNAL_BOT_PHONE_NUMBER_DEMO": "+491",
    }

    lines = account_identity_health_lines(instance_name="Demo", project_root=tmp_path, env=env)

    assert lines[0] == (
        "account_identity=Demo status=ok identity_warnings=0 identity_notices=1 "
        "runtime_slots=signal:1,telegram:1 identities=telegram:1"
    )
    assert any(
        "account_identity_notice=Demo code=runtime_channel_without_identity channel=signal" in line
        and "configured_runtime_slots=1" in line
        and "runtime_labels=signal:1" in line
        and "identity_channels=telegram:1" in line
        and "action=First run /register or /rotate_secret in an already linked private chat" in line
        and "then open a private signal chat and link the existing account with /login <account_id> <secret>" in line
        and "separate account until the user links it" in line
        for line in lines
    )


def test_account_identity_health_does_not_require_memory_secret(tmp_path: Path, monkeypatch) -> None:
    _make_instance(tmp_path)
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    store.write_llm_state(account_id, {"previous_response_id": "resp_1"})
    provider = SecretToolInstanceSecretProvider(create_if_missing=False)

    def lookup(_instance: str, purpose: str) -> bytes | None:
        if purpose == INSTANCE_MAPPING_KEY_PURPOSE:
            return b"x" * 32
        if purpose == ACCOUNT_MEMORY_KEY_PURPOSE:
            return None
        raise AssertionError(f"unexpected secret purpose requested: {purpose}")

    monkeypatch.setattr(provider, "_lookup", lookup)
    monkeypatch.setattr("TeeBotus.core.status.SecretToolInstanceSecretProvider", lambda **_kwargs: provider)
    env = {
        "TELEGRAM_BOT_TOKEN_DEMO": "telegram-token",
        "SIGNAL_BOT_SERVICE_DEMO": "127.0.0.1:8080",
        "SIGNAL_BOT_PHONE_NUMBER_DEMO": "+491",
    }

    lines = account_identity_health_lines(instance_name="Demo", project_root=tmp_path, env=env)

    assert lines[0] == (
        "account_identity=Demo status=ok identity_warnings=0 identity_notices=1 "
        "runtime_slots=signal:1,telegram:1 identities=telegram:1"
    )


def test_account_identity_health_is_ok_when_signal_identity_is_linked(tmp_path: Path, monkeypatch) -> None:
    _make_instance(tmp_path)
    monkeypatch.setattr("TeeBotus.core.status.SecretToolInstanceSecretProvider", lambda **_kwargs: StaticSecretProvider(b"x" * 32))
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    _, secret = store.register_account(account_id)
    store.link_identity("signal:uuid:abc", account_id, secret)
    env = {
        "TELEGRAM_BOT_TOKEN_DEMO": "telegram-token",
        "SIGNAL_BOT_SERVICE_DEMO": "127.0.0.1:8080",
        "SIGNAL_BOT_PHONE_NUMBER_DEMO": "+491",
    }

    lines = account_identity_health_lines(instance_name="Demo", project_root=tmp_path, env=env)

    assert lines == [
        "account_identity=Demo status=ok identity_warnings=0 runtime_slots=signal:1,telegram:1 identities=signal:1,telegram:1"
    ]


def test_account_identity_health_rejects_invalid_instance_name(tmp_path: Path) -> None:
    lines = account_identity_health_lines(instance_name="../outside", project_root=tmp_path)

    assert lines == ["account_identity=../outside status=unknown error=invalid_instance_name"]


def test_account_identity_health_does_not_crash_on_malformed_warning_count(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "TeeBotus.admin.accounts_report.build_accounts_admin_report",
        lambda **_kwargs: {
            "instances": [
                {
                    "instance": "Demo",
                    "account_store": {},
                    "runtime_slots": {},
                    "identity_health": {"status": "warning", "warning_count": "not-a-number", "warnings": []},
                }
            ]
        },
    )

    lines = account_identity_health_lines(instance_name="Demo", project_root=tmp_path)

    assert lines == ["account_identity=Demo status=warning identity_warnings=unknown runtime_slots=<none> identities=<none>"]


def test_account_identity_health_does_not_mask_malformed_runtime_counts(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "TeeBotus.admin.accounts_report.build_accounts_admin_report",
        lambda **_kwargs: {
            "instances": [
                {
                    "instance": "Demo",
                    "account_store": {"identities_by_channel": {"telegram": "bad"}},
                    "runtime_slots": {"configured_channels": {"telegram": "bad"}},
                    "identity_health": {"status": "warning", "warning_count": 1, "warnings": []},
                }
            ]
        },
    )

    lines = account_identity_health_lines(instance_name="Demo", project_root=tmp_path)

    assert lines == ["account_identity=Demo status=warning identity_warnings=1 runtime_slots=telegram:unknown identities=telegram:unknown"]


def test_account_identity_health_does_not_treat_null_counts_as_zero(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "TeeBotus.admin.accounts_report.build_accounts_admin_report",
        lambda **_kwargs: {
            "instances": [
                {
                    "instance": "Demo",
                    "account_store": {"identities_by_channel": {"telegram": None}},
                    "runtime_slots": {"configured_channels": {"telegram": None}},
                    "identity_health": {"status": "warning", "warning_count": None, "warnings": []},
                }
            ]
        },
    )

    lines = account_identity_health_lines(instance_name="Demo", project_root=tmp_path)

    assert lines == ["account_identity=Demo status=warning identity_warnings=unknown runtime_slots=telegram:unknown identities=telegram:unknown"]


def test_account_identity_health_does_not_crash_on_infinite_counts(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "TeeBotus.admin.accounts_report.build_accounts_admin_report",
        lambda **_kwargs: {
            "instances": [
                {
                    "instance": "Demo",
                    "account_store": {"identities_by_channel": {"telegram": float("inf")}},
                    "runtime_slots": {"configured_channels": {"telegram": float("inf")}},
                    "identity_health": {"status": "warning", "warning_count": float("inf"), "warnings": []},
                }
            ]
        },
    )

    lines = account_identity_health_lines(instance_name="Demo", project_root=tmp_path)

    assert lines == ["account_identity=Demo status=warning identity_warnings=unknown runtime_slots=telegram:unknown identities=telegram:unknown"]


def test_account_identity_health_normalizes_unknown_status_tokens(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "TeeBotus.admin.accounts_report.build_accounts_admin_report",
        lambda **_kwargs: {
            "instances": [
                {
                    "instance": "Demo",
                    "account_store": {},
                    "runtime_slots": {},
                    "identity_health": {"status": "warning\nsecret", "warning_count": 0, "warnings": []},
                }
            ]
        },
    )

    lines = account_identity_health_lines(instance_name="Demo", project_root=tmp_path)

    assert lines == ["account_identity=Demo status=unknown identity_warnings=0 runtime_slots=<none> identities=<none>"]


def test_account_identity_health_handles_missing_instances_list(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "TeeBotus.admin.accounts_report.build_accounts_admin_report",
        lambda **_kwargs: {"instances": None},
    )

    lines = account_identity_health_lines(instance_name="Demo", project_root=tmp_path)

    assert lines == ["account_identity=Demo status=none"]


def test_status_does_not_crash_when_llm_client_attributes_fail(tmp_path: Path) -> None:
    class BrokenClient:
        @property
        def provider_name(self) -> str:
            raise RuntimeError("provider unavailable")

        @property
        def model(self) -> str:
            raise RuntimeError("model unavailable")

        @property
        def fallback_models(self) -> tuple[str, ...]:
            raise RuntimeError("fallbacks unavailable")

        @property
        def fallback_client(self) -> object:
            raise RuntimeError("fallback client unavailable")

    text = build_status_reply(
        instance_name="Demo",
        project_root=tmp_path,
        llm_enabled=True,
        llm_client=BrokenClient(),
    )

    assert "- Chat/Text: aktiv - openai / openai-default" in text
    assert "- Ersatzmodelle: keine (kein aktiver Ersatz fuer Chat/Textantworten)" in text


def test_status_does_not_crash_on_malformed_fallback_configuration(tmp_path: Path) -> None:
    text = build_status_reply(
        instance_name="Demo",
        project_root=tmp_path,
        llm_fallback_models=None,
    )

    assert "- Ersatzmodelle: keine (kein aktiver Ersatz fuer Chat/Textantworten)" in text


def test_status_display_name_cannot_break_status_lines(tmp_path: Path) -> None:
    text = build_status_reply(instance_name="Demo\nInjected\x00\x1b[2J", project_root=tmp_path)

    assert text.splitlines()[0] == "Demo Injected [2J Status:"


def test_status_chat_history_respects_bridge_delegation(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("TEEBOTUS_HISTORY_DISPATCHER_MODE", "bridge")
    monkeypatch.setenv("TEEBOTUS_CODEX_HISTORY_DISPATCH_INSTANCES", "TeeBotus_Logger")
    store = _store(tmp_path)
    store.append_codex_history_item(
        INSTANCE_STATE_ACCOUNT_ID,
        {
            "status": "queued",
            "summary_prefix": "v1.0.0 #0001",
            "project": {"repo_name": "TeeBotus"},
            "summary": {"title": "Delegiert"},
        },
    )

    text = build_status_reply(
        instance_name="Demo",
        project_root=tmp_path,
        account_store=store,
        include_admin_details=True,
    )

    assert "- Codex-History: status=ok queued=1 failed=0 total=1" in text
    assert "problem_statuses=queued:1" not in text


def test_mcp_status_reports_invalid_configuration() -> None:
    assert mcp_tool_status_lines(["not", "a", "mapping"]) == [
        "MCP Tools",
        "- Konfiguration: ungueltig (Mapping erwartet)",
    ]


def test_status_preserves_falsy_invalid_mcp_configuration(tmp_path: Path) -> None:
    text = build_status_reply(
        instance_name="Demo",
        project_root=tmp_path,
        mcp_tools=[],
        include_admin_details=True,
    )

    assert "Konfiguration: ungueltig (Mapping erwartet)" in text


def test_mcp_status_preserves_falsy_mapping_configuration() -> None:
    class FalsyMapping(dict):
        def __bool__(self) -> bool:
            return False

    lines = mcp_tool_status_lines(FalsyMapping({"bibliothekar.search": {"enabled": True}}))

    assert "- Read-only allowlist: bibliothekar.search, memory.search (private)" in lines


def test_mcp_status_reports_invalid_known_tool_configuration() -> None:
    assert mcp_tool_status_lines({"memory.search": None})[-1] == (
        "- Ungueltige Konfiguration: memory.search (Mapping erwartet)"
    )


def test_status_sequence_helpers_sort_sets_but_preserve_ordered_values() -> None:
    class Client:
        fallback_models = {"model-z", "model-a"}

    assert _sequence_status_attr(Client(), "fallback_models") == ["model-a", "model-z"]
    assert _fallback_model_list({"model-z", "model-a"}) == ["model-a", "model-z"]
    assert _runtime_status_sequence_label({"telegram:1", "signal:1"}) == "signal:1,telegram:1"
    assert _runtime_status_sequence_label(["telegram:1", "signal:1"]) == "telegram:1,signal:1"


def test_runtime_status_count_labels_redact_untrusted_names() -> None:
    assert _runtime_status_count_label({"signal\nInjected": 1}) == "signal Injected:1"


def test_proactive_status_respects_explicit_empty_environment(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TEEBOTUS_PROACTIVE_AGENT_INSTANCES", "all")

    lines = _proactive_agent_status_lines(
        account_store=None,
        account_id="",
        instance_name="Demo",
        proactive_model_planner="",
        env={},
    )

    assert "- Scheduler enabled: nein" in lines


def test_proactive_status_parses_string_booleans_safely() -> None:
    class Store:
        def read_agent_state(self, _account_id: str) -> dict[str, object]:
            return {"proactive": {"enabled": "false", "paused": "true"}}

        def read_proactive_outbox(self, _account_id: str) -> list[dict[str, object]]:
            return []

    lines = _proactive_agent_status_lines(
        account_store=Store(),
        account_id="account",
        instance_name="Demo",
        proactive_model_planner="",
        env={},
    )

    assert "- Agent enabled: nein" in lines
    assert "- Agent paused: ja" in lines
    assert _status_bool("0", default=True) is False


def test_proactive_status_survives_malformed_state() -> None:
    class Store:
        def read_agent_state(self, _account_id: str) -> dict[str, object]:
            raise ValueError("malformed proactive state")

    lines = _proactive_agent_status_lines(
        account_store=Store(),
        account_id="account",
        instance_name="Demo",
        proactive_model_planner="",
        env={},
    )

    assert "- Agent enabled: Fehler beim Lesen" in lines
    assert "- Outbox queued: Fehler beim Lesen" in lines


@pytest.mark.parametrize("error", [AccountStoreError("backend unavailable"), ValueError("malformed backend")])
def test_memory_fallback_status_survives_backend_value_errors(error: Exception) -> None:
    class FailingStore:
        @property
        def account_memory_backend(self):
            raise error

    warning = _account_memory_fallback_warning(FailingStore(), "account")

    assert warning == f" warning=memory_backend_unavailable:{error}"


def test_account_secret_health_uses_normalized_instance_name(tmp_path: Path) -> None:
    accounts_root = tmp_path / "instances" / "Demo" / "data" / "accounts"
    accounts_root.mkdir(parents=True)
    seen_instances: list[str] = []

    class Provider:
        def has_secret(self, instance_name: str, _purpose: str) -> bool:
            seen_instances.append(instance_name)
            return False

    lines = account_secret_health_lines(instance_name=" Demo ", project_root=tmp_path, secret_provider=Provider())

    assert seen_instances == ["Demo", "Demo", "Demo"]
    assert lines == ["account_crypto=Demo status=ok mapping=not_required memory=not_required pepper=not_required keyring=not_required"]


def test_account_secret_health_reports_unreadable_account_directory(tmp_path: Path, monkeypatch) -> None:
    accounts_root = tmp_path / "instances" / "Demo" / "data" / "accounts"
    accounts_root.mkdir(parents=True)
    (accounts_root / "accounts").mkdir()
    original_iterdir = Path.iterdir

    def fail_accounts_dir(path: Path):
        if path == accounts_root / "accounts":
            raise OSError("permission denied")
        return original_iterdir(path)

    monkeypatch.setattr(Path, "iterdir", fail_accounts_dir)

    lines = account_secret_health_lines(
        instance_name="Demo",
        project_root=tmp_path,
        secret_provider=FakeSecretStatusProvider(),
    )

    assert lines == [
        "account_crypto=Demo status=broken error=AccountStoreError: could not inspect account directories: permission denied"
    ]


def test_account_memory_index_health_uses_read_only_secret_provider(tmp_path: Path, monkeypatch) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    provider_kwargs: list[dict[str, object]] = []

    def fake_secret_provider(**kwargs: object) -> StaticSecretProvider:
        provider_kwargs.append(dict(kwargs))
        return StaticSecretProvider(b"x" * 32)

    monkeypatch.setattr("TeeBotus.core.status.SecretToolInstanceSecretProvider", fake_secret_provider)

    account_memory_index_health_lines(instance_name="Demo", project_root=tmp_path)

    assert provider_kwargs
    assert all(kwargs.get("create_if_missing") is False for kwargs in provider_kwargs)


def test_account_memory_health_includes_recovery_for_broken_metadata_without_accounts(tmp_path: Path) -> None:
    accounts_root = tmp_path / "instances" / "Demo" / "data" / "accounts"
    accounts_root.mkdir(parents=True)
    (accounts_root / "Account_Index.json").write_text("not encrypted JSON", encoding="utf-8")

    lines = account_memory_index_health_lines(
        instance_name="Demo",
        project_root=tmp_path,
        secret_provider=StaticSecretProvider(b"x" * 32),
    )

    assert any(line.startswith("account_memory_metadata=Demo status=broken") for line in lines)
    assert any(line.startswith("account_memory_recovery=Demo status=needed") for line in lines)


def test_account_memory_health_reports_unreadable_account_directory(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "TeeBotus.core.status._account_memory_account_dirs",
        lambda _path: (_ for _ in ()).throw(OSError("permission denied")),
    )

    lines = account_memory_index_health_lines(instance_name="Demo", project_root=tmp_path)

    assert lines[0] == "account_memory=Demo status=broken error=account_directories_unreadable:OSError: permission denied"
    assert any(line.startswith("account_memory_recovery=Demo status=needed") for line in lines)


def test_account_memory_health_redacts_backend_errors(tmp_path: Path, monkeypatch) -> None:
    account_id = "a" * 128
    account_dir = tmp_path / "instances" / "Demo" / "data" / "accounts" / "accounts" / account_id
    account_dir.mkdir(parents=True)

    class FakeStore:
        def __init__(self, root: Path, *_args, **_kwargs) -> None:
            self.root = Path(root)
            self.accounts_dir = self.root / "accounts"
            self.vault = None

        @property
        def account_memory_backend(self):
            return None

        def _read_account_profile(self, _account_id: str) -> None:
            raise AccountStoreError("token=sk-profile-test-token")

        def check_structured_memory_index(self, _account_id: str, *, require_resolvable: bool, read_only: bool = False):
            raise AccountStoreError("dsn=postgres://user:password@example.invalid/db")

    monkeypatch.setattr("TeeBotus.core.status.AccountStore", FakeStore)

    lines = account_memory_index_health_lines(instance_name="Demo", project_root=tmp_path)
    joined = "\n".join(lines)

    assert "sk-profile-test-token" not in joined
    assert "password@example.invalid" not in joined
    assert "sk-<redacted>" in joined or "postgres://" in joined


@pytest.mark.parametrize(
    ("failure", "expected_error"),
    [
        ("profile", "profile_unreadable:malformed profile"),
        ("index", "malformed memory index"),
    ],
)
def test_account_memory_index_health_survives_malformed_account_state(
    tmp_path: Path,
    monkeypatch,
    failure: str,
    expected_error: str,
) -> None:
    account_id = "a" * 128
    account_dir = tmp_path / "instances" / "Demo" / "data" / "accounts" / "accounts" / account_id
    account_dir.mkdir(parents=True)

    class FakeStore:
        account_memory_backend = None

        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def _read_account_profile(self, _account_id: str) -> dict[str, object]:
            if failure == "profile":
                raise ValueError("malformed profile")
            return {"status": "active"}

        def check_structured_memory_index(
            self,
            _account_id: str,
            *,
            require_resolvable: bool = True,
            read_only: bool = False,
        ) -> object:
            if failure == "index":
                raise ValueError("malformed memory index")
            return SimpleNamespace(ok=True, errors=())

    monkeypatch.delenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", raising=False)
    monkeypatch.setattr("TeeBotus.core.status.AccountStore", FakeStore)

    lines = account_memory_index_health_lines(instance_name="Demo", project_root=tmp_path)

    assert lines == [
        f"account_memory=Demo/{account_id} status=broken error={expected_error}",
        f'account_memory_recovery=Demo status=needed command="python3 -m TeeBotus.admin memory-recovery --instances-dir {tmp_path / "instances"} --instances Demo"',
    ]


def test_account_memory_index_health_survives_malformed_database_account_discovery(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr("TeeBotus.core.status.SecretToolInstanceSecretProvider", lambda **_kwargs: StaticSecretProvider(b"x" * 32))
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="Fresh")

    def fail_database_discovery(_store: object) -> set[str]:
        raise ValueError("malformed database configuration")

    monkeypatch.setattr("TeeBotus.core.status._status_database_account_ids", fail_database_discovery)

    lines = account_memory_index_health_lines(instance_name="Demo", project_root=tmp_path)

    assert lines[0] == (
        "account_memory=Demo status=broken "
        "error=database_account_discovery_failed:ValueError: malformed database configuration"
    )
    assert any(line.startswith(f"account_memory=Demo/{account_id} ") for line in lines)


def test_status_database_account_discovery_filters_malformed_ids(tmp_path: Path, monkeypatch) -> None:
    valid_id = "a" * 128

    class Config:
        path = tmp_path / "Account_Memory.sqlite3"
        dsn = ""

    class Backend:
        config = Config()

    class Store:
        instance_name = "Demo"
        account_memory_backend = Backend()

    monkeypatch.setattr(
        "TeeBotus.core.status._sqlite_memory_account_ids",
        lambda _path, _instance_name: ("../outside", "not-an-account", valid_id),
    )

    assert _status_database_account_ids(Store()) == {valid_id}


def test_account_secret_health_reports_missing_required_memory_secret(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", "sqlite")
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    store.write_memory_entries(account_id, [{"id": "mem_live", "user_text": "Mond"}])
    monkeypatch.setattr(
        "TeeBotus.core.status.SecretToolInstanceSecretProvider",
        lambda **kwargs: FakeSecretStatusProvider({INSTANCE_MAPPING_KEY_PURPOSE}, **kwargs),
    )

    lines = account_secret_health_lines(instance_name="Demo", project_root=tmp_path)

    assert lines == [
        "account_crypto=Demo status=broken mapping=present memory=missing_required pepper=not_required keyring=broken error=keyring:missing_manifest; memory:missing"
    ]


def test_account_secret_health_confirms_required_secret_before_reporting_missing(tmp_path: Path, monkeypatch) -> None:
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    store.write_llm_state(account_id, {"previous_response_id": "resp_1"})
    accounts_root = tmp_path / "instances" / "Demo" / "data" / "accounts"
    (accounts_root / ACCOUNT_KEYRING_FILENAME).write_text(
        json.dumps(
            {
                "schema_version": 1,
                "instance": "Demo",
                "purposes": {
                    INSTANCE_MAPPING_KEY_PURPOSE: {
                        "algorithm": "HMAC-SHA256",
                        "fingerprint": _instance_secret_fingerprint("Demo", INSTANCE_MAPPING_KEY_PURPOSE, b"x" * 32),
                        "purpose": INSTANCE_MAPPING_KEY_PURPOSE,
                    },
                    ACCOUNT_MEMORY_KEY_PURPOSE: {
                        "algorithm": "HMAC-SHA256",
                        "fingerprint": _instance_secret_fingerprint("Demo", ACCOUNT_MEMORY_KEY_PURPOSE, b"x" * 32),
                        "purpose": ACCOUNT_MEMORY_KEY_PURPOSE,
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("TeeBotus.core.status.SecretToolInstanceSecretProvider", lambda **_kwargs: FlakyRequiredSecretProvider())

    lines = account_secret_health_lines(instance_name="Demo", project_root=tmp_path)

    assert lines == [
        "account_crypto=Demo status=ok mapping=present memory=present pepper=not_required keyring=ok"
    ]


def test_account_secret_health_does_not_require_pepper_for_empty_secret_container(tmp_path: Path, monkeypatch) -> None:
    store = _store(tmp_path)
    store.vault.write_json(store.secrets_path, {})
    monkeypatch.setattr(
        "TeeBotus.core.status.SecretToolInstanceSecretProvider",
        lambda **kwargs: FakeSecretStatusProvider({INSTANCE_MAPPING_KEY_PURPOSE}, **kwargs),
    )

    lines = account_secret_health_lines(instance_name="Demo", project_root=tmp_path)

    assert lines == [
        "account_crypto=Demo status=broken mapping=present memory=not_required pepper=not_required keyring=broken error=keyring:missing_manifest"
    ]


def test_account_secret_health_reports_missing_required_pepper(tmp_path: Path, monkeypatch) -> None:
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    store.register_account(account_id)
    monkeypatch.setattr(
        "TeeBotus.core.status.SecretToolInstanceSecretProvider",
        lambda **kwargs: FakeSecretStatusProvider({INSTANCE_MAPPING_KEY_PURPOSE}, **kwargs),
    )

    lines = account_secret_health_lines(instance_name="Demo", project_root=tmp_path)

    assert lines == [
        "account_crypto=Demo status=broken mapping=present memory=not_required pepper=missing_required keyring=broken error=keyring:missing_manifest; pepper:missing"
    ]


def test_account_secret_health_reports_lookup_error_without_leaking_secret(tmp_path: Path, monkeypatch) -> None:
    _make_instance(tmp_path)
    accounts_root = tmp_path / "instances" / "Demo" / "data" / "accounts"
    accounts_root.mkdir(parents=True)
    leaked = "sk-" + "A" * 24
    monkeypatch.setattr(
        "TeeBotus.core.status.SecretToolInstanceSecretProvider",
        lambda **kwargs: FakeSecretStatusProvider(errors={INSTANCE_MAPPING_KEY_PURPOSE: f"secret-tool lookup failed {leaked}"}, **kwargs),
    )

    lines = account_secret_health_lines(instance_name="Demo", project_root=tmp_path)

    assert lines == [
        "account_crypto=Demo status=broken mapping=error memory=not_required pepper=not_required keyring=not_required error=mapping:AccountStoreError: secret-tool lookup failed sk-<redacted>"
    ]
    assert leaked not in lines[0]


def test_account_secret_health_reports_keyring_mismatch_without_leaking_secret(tmp_path: Path, monkeypatch) -> None:
    _make_instance(tmp_path)
    accounts_root = tmp_path / "instances" / "Demo" / "data" / "accounts"
    accounts_root.mkdir(parents=True)
    wrong_fingerprint = _instance_secret_fingerprint("Demo", INSTANCE_MAPPING_KEY_PURPOSE, b"y" * 32)
    (accounts_root / ACCOUNT_KEYRING_FILENAME).write_text(
        json.dumps(
            {
                "schema_version": 1,
                "instance": "Demo",
                "purposes": {
                    INSTANCE_MAPPING_KEY_PURPOSE: {
                        "algorithm": "HMAC-SHA256",
                        "fingerprint": wrong_fingerprint,
                        "purpose": INSTANCE_MAPPING_KEY_PURPOSE,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "TeeBotus.core.status.SecretToolInstanceSecretProvider",
        lambda **kwargs: FakeSecretStatusProvider({INSTANCE_MAPPING_KEY_PURPOSE}, **kwargs),
    )

    lines = account_secret_health_lines(instance_name="Demo", project_root=tmp_path)

    assert lines == [
        "account_crypto=Demo status=broken mapping=present memory=not_required pepper=not_required keyring=broken error=keyring:account-identity-mapping-key:mismatch"
    ]
    assert wrong_fingerprint not in lines[0]


def test_account_secret_health_reports_partial_keyring_for_required_memory(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", "sqlite")
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    store.write_memory_entries(account_id, [{"id": "mem_live", "user_text": "Mond"}])
    accounts_root = tmp_path / "instances" / "Demo" / "data" / "accounts"
    mapping_fingerprint = _instance_secret_fingerprint("Demo", INSTANCE_MAPPING_KEY_PURPOSE, b"x" * 32)
    (accounts_root / ACCOUNT_KEYRING_FILENAME).write_text(
        json.dumps(
            {
                "schema_version": 1,
                "instance": "Demo",
                "purposes": {
                    INSTANCE_MAPPING_KEY_PURPOSE: {
                        "algorithm": "HMAC-SHA256",
                        "fingerprint": mapping_fingerprint,
                        "purpose": INSTANCE_MAPPING_KEY_PURPOSE,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "TeeBotus.core.status.SecretToolInstanceSecretProvider",
        lambda **kwargs: FakeSecretStatusProvider({INSTANCE_MAPPING_KEY_PURPOSE, ACCOUNT_MEMORY_KEY_PURPOSE}, **kwargs),
    )

    lines = account_secret_health_lines(instance_name="Demo", project_root=tmp_path)

    assert lines == [
        "account_crypto=Demo status=broken mapping=present memory=present pepper=not_required keyring=partial error=keyring:missing_required_purpose:account-structured-memory-key"
    ]
    assert mapping_fingerprint not in lines[0]


def test_recent_telegram_recipients_filters_last_seen_window(tmp_path: Path) -> None:
    store = _store(tmp_path)
    fresh = store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    stale = store.resolve_or_create_account("telegram:user:222", display_label="Stale")
    identities = store._load_identities()
    identities["telegram:user:111"]["last_seen_at"] = "2026-06-14T10:00:00+00:00"
    identities["telegram:user:222"]["last_seen_at"] = "2026-06-01T10:00:00+00:00"
    store._save_identities(identities)

    recipients = recent_telegram_recipients(
        store,
        instance_name="Demo",
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert [recipient.chat_id for recipient in recipients] == [111]
    assert recipients[0].account_id == fresh
    assert stale != fresh


def test_recent_telegram_recipients_can_filter_by_adapter_slot(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Slot1")
    store.resolve_or_create_account("telegram:user:222", display_label="Slot2")
    store.update_identity_route("telegram:user:111", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    store.update_identity_route("telegram:user:222", channel="telegram", chat_id="222", chat_type="private", adapter_slot=2)

    recipients = recent_telegram_recipients(
        store,
        instance_name="Demo",
        adapter_slot=2,
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert [(recipient.chat_id, recipient.adapter_slot) for recipient in recipients] == [(222, 2)]


def test_recent_telegram_recipients_ignores_invalid_adapter_slot_filter(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Fresh")

    recipients = recent_telegram_recipients(
        store,
        instance_name="Demo",
        adapter_slot="telegram:broken",  # type: ignore[arg-type]
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert recipients == []


def test_recent_telegram_recipients_skips_invalid_route_adapter_slot(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="BrokenSlot")
    identities = store._load_identities()
    identities["telegram:user:111"]["last_route"] = {
        "channel": "telegram",
        "chat_id": "111",
        "chat_type": "private",
        "adapter_slot": "telegram:broken",
    }
    store._save_identities(identities)

    recipients = recent_telegram_recipients(
        store,
        instance_name="Demo",
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert recipients == []


def test_recent_telegram_recipients_skips_boolean_route_adapter_slot(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="BoolSlot")
    identities = store._load_identities()
    identities["telegram:user:111"]["last_route"] = {
        "channel": "telegram",
        "chat_id": "111",
        "chat_type": "private",
        "adapter_slot": True,
    }
    store._save_identities(identities)

    recipients = recent_telegram_recipients(
        store,
        instance_name="Demo",
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert recipients == []


def test_recent_telegram_recipients_skips_non_private_chat_routes(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Private")
    store.resolve_or_create_account("telegram:user:222", display_label="Group")
    store.resolve_or_create_account("telegram:user:333", display_label="Legacy")
    store.update_identity_route("telegram:user:111", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    store.update_identity_route("telegram:user:222", channel="telegram", chat_id="222", chat_type="group", adapter_slot=1)

    recipients = recent_telegram_recipients(
        store,
        instance_name="Demo",
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert [(recipient.identity_key, recipient.chat_id) for recipient in recipients] == [
        ("telegram:user:111", 111),
        ("telegram:user:333", 333),
    ]


def test_recent_telegram_recipients_skips_blank_route_channel(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="BlankChannel")
    identities = store._load_identities()
    identities["telegram:user:111"]["last_route"] = {
        "channel": "",
        "chat_id": "111",
        "chat_type": "private",
        "adapter_slot": 1,
    }
    store._save_identities(identities)

    recipients = recent_telegram_recipients(
        store,
        instance_name="Demo",
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert recipients == []


def test_recent_telegram_recipients_accepts_legacy_route_without_channel(tmp_path: Path) -> None:
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="LegacyRoute")
    identities = store._load_identities()
    identities["telegram:user:111"]["last_route"] = {
        "chat_id": "111",
        "chat_type": "private",
        "adapter_slot": 1,
    }
    store._save_identities(identities)

    recipients = recent_telegram_recipients(
        store,
        instance_name="Demo",
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert [(recipient.identity_key, recipient.account_id, recipient.chat_id) for recipient in recipients] == [
        ("telegram:user:111", account_id, 111)
    ]


def test_recent_telegram_recipients_skips_blank_route_chat_type(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="BlankType")
    identities = store._load_identities()
    identities["telegram:user:111"]["last_route"] = {
        "channel": "telegram",
        "chat_id": "111",
        "chat_type": "",
        "adapter_slot": 1,
    }
    store._save_identities(identities)

    recipients = recent_telegram_recipients(
        store,
        instance_name="Demo",
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert recipients == []


def test_recent_telegram_recipients_accepts_legacy_route_without_chat_type(tmp_path: Path) -> None:
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="LegacyRoute")
    identities = store._load_identities()
    identities["telegram:user:111"]["last_route"] = {
        "channel": "telegram",
        "chat_id": "111",
        "adapter_slot": 1,
    }
    store._save_identities(identities)

    recipients = recent_telegram_recipients(
        store,
        instance_name="Demo",
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert [(recipient.identity_key, recipient.account_id, recipient.chat_id) for recipient in recipients] == [
        ("telegram:user:111", account_id, 111)
    ]


def test_recent_telegram_recipients_skips_blank_route_chat_id(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="BlankChat")
    identities = store._load_identities()
    identities["telegram:user:111"]["last_route"] = {
        "channel": "telegram",
        "chat_id": "",
        "chat_type": "private",
        "adapter_slot": 1,
    }
    store._save_identities(identities)

    recipients = recent_telegram_recipients(
        store,
        instance_name="Demo",
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert recipients == []


def test_recent_telegram_recipients_skips_zero_route_chat_id(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="ZeroChat")
    identities = store._load_identities()
    identities["telegram:user:111"]["last_route"] = {
        "channel": "telegram",
        "chat_id": "0",
        "chat_type": "private",
        "adapter_slot": 1,
    }
    store._save_identities(identities)

    recipients = recent_telegram_recipients(
        store,
        instance_name="Demo",
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert recipients == []


def test_recent_telegram_recipients_accepts_legacy_route_without_chat_id(tmp_path: Path) -> None:
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="LegacyRoute")
    identities = store._load_identities()
    identities["telegram:user:111"]["last_route"] = {
        "channel": "telegram",
        "chat_type": "private",
        "adapter_slot": 1,
    }
    store._save_identities(identities)

    recipients = recent_telegram_recipients(
        store,
        instance_name="Demo",
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert [(recipient.identity_key, recipient.account_id, recipient.chat_id) for recipient in recipients] == [
        ("telegram:user:111", account_id, 111)
    ]


def test_recent_telegram_recipients_skips_negative_legacy_user_chat_id(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:-100123", display_label="Group Shaped")

    recipients = recent_telegram_recipients(
        store,
        instance_name="Demo",
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert recipients == []


def test_recent_telegram_recipients_skips_invalid_account_id(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Broken")
    identities = store._load_identities()
    identities["telegram:user:111"]["account_id"] = "not-a-valid-account-id"
    store._save_identities(identities)

    recipients = recent_telegram_recipients(
        store,
        instance_name="Demo",
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert recipients == []


def test_recent_telegram_recipients_accepts_routed_telegram_fallback_identity(tmp_path: Path) -> None:
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:username:ada", display_label="Ada")
    store.update_identity_route("telegram:username:ada", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)

    recipients = recent_telegram_recipients(
        store,
        instance_name="Demo",
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert [(recipient.identity_key, recipient.account_id, recipient.chat_id) for recipient in recipients] == [
        ("telegram:username:ada", account_id, 111)
    ]


def test_recent_telegram_recipients_deduplicates_same_account_route(tmp_path: Path) -> None:
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="Ada")
    identities = store._load_identities()
    username_payload = dict(identities["telegram:user:111"])
    username_payload["identity_key"] = "telegram:username:ada"
    identities["telegram:username:ada"] = username_payload
    store._save_identities(identities)
    store.update_identity_route("telegram:user:111", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    store.update_identity_route("telegram:username:ada", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)

    recipients = recent_telegram_recipients(
        store,
        instance_name="Demo",
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert [(recipient.identity_key, recipient.account_id, recipient.chat_id) for recipient in recipients] == [
        ("telegram:user:111", account_id, 111)
    ]


def test_recent_telegram_recipients_deduplicates_duplicate_chat_route_across_accounts(tmp_path: Path) -> None:
    store = _store(tmp_path)
    canonical_account_id = store.resolve_or_create_account("telegram:user:111", display_label="Ada")
    duplicate_account_id = store.resolve_or_create_account("telegram:username:ada", display_label="Ada Duplicate")
    store.update_identity_route("telegram:user:111", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    store.update_identity_route("telegram:username:ada", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)

    recipients = recent_telegram_recipients(
        store,
        instance_name="Demo",
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert [(recipient.identity_key, recipient.account_id, recipient.chat_id) for recipient in recipients] == [
        ("telegram:user:111", canonical_account_id, 111)
    ]
    assert duplicate_account_id != canonical_account_id


def test_notify_recent_telegram_users_sends_once_for_duplicate_chat_route_accounts(tmp_path: Path) -> None:
    store = _store(tmp_path)
    canonical_account_id = store.resolve_or_create_account("telegram:user:111", display_label="Ada")
    duplicate_account_id = store.resolve_or_create_account("telegram:username:ada", display_label="Ada Duplicate")
    store.update_identity_route("telegram:user:111", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    store.update_identity_route("telegram:username:ada", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    sent: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: sent.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 1
    assert sent == [111]
    assert duplicate_account_id != canonical_account_id


def test_notify_recent_telegram_users_skips_sent_duplicate_chat_route_across_accounts(tmp_path: Path) -> None:
    store = _store(tmp_path)
    canonical_account_id = store.resolve_or_create_account("telegram:user:111", display_label="Ada")
    duplicate_account_id = store.resolve_or_create_account("telegram:username:ada", display_label="Ada Duplicate")
    store.update_identity_route("telegram:user:111", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    store.update_identity_route("telegram:username:ada", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps({"versions": {"1.0.3": {"sent_identities": ["telegram:username:ada"], "failed_identities": {}}}}),
        encoding="utf-8",
    )
    sent: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: sent.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 0
    assert sent == []
    assert canonical_account_id != duplicate_account_id


def test_recent_telegram_recipients_deduplicates_account_slot_to_newest_route(tmp_path: Path) -> None:
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="Ada")
    identities = store._load_identities()
    user_payload = dict(identities["telegram:user:111"])
    user_payload["last_seen_at"] = "2026-06-13T12:00:00+00:00"
    user_payload["last_route"] = {
        "channel": "telegram",
        "chat_id": "111",
        "chat_type": "private",
        "adapter_slot": 1,
    }
    username_payload = dict(user_payload)
    username_payload["identity_key"] = "telegram:username:ada"
    username_payload["last_seen_at"] = "2026-06-14T11:59:00+00:00"
    username_payload["last_route"] = {
        "channel": "telegram",
        "chat_id": "222",
        "chat_type": "private",
        "adapter_slot": 1,
    }
    identities["telegram:user:111"] = user_payload
    identities["telegram:username:ada"] = username_payload
    store._save_identities(identities)

    recipients = recent_telegram_recipients(
        store,
        instance_name="Demo",
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert [(recipient.identity_key, recipient.account_id, recipient.chat_id) for recipient in recipients] == [
        ("telegram:username:ada", account_id, 222)
    ]


def test_notify_recent_telegram_users_for_version_is_idempotent(tmp_path: Path) -> None:
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    store.write_memory_index(account_id, {"memories": [{"text": "youtube transkript"}]})
    sent: list[tuple[int, str]] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, text: sent.append((chat_id, text)),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )
    count_again = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, text: sent.append((chat_id, text)),
        now=datetime(2026, 6, 14, 12, 1, tzinfo=timezone.utc),
    )

    assert count == 1
    assert count_again == 0
    assert len(sent) == 1
    assert sent[0][0] == 111
    assert "Version 1.0.3" in sent[0][1]
    assert "https://github.com/H234598/TeeBotus" in sent[0][1]
    assert "ffmpeg" in sent[0][1]


def test_notify_recent_telegram_users_serializes_parallel_runs(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    first_send_started = threading.Event()
    second_send_started = threading.Event()
    release_first_send = threading.Event()
    results: list[int] = []
    errors: list[Exception] = []

    def send_message(chat_id: int, _text: str) -> None:
        if not first_send_started.is_set():
            first_send_started.set()
            assert release_first_send.wait(2)
            return
        second_send_started.set()

    def run_notification() -> None:
        try:
            results.append(
                notify_recent_telegram_users_for_version(
                    version="1.0.3",
                    instances_dir=tmp_path / "instances",
                    instance_name="Demo",
                    account_store=store,
                    send_message=send_message,
                    now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
                )
            )
        except Exception as exc:  # pragma: no cover - failure is asserted below.
            errors.append(exc)

    first_thread = threading.Thread(target=run_notification)
    second_thread = threading.Thread(target=run_notification)
    first_thread.start()
    assert first_send_started.wait(2)
    second_thread.start()
    assert not second_send_started.wait(0.1)
    release_first_send.set()
    first_thread.join(timeout=2)
    second_thread.join(timeout=2)

    assert not first_thread.is_alive()
    assert not second_thread.is_alive()
    assert errors == []
    assert sorted(results) == [0, 1]


@pytest.mark.parametrize(
    "instance_name",
    [
        "../Evil",
        "..",
        ".",
        "Demo/../../etc",
        "Demo\\Backup",
    ],
)
def test_notify_recent_telegram_users_rejects_unsafe_instance_name(tmp_path: Path, instance_name: str) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Fresh")

    with pytest.raises(ValueError, match="instance name"):
        notify_recent_telegram_users_for_version(
            version="1.0.3",
            instances_dir=tmp_path / "instances",
            instance_name=instance_name,
            account_store=store,
            send_message=lambda _chat_id, _text: None,
        )


def test_notify_recent_telegram_users_normalizes_version_key(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    sent: list[tuple[int, str]] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, text: sent.append((chat_id, text)),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )
    count_again = notify_recent_telegram_users_for_version(
        version="v1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, text: sent.append((chat_id, text)),
        now=datetime(2026, 6, 14, 12, 1, tzinfo=timezone.utc),
    )
    state = json.loads((tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json").read_text(encoding="utf-8"))

    assert count == 1
    assert count_again == 0
    assert len(sent) == 1
    assert list(state["versions"]) == ["1.0.3"]
    assert "Version 1.0.3" in sent[0][1]


def test_version_key_normalization_removes_only_single_semver_prefix() -> None:
    assert _normalize_version_key("v1.0.3") == "1.0.3"
    assert _normalize_version_key("V1.0.3") == "1.0.3"
    assert _normalize_version_key("v") == ""
    assert _normalize_version_key("V") == ""
    assert _normalize_version_key("vv1.0.3") == "vv1.0.3"
    assert _normalize_version_key("version1") == "version1"


def test_version_key_normalization_strips_control_characters() -> None:
    assert _normalize_version_key("v1.0.3\nRepo: https://evil.example\x00") == "1.0.3 Repo: https://evil.example"


def test_notify_recent_telegram_users_skips_empty_normalized_version(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    sent: list[int] = []
    skips: list[str] = []

    count = notify_recent_telegram_users_for_version(
        version="v",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: sent.append(chat_id),
        on_skip=skips.append,
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 0
    assert sent == []
    assert skips == ["version is empty"]
    assert not state_path.exists()


def test_notify_recent_telegram_users_removes_empty_legacy_state_on_empty_version(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "": {"sent_identities": ["telegram:user:999"], "failed_identities": {}},
                    "v": {"sent_identities": ["telegram:user:888"], "failed_identities": {}},
                }
            }
        ),
        encoding="utf-8",
    )
    sent: list[int] = []
    skips: list[str] = []

    count = notify_recent_telegram_users_for_version(
        version="v",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: sent.append(chat_id),
        on_skip=skips.append,
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 0
    assert sent == []
    assert skips == ["version is empty"]
    assert not state_path.exists()


def test_notify_recent_telegram_users_skips_empty_normalized_version_without_sqlite_state(
    tmp_path: Path,
    monkeypatch,
) -> None:
    sqlite_path = tmp_path / "memory.sqlite3"
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", "sqlite")
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_SQLITE_PATH", str(sqlite_path))
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    sent: list[int] = []
    skips: list[str] = []

    count = notify_recent_telegram_users_for_version(
        version="v",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: sent.append(chat_id),
        on_skip=skips.append,
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 0
    assert sent == []
    assert skips == ["version is empty"]
    assert not state_path.exists()
    backend = store.account_memory_backend
    assert backend is not None
    assert backend.read_collection(INSTANCE_STATE_ACCOUNT_ID, "version_notifications") == []


def test_notify_recent_telegram_users_removes_empty_sqlite_state_on_empty_version(
    tmp_path: Path,
    monkeypatch,
) -> None:
    sqlite_path = tmp_path / "memory.sqlite3"
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", "sqlite")
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_SQLITE_PATH", str(sqlite_path))
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    backend = store.account_memory_backend
    assert backend is not None
    backend.write_collection(INSTANCE_STATE_ACCOUNT_ID, "version_notifications", [{"versions": {}}])
    sent: list[int] = []
    skips: list[str] = []

    count = notify_recent_telegram_users_for_version(
        version="v",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: sent.append(chat_id),
        on_skip=skips.append,
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 0
    assert sent == []
    assert skips == ["version is empty"]
    assert backend.read_collection(INSTANCE_STATE_ACCOUNT_ID, "version_notifications") == []


def test_notify_recent_telegram_users_drops_empty_legacy_version_keys(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "": {"sent_identities": ["telegram:user:999"], "failed_identities": {}},
                    "v": {"sent_identities": ["telegram:user:888"], "failed_identities": {}},
                }
            }
        ),
        encoding="utf-8",
    )
    sent: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: sent.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 1
    assert sent == [111]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert list(state["versions"]) == ["1.0.3"]
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111"]


def test_version_notification_state_normalization_prefers_exact_version_metadata() -> None:
    state = _normalize_state(
        {
            "versions": {
                "1.0.3": {
                    "sent_identities": ["telegram:user:111"],
                    "failed_identities": {},
                    "updated_at": "2026-06-14T12:00:00+00:00",
                },
                "v1.0.3": {
                    "sent_identities": ["telegram:user:222"],
                    "failed_identities": {},
                    "updated_at": "2026-06-14T11:00:00+00:00",
                },
            }
        }
    )

    assert list(state["versions"]) == ["1.0.3"]
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111", "telegram:user:222"]
    assert state["versions"]["1.0.3"]["updated_at"] == "2026-06-14T12:00:00+00:00"


def test_version_notification_state_normalization_keeps_newest_updated_at() -> None:
    state = _normalize_state(
        {
            "versions": {
                "1.0.3": {
                    "sent_identities": ["telegram:user:111"],
                    "failed_identities": {},
                    "updated_at": "2026-06-14T11:00:00+00:00",
                },
                "v1.0.3": {
                    "sent_identities": ["telegram:user:222"],
                    "failed_identities": {},
                    "updated_at": "2026-06-14T12:00:00+00:00",
                },
            }
        }
    )

    assert list(state["versions"]) == ["1.0.3"]
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111", "telegram:user:222"]
    assert state["versions"]["1.0.3"]["updated_at"] == "2026-06-14T12:00:00+00:00"


def test_version_notification_state_normalization_drops_failed_identity_after_sent_identity() -> None:
    state = _normalize_state(
        {
            "versions": {
                "1.0.3": {
                    "sent_identities": ["telegram:user:111"],
                    "failed_identities": {
                        "telegram:user:111": {
                            "adapter_slot": 1,
                            "chat_id": 111,
                            "reason": "chat not found",
                        },
                        "telegram:user:222": {
                            "adapter_slot": 1,
                            "chat_id": 222,
                            "reason": "chat not found",
                        },
                    },
                }
            }
        }
    )

    assert state["versions"]["1.0.3"]["failed_identities"] == {
        "telegram:user:222": {
            "adapter_slot": 1,
            "chat_id": 222,
            "reason": "chat not found",
        }
    }
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111"]


def test_version_notification_state_normalization_drops_invalid_timestamps() -> None:
    state = _normalize_state(
        {
            "versions": {
                "1.0.3": {
                    "updated_at": "2026-06-14T12:00:00+00:00\nBAD",
                    "failed_identities": {
                        "telegram:user:111": {
                            "adapter_slot": 1,
                            "chat_id": 111,
                            "failed_at": "not-a-date\nBAD",
                            "reason": "chat not found",
                        }
                    },
                }
            }
        }
    )

    version_state = state["versions"]["1.0.3"]
    failure = version_state["failed_identities"]["telegram:user:111"]
    assert "updated_at" not in version_state
    assert "failed_at" not in failure
    assert failure["chat_id"] == 111


def test_version_notification_state_normalization_drops_unknown_version_state_fields() -> None:
    state = _normalize_state(
        {
            "versions": {
                "1.0.3": {
                    "sent_identities": ["telegram:user:111"],
                    "failed_identities": {},
                    "updated_at": "2026-06-14T12:00:00+00:00",
                    "debug": {"secret": "raw"},
                    "notes": ["keep out"],
                }
            }
        }
    )

    assert state["versions"]["1.0.3"] == {
        "failed_identities": {},
        "sent_identities": ["telegram:user:111"],
        "updated_at": "2026-06-14T12:00:00+00:00",
    }


def test_version_notification_state_normalization_drops_unknown_top_level_fields() -> None:
    state = _normalize_state(
        {
            "versions": {"1.0.3": {"sent_identities": ["telegram:user:111"]}},
            "debug": {"secret": "raw"},
            "schema_version": 99,
        }
    )

    assert state == {"versions": {"1.0.3": {"sent_identities": ["telegram:user:111"]}}}


def test_version_notification_state_normalization_drops_empty_version_states() -> None:
    state = _normalize_state(
        {
            "versions": {
                "1.0.3": {"debug": {"secret": "raw"}},
                "1.0.4": {},
            }
        }
    )

    assert state == {"versions": {}}


def test_version_notification_state_normalization_drops_empty_delivery_containers() -> None:
    state = _normalize_state(
        {
            "versions": {
                "1.0.3": {
                    "sent_identities": [],
                    "failed_identities": {},
                },
            }
        }
    )

    assert state == {"versions": {}}


def test_version_notification_plaintext_writer_normalizes_state(tmp_path: Path) -> None:
    store = _store(tmp_path)
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"

    _write_state(
        store,
        state_path,
        {
            "versions": {
                "1.0.3": {
                    "sent_identities": [" telegram:user:111 "],
                    "debug": {"secret": "raw"},
                }
            },
            "debug": {"secret": "raw"},
        },
    )

    assert json.loads(state_path.read_text(encoding="utf-8")) == {
        "versions": {"1.0.3": {"sent_identities": ["telegram:user:111"]}}
    }


def test_version_notification_plaintext_writer_rejects_invalid_instances_dir(tmp_path: Path) -> None:
    store = _store(tmp_path)
    invalid_instances_dir = Path(f"{tmp_path}\x00invalid")

    with pytest.raises(ValueError, match="instances directory"):
        _write_state(
            store,
            invalid_instances_dir,
            "Demo",
            {"versions": {}},
        )


def test_version_notification_state_normalization_cleans_nested_identity_state() -> None:
    state = _normalize_state(
        {
            "versions": {
                "1.0.3": {
                    "sent_identities": [" telegram:user:111 ", "", 123],
                    "failed_identities": {
                        " telegram:user:222 ": {
                            "account_id": "b" * 128,
                            "adapter_slot": 1,
                            "chat_id": 222,
                        },
                        "": {"chat_id": 999},
                        123: {"chat_id": 123},
                    },
                }
            }
        }
    )

    version_state = state["versions"]["1.0.3"]
    assert version_state["sent_identities"] == ["telegram:user:111"]
    assert list(version_state["failed_identities"]) == ["telegram:user:222"]


def test_version_notification_state_normalization_drops_malformed_failure_payloads() -> None:
    state = _normalize_state(
        {
            "versions": {
                "1.0.3": {
                    "failed_identities": {
                        "telegram:user:111": "broken",
                        "telegram:user:222": {"reason": "legacy route missing"},
                    }
                }
            }
        }
    )

    failures = state["versions"]["1.0.3"]["failed_identities"]
    assert list(failures) == ["telegram:user:222"]
    assert failures["telegram:user:222"]["reason"] == "legacy route missing"


def test_version_notification_state_normalization_drops_empty_failure_payloads() -> None:
    state = _normalize_state(
        {
            "versions": {
                "1.0.3": {
                    "failed_identities": {
                        "telegram:user:111": {},
                        "telegram:user:222": {
                            "account_id": "not-a-valid-account-id",
                            "adapter_slot": 0,
                            "chat_id": 0,
                            "reason": {"not": "text"},
                        },
                        "telegram:user:333": {"reason": "legacy route missing"},
                    }
                }
            }
        }
    )

    failures = state["versions"]["1.0.3"]["failed_identities"]
    assert list(failures) == ["telegram:user:333"]
    assert failures["telegram:user:333"]["reason"] == "legacy route missing"


def test_version_notification_state_normalization_drops_invalid_failure_account_id() -> None:
    state = _normalize_state(
        {
            "versions": {
                "1.0.3": {
                    "failed_identities": {
                        "telegram:user:111": {
                            "account_id": "not-a-valid-account-id",
                            "adapter_slot": 1,
                            "chat_id": 111,
                            "reason": "chat not found",
                        }
                    }
                }
            }
        }
    )

    failure = state["versions"]["1.0.3"]["failed_identities"]["telegram:user:111"]
    assert "account_id" not in failure
    assert failure["chat_id"] == 111
    assert failure["adapter_slot"] == 1


def test_version_notification_state_normalization_drops_invalid_failure_route_fields() -> None:
    state = _normalize_state(
        {
            "versions": {
                "1.0.3": {
                    "failed_identities": {
                        "telegram:user:111": {
                            "adapter_slot": True,
                            "chat_id": 0,
                            "reason": "bad route",
                        },
                        "telegram:user:222": {
                            "adapter_slot": "2",
                            "chat_id": "222",
                            "reason": "valid route",
                        },
                    }
                }
            }
        }
    )

    failures = state["versions"]["1.0.3"]["failed_identities"]
    assert "adapter_slot" not in failures["telegram:user:111"]
    assert "chat_id" not in failures["telegram:user:111"]
    assert failures["telegram:user:222"]["adapter_slot"] == 2
    assert failures["telegram:user:222"]["chat_id"] == 222


def test_version_notification_state_normalization_sanitizes_failure_reason() -> None:
    state = _normalize_state(
        {
            "versions": {
                "1.0.3": {
                    "failed_identities": {
                        "telegram:user:111": {
                            "adapter_slot": 1,
                            "chat_id": 111,
                            "reason": "Bad\x00Request\nchat not found",
                        },
                        "telegram:user:222": {
                            "adapter_slot": 1,
                            "chat_id": 222,
                            "reason": {"not": "text"},
                        },
                    }
                }
            }
        }
    )

    failures = state["versions"]["1.0.3"]["failed_identities"]
    assert failures["telegram:user:111"]["reason"] == "Bad Request chat not found"
    assert "reason" not in failures["telegram:user:222"]


def test_version_notification_state_normalization_drops_unknown_failure_payload_fields() -> None:
    state = _normalize_state(
        {
            "versions": {
                "1.0.3": {
                    "failed_identities": {
                        "telegram:user:111": {
                            "adapter_slot": 1,
                            "chat_id": 111,
                            "reason": "chat not found",
                            "debug": {"secret": "raw"},
                            "attempts": [1, 2],
                        }
                    }
                }
            }
        }
    )

    failure = state["versions"]["1.0.3"]["failed_identities"]["telegram:user:111"]
    assert failure == {"adapter_slot": 1, "chat_id": 111, "reason": "chat not found"}


def test_version_notification_state_normalization_drops_empty_telegram_identity_keys() -> None:
    state = _normalize_state(
        {
            "versions": {
                "1.0.3": {
                    "sent_identities": ["telegram:", "telegram:user:111"],
                    "failed_identities": {
                        "telegram:": {
                            "adapter_slot": 1,
                            "chat_id": 111,
                            "reason": "chat not found",
                        },
                        "telegram:user:222": {
                            "adapter_slot": 1,
                            "chat_id": 222,
                            "reason": "chat not found",
                        },
                    },
                }
            }
        }
    )

    version_state = state["versions"]["1.0.3"]
    assert version_state["sent_identities"] == ["telegram:user:111"]
    assert list(version_state["failed_identities"]) == ["telegram:user:222"]


def test_version_notification_state_normalization_drops_control_character_identity_keys() -> None:
    state = _normalize_state(
        {
            "versions": {
                "1.0.3": {
                    "sent_identities": ["telegram:user:111\x00bad", "telegram:user:222"],
                    "failed_identities": {
                        "telegram:user:111\x00bad": {
                            "adapter_slot": 1,
                            "chat_id": 111,
                            "reason": "chat not found",
                        },
                        "telegram:user:333": {
                            "adapter_slot": 1,
                            "chat_id": 333,
                            "reason": "chat not found",
                        },
                    },
                }
            }
        }
    )

    version_state = state["versions"]["1.0.3"]
    assert version_state["sent_identities"] == ["telegram:user:222"]
    assert list(version_state["failed_identities"]) == ["telegram:user:333"]


def test_version_notification_state_normalization_keeps_complete_failure_payload() -> None:
    state = _normalize_state(
        {
            "versions": {
                "v1.0.3": {
                    "failed_identities": {
                        "telegram:user:111": {
                            "adapter_slot": 1,
                            "chat_id": 111,
                            "reason": "chat not found",
                        }
                    }
                },
                "1.0.3": {
                    "failed_identities": {
                        "telegram:user:111": {
                            "reason": "legacy row without route",
                        }
                    }
                },
            }
        }
    )

    failure = state["versions"]["1.0.3"]["failed_identities"]["telegram:user:111"]
    assert failure["chat_id"] == 111
    assert failure["adapter_slot"] == 1
    assert failure["reason"] == "chat not found"


def test_version_notification_state_normalization_merges_failure_payload_fields() -> None:
    account_id = "a" * 128
    state = _normalize_state(
        {
            "versions": {
                "v1.0.3": {
                    "failed_identities": {
                        "telegram:user:111": {
                            "account_id": account_id,
                            "adapter_slot": 1,
                            "chat_id": 111,
                            "failed_at": "2026-06-14T11:00:00+00:00",
                            "reason": "chat not found",
                        }
                    }
                },
                "1.0.3": {
                    "failed_identities": {
                        "telegram:user:111": {
                            "adapter_slot": 1,
                            "chat_id": 111,
                            "reason": "Bad Request: chat not found",
                        }
                    }
                },
            }
        }
    )

    failure = state["versions"]["1.0.3"]["failed_identities"]["telegram:user:111"]
    assert failure["account_id"] == account_id
    assert failure["failed_at"] == "2026-06-14T11:00:00+00:00"
    assert failure["reason"] == "Bad Request: chat not found"


def test_version_notification_state_normalization_keeps_newest_failed_at() -> None:
    state = _normalize_state(
        {
            "versions": {
                "v1.0.3": {
                    "failed_identities": {
                        "telegram:user:111": {
                            "adapter_slot": 2,
                            "chat_id": 222,
                            "failed_at": "2026-06-14T12:00:00+00:00",
                            "reason": "newer failure",
                        }
                    }
                },
                "1.0.3": {
                    "failed_identities": {
                        "telegram:user:111": {
                            "adapter_slot": 1,
                            "chat_id": 111,
                            "failed_at": "2026-06-14T11:00:00+00:00",
                            "reason": "older failure",
                        }
                    }
                },
            }
        }
    )

    failure = state["versions"]["1.0.3"]["failed_identities"]["telegram:user:111"]
    assert failure["adapter_slot"] == 2
    assert failure["chat_id"] == 222
    assert failure["failed_at"] == "2026-06-14T12:00:00+00:00"
    assert failure["reason"] == "newer failure"


def test_version_notification_state_normalization_keeps_valid_failure_route_over_invalid_route() -> None:
    state = _normalize_state(
        {
            "versions": {
                "v1.0.3": {
                    "failed_identities": {
                        "telegram:user:111": {
                            "adapter_slot": 1,
                            "chat_id": 111,
                            "reason": "valid failure route",
                        }
                    }
                },
                "1.0.3": {
                    "failed_identities": {
                        "telegram:user:111": {
                            "adapter_slot": 1,
                            "chat_id": 0,
                            "reason": "invalid failure route",
                        }
                    }
                },
            }
        }
    )

    failure = state["versions"]["1.0.3"]["failed_identities"]["telegram:user:111"]
    assert failure["adapter_slot"] == 1
    assert failure["chat_id"] == 111
    assert failure["reason"] == "valid failure route"


def test_version_notification_state_normalization_replaces_invalid_failure_route_with_valid_route() -> None:
    state = _normalize_state(
        {
            "versions": {
                "v1.0.3": {
                    "failed_identities": {
                        "telegram:user:111": {
                            "adapter_slot": 0,
                            "chat_id": 0,
                            "reason": "invalid failure route",
                        }
                    }
                },
                "1.0.3": {
                    "failed_identities": {
                        "telegram:user:111": {
                            "adapter_slot": 1,
                            "chat_id": 111,
                            "reason": "valid failure route",
                        }
                    }
                },
            }
        }
    )

    failure = state["versions"]["1.0.3"]["failed_identities"]["telegram:user:111"]
    assert failure["adapter_slot"] == 1
    assert failure["chat_id"] == 111
    assert failure["reason"] == "valid failure route"


def test_notify_recent_telegram_users_migrates_legacy_prefixed_version_key(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "v1.0.3": {
                        "sent_identities": ["telegram:user:111"],
                        "failed_identities": {},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    sent: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, text: sent.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )
    state = json.loads(state_path.read_text(encoding="utf-8"))

    assert count == 0
    assert sent == []
    assert list(state["versions"]) == ["1.0.3"]
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111"]


def test_notify_recent_telegram_users_continues_after_send_error(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Broken")
    store.resolve_or_create_account("telegram:user:222", display_label="Working")
    sent: list[int] = []
    errors: list[str] = []

    def send_message(chat_id: int, text: str) -> None:
        if chat_id == 111:
            raise RuntimeError("chat not found")
        sent.append(chat_id)

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=send_message,
        on_error=lambda recipient, exc: errors.append(f"{recipient.identity_key}: {exc}"),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 1
    assert sent == [222]
    assert errors == ["telegram:user:111: chat not found"]


def test_notify_recent_telegram_users_does_not_retry_permanent_delivery_error(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Broken")
    attempts: list[int] = []

    def send_message(chat_id: int, text: str) -> None:
        attempts.append(chat_id)
        raise RuntimeError('Telegram HTTP error 400: {"description":"Bad Request: chat not found"}')

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=send_message,
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )
    count_again = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=send_message,
        now=datetime(2026, 6, 14, 12, 1, tzinfo=timezone.utc),
    )
    state = json.loads((tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json").read_text(encoding="utf-8"))

    assert count == 0
    assert count_again == 0
    assert attempts == [111]
    failed = state["versions"]["1.0.3"]["failed_identities"]["telegram:user:111"]
    assert failed["account_id"] == store.get_account_for_identity("telegram:user:111")
    assert failed["chat_id"] == 111
    assert failed["adapter_slot"] == 1
    assert "chat not found" in failed["reason"]


def test_notify_recent_telegram_users_canonicalizes_direct_permanent_failure_account_id(tmp_path: Path) -> None:
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="Broken")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.3": {
                        "failed_identities": {
                            "telegram:user:111": {
                                "adapter_slot": 1,
                                "chat_id": 111,
                                "reason": "chat not found",
                            }
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    attempts: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: attempts.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 0
    assert attempts == []
    state = json.loads(state_path.read_text(encoding="utf-8"))
    failed = state["versions"]["1.0.3"]["failed_identities"]["telegram:user:111"]
    assert failed["account_id"] == account_id
    assert failed["chat_id"] == 111
    assert failed["adapter_slot"] == 1
    assert failed["reason"] == "chat not found"


def test_notify_recent_telegram_users_does_not_retry_cannot_initiate_conversation_error(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Blocked")
    attempts: list[int] = []

    def send_message(chat_id: int, text: str) -> None:
        attempts.append(chat_id)
        raise RuntimeError("bot can't initiate conversation with a user")

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=send_message,
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )
    count_again = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=send_message,
        now=datetime(2026, 6, 14, 12, 1, tzinfo=timezone.utc),
    )

    assert count == 0
    assert count_again == 0
    assert attempts == [111]


def test_notify_recent_telegram_users_does_not_retry_permanent_delivery_error_across_versions(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Broken")
    attempts: list[int] = []

    def send_message(chat_id: int, text: str) -> None:
        attempts.append(chat_id)
        raise RuntimeError('Telegram HTTP error 400: {"description":"Bad Request: chat not found"}')

    first_count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=send_message,
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )
    next_count = notify_recent_telegram_users_for_version(
        version="1.0.4",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=send_message,
        now=datetime(2026, 6, 14, 12, 1, tzinfo=timezone.utc),
    )
    state = json.loads((tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json").read_text(encoding="utf-8"))

    assert first_count == 0
    assert next_count == 0
    assert attempts == [111]
    assert state["versions"]["1.0.4"]["failed_identities"]["telegram:user:111"]["chat_id"] == 111


def test_notify_recent_telegram_users_retries_cross_version_failure_after_route_change(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Moved")
    attempts: list[int] = []
    sent: list[int] = []

    def send_message(chat_id: int, text: str) -> None:
        attempts.append(chat_id)
        if chat_id == 111:
            raise RuntimeError('Telegram HTTP error 400: {"description":"Bad Request: chat not found"}')
        sent.append(chat_id)

    notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=send_message,
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )
    store.update_identity_route("telegram:user:111", channel="telegram", chat_id="222", chat_type="private", adapter_slot=1)
    count = notify_recent_telegram_users_for_version(
        version="1.0.4",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=send_message,
        now=datetime(2026, 6, 14, 12, 1, tzinfo=timezone.utc),
    )

    assert attempts == [111, 222]
    assert sent == [222]
    assert count == 1


def test_notify_recent_telegram_users_ignores_historical_failure_after_later_alias_success(tmp_path: Path) -> None:
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:username:ada", display_label="Ada")
    store.update_identity_route("telegram:username:ada", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": [],
                        "failed_identities": {
                            "telegram:user:111": {
                                "adapter_slot": 1,
                                "chat_id": 111,
                                "reason": "chat not found",
                            }
                        },
                    },
                    "1.0.4": {
                        "sent_identities": ["telegram:username:ada"],
                        "failed_identities": {},
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    attempts: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.5",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: attempts.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )
    state = json.loads(state_path.read_text(encoding="utf-8"))

    assert count == 1
    assert attempts == [111]
    assert state["versions"]["1.0.5"]["sent_identities"] == ["telegram:username:ada"]
    assert state["versions"]["1.0.5"]["failed_identities"] == {}
    assert account_id


def test_notify_recent_telegram_users_clears_historical_alias_failure_after_encoded_user_success(tmp_path: Path) -> None:
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:username:ada", display_label="Ada")
    store.update_identity_route("telegram:username:ada", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": [],
                        "failed_identities": {
                            "telegram:username:ada": {
                                "adapter_slot": 1,
                                "chat_id": 111,
                                "reason": "chat not found",
                            }
                        },
                    },
                    "1.0.4": {
                        "sent_identities": ["telegram:user:111"],
                        "failed_identities": {},
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    attempts: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.5",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: attempts.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )
    state = json.loads(state_path.read_text(encoding="utf-8"))

    assert count == 1
    assert attempts == [111]
    assert state["versions"]["1.0.5"]["sent_identities"] == ["telegram:username:ada"]
    assert state["versions"]["1.0.5"]["failed_identities"] == {}
    assert account_id


def test_notify_recent_telegram_users_does_not_treat_future_failure_as_historical(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Ada")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.5": {
                        "sent_identities": [],
                        "failed_identities": {
                            "telegram:user:111": {
                                "adapter_slot": 1,
                                "chat_id": 111,
                                "reason": "chat not found",
                            }
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    attempts: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.4",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: attempts.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )
    state = json.loads(state_path.read_text(encoding="utf-8"))

    assert count == 1
    assert attempts == [111]
    assert state["versions"]["1.0.4"]["sent_identities"] == ["telegram:user:111"]
    assert state["versions"]["1.0.4"]["failed_identities"] == {}


def test_notify_recent_telegram_users_treats_prerelease_failure_as_historical(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Ada")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.4-rc.1": {
                        "sent_identities": [],
                        "failed_identities": {
                            "telegram:user:111": {
                                "adapter_slot": 1,
                                "chat_id": 111,
                                "reason": "chat not found",
                            }
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    attempts: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.4",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: attempts.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )
    state = json.loads(state_path.read_text(encoding="utf-8"))

    assert count == 0
    assert attempts == []
    assert state["versions"]["1.0.4"]["failed_identities"]["telegram:user:111"]["chat_id"] == 111


def test_notify_recent_telegram_users_does_not_treat_invalid_prerelease_as_semver_historical(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Ada")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.4-01": {
                        "sent_identities": [],
                        "failed_identities": {
                            "telegram:user:111": {
                                "adapter_slot": 1,
                                "chat_id": 111,
                                "reason": "chat not found",
                            }
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    attempts: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.4",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: attempts.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )
    state = json.loads(state_path.read_text(encoding="utf-8"))

    assert count == 1
    assert attempts == [111]
    assert state["versions"]["1.0.4"]["sent_identities"] == ["telegram:user:111"]
    assert state["versions"]["1.0.4"]["failed_identities"] == {}


def test_notify_recent_telegram_users_carries_historical_failure_across_build_metadata(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Ada")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.4+build.1": {
                        "sent_identities": [],
                        "failed_identities": {
                            "telegram:user:111": {
                                "adapter_slot": 1,
                                "chat_id": 111,
                                "failed_at": "2026-06-14T11:00:00+00:00",
                                "reason": "chat not found",
                            }
                        },
                        "updated_at": "2026-06-14T11:00:00+00:00",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    attempts: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.4+build.2",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: attempts.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )
    state = json.loads(state_path.read_text(encoding="utf-8"))

    assert count == 0
    assert attempts == []
    failed = state["versions"]["1.0.4+build.2"]["failed_identities"]["telegram:user:111"]
    assert failed["chat_id"] == 111
    assert failed["failed_at"] == "2026-06-14T11:00:00+00:00"


def test_notify_recent_telegram_users_uses_failed_at_for_equal_precedence_without_updated_at(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Ada")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.4+build.1": {
                        "sent_identities": [],
                        "failed_identities": {
                            "telegram:user:111": {
                                "adapter_slot": 1,
                                "chat_id": 111,
                                "failed_at": "2026-06-14T11:00:00+00:00",
                                "reason": "chat not found",
                            }
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    attempts: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.4+build.2",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: attempts.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )
    state = json.loads(state_path.read_text(encoding="utf-8"))

    assert count == 0
    assert attempts == []
    failed = state["versions"]["1.0.4+build.2"]["failed_identities"]["telegram:user:111"]
    assert failed["chat_id"] == 111
    assert failed["failed_at"] == "2026-06-14T11:00:00+00:00"


def test_notify_recent_telegram_users_carries_equal_precedence_failure_in_same_second(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Ada")
    attempts: list[int] = []
    now = datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc)

    def send_message(chat_id: int, _text: str) -> None:
        attempts.append(chat_id)
        raise RuntimeError('Telegram HTTP error 400: {"description":"Bad Request: chat not found"}')

    first_count = notify_recent_telegram_users_for_version(
        version="1.0.4+build.1",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=send_message,
        now=now,
    )
    second_count = notify_recent_telegram_users_for_version(
        version="1.0.4+build.2",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=send_message,
        now=now,
    )
    state = json.loads((tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json").read_text(encoding="utf-8"))

    assert first_count == 0
    assert second_count == 0
    assert attempts == [111]
    failed = state["versions"]["1.0.4+build.2"]["failed_identities"]["telegram:user:111"]
    assert failed["chat_id"] == 111
    assert failed["failed_at"] == "2026-06-14T12:00:00+00:00"


def test_notify_recent_telegram_users_uses_legacy_sent_equal_precedence_without_updated_at(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Ada")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.4+build.1": {
                        "sent_identities": ["telegram:user:111"],
                        "failed_identities": {},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    attempts: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.4+build.2",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: attempts.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )
    state = json.loads(state_path.read_text(encoding="utf-8"))

    assert count == 0
    assert attempts == []
    assert state["versions"]["1.0.4+build.2"]["sent_identities"] == ["telegram:user:111"]


def test_notify_recent_telegram_users_keeps_legacy_sent_when_same_state_has_failed_at(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Sent")
    store.resolve_or_create_account("telegram:user:222", display_label="Failed")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.4+build.1": {
                        "sent_identities": ["telegram:user:111"],
                        "failed_identities": {
                            "telegram:user:222": {
                                "adapter_slot": 1,
                                "chat_id": 222,
                                "failed_at": "2026-06-14T11:00:00+00:00",
                                "reason": "chat not found",
                            }
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    attempts: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.4+build.2",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: attempts.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )
    state = json.loads(state_path.read_text(encoding="utf-8"))

    assert count == 0
    assert attempts == []
    assert state["versions"]["1.0.4+build.2"]["sent_identities"] == ["telegram:user:111"]
    failed = state["versions"]["1.0.4+build.2"]["failed_identities"]["telegram:user:222"]
    assert failed["failed_at"] == "2026-06-14T11:00:00+00:00"


def test_notify_recent_telegram_users_replays_equal_precedence_build_states_by_updated_at(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Ada")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.4+build.10": {
                        "sent_identities": ["telegram:user:111"],
                        "failed_identities": {},
                        "updated_at": "2026-06-14T12:00:00+00:00",
                    },
                    "1.0.4+build.2": {
                        "sent_identities": [],
                        "failed_identities": {
                            "telegram:user:111": {
                                "adapter_slot": 1,
                                "chat_id": 111,
                                "failed_at": "2026-06-14T11:00:00+00:00",
                                "reason": "chat not found",
                            }
                        },
                        "updated_at": "2026-06-14T11:00:00+00:00",
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    attempts: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.4+build.11",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: attempts.append(chat_id),
        now=datetime(2026, 6, 14, 13, 0, tzinfo=timezone.utc),
    )
    state = json.loads(state_path.read_text(encoding="utf-8"))

    assert count == 1
    assert attempts == [111]
    assert state["versions"]["1.0.4+build.11"]["failed_identities"] == {}
    assert state["versions"]["1.0.4+build.11"]["sent_identities"] == ["telegram:user:111"]


def test_notify_recent_telegram_users_normalizes_sent_identity_state(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps({"versions": {"1.0.3": {"sent_identities": [" telegram:user:111 "], "failed_identities": {}}}}),
        encoding="utf-8",
    )
    sent: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, text: sent.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 0
    assert sent == []
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111"]


def test_notify_recent_telegram_users_normalizes_failed_identity_keys(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": [],
                        "failed_identities": {
                            " telegram:user:111 ": {
                                "adapter_slot": 1,
                                "chat_id": 111,
                                "reason": "chat not found",
                            }
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    sent: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, text: sent.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 0
    assert sent == []
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert list(state["versions"]["1.0.3"]["failed_identities"]) == ["telegram:user:111"]


def test_notify_recent_telegram_users_persists_legacy_delivery_before_abort(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Sent")
    store.resolve_or_create_account("telegram:user:222", display_label="Abort")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    attempts: list[int] = []

    def send_message(chat_id: int, _text: str) -> None:
        attempts.append(chat_id)
        if chat_id == 222:
            raise KeyboardInterrupt("runtime stopped")

    with pytest.raises(KeyboardInterrupt):
        notify_recent_telegram_users_for_version(
            version="1.0.3",
            instances_dir=tmp_path / "instances",
            instance_name="Demo",
            account_store=store,
            send_message=send_message,
            now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
        )

    assert attempts == [111, 222]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111"]


def test_notify_recent_telegram_users_stores_state_in_sqlite_when_available(tmp_path: Path, monkeypatch) -> None:
    sqlite_path = tmp_path / "memory.sqlite3"
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", "sqlite")
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_SQLITE_PATH", str(sqlite_path))
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": ["telegram:user:111"],
                        "failed_identities": {},
                        "updated_at": "2026-06-14T11:59:00+00:00",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    sent: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, text: sent.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 0
    assert sent == []
    assert not state_path.exists()
    state = store.read_instance_json_state("Version_Notifications.json", "version_notifications", {"versions": {}})
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111"]
    raw_db = sqlite_path.read_bytes()
    assert b"telegram:user:111" not in raw_db


def test_notify_recent_telegram_users_reuses_sqlite_sent_equal_precedence_state(
    tmp_path: Path,
    monkeypatch,
) -> None:
    sqlite_path = tmp_path / "memory.sqlite3"
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", "sqlite")
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_SQLITE_PATH", str(sqlite_path))
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    store.write_instance_json_state(
        "Version_Notifications.json",
        "version_notifications",
        {
            "versions": {
                "1.0.4+build.1": {
                    "sent_identities": ["telegram:user:111"],
                    "failed_identities": {},
                }
            }
        },
    )
    sent: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.4+build.2",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: sent.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 0
    assert sent == []
    assert not state_path.exists()
    state = store.read_instance_json_state("Version_Notifications.json", "version_notifications", {"versions": {}})
    assert state["versions"]["1.0.4+build.2"]["sent_identities"] == ["telegram:user:111"]
    raw_db = sqlite_path.read_bytes()
    assert b"telegram:user:111" not in raw_db


def test_notify_recent_telegram_users_persists_permanent_failure_to_sqlite_before_abort(
    tmp_path: Path,
    monkeypatch,
) -> None:
    sqlite_path = tmp_path / "memory.sqlite3"
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", "sqlite")
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_SQLITE_PATH", str(sqlite_path))
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Broken")
    store.resolve_or_create_account("telegram:user:222", display_label="Abort")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    attempts: list[int] = []

    def send_message(chat_id: int, _text: str) -> None:
        attempts.append(chat_id)
        if chat_id == 111:
            raise RuntimeError('Telegram HTTP error 400: {"description":"Bad Request: chat not found"}')
        raise KeyboardInterrupt("runtime stopped")

    with pytest.raises(KeyboardInterrupt):
        notify_recent_telegram_users_for_version(
            version="1.0.3",
            instances_dir=tmp_path / "instances",
            instance_name="Demo",
            account_store=store,
            send_message=send_message,
            now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
        )

    assert attempts == [111, 222]
    assert not state_path.exists()
    state = store.read_instance_json_state("Version_Notifications.json", "version_notifications", {"versions": {}})
    failed = state["versions"]["1.0.3"]["failed_identities"]["telegram:user:111"]
    assert failed["chat_id"] == 111
    assert failed["adapter_slot"] == 1
    assert "chat not found" in failed["reason"]


def test_notify_recent_telegram_users_persists_already_sent_cleanup_to_sqlite_before_abort(
    tmp_path: Path,
    monkeypatch,
) -> None:
    sqlite_path = tmp_path / "memory.sqlite3"
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", "sqlite")
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_SQLITE_PATH", str(sqlite_path))
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:username:ada", display_label="Already Sent")
    store.update_identity_route("telegram:username:ada", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    store.resolve_or_create_account("telegram:username:zzlate", display_label="Abort")
    store.update_identity_route("telegram:username:zzlate", channel="telegram", chat_id="222", chat_type="private", adapter_slot=1)
    store.write_instance_json_state(
        "Version_Notifications.json",
        "version_notifications",
        {
            "versions": {
                "1.0.3": {
                    "sent_identities": ["telegram:username:ada"],
                    "failed_identities": {"telegram:user:111": {"reason": "chat not found"}},
                }
            }
        },
    )
    attempts: list[int] = []

    def send_message(chat_id: int, _text: str) -> None:
        attempts.append(chat_id)
        raise KeyboardInterrupt("runtime stopped")

    with pytest.raises(KeyboardInterrupt):
        notify_recent_telegram_users_for_version(
            version="1.0.3",
            instances_dir=tmp_path / "instances",
            instance_name="Demo",
            account_store=store,
            send_message=send_message,
            now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
        )

    assert attempts == [222]
    state = store.read_instance_json_state("Version_Notifications.json", "version_notifications", {"versions": {}})
    assert state["versions"]["1.0.3"]["failed_identities"] == {}
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:username:ada"]


def test_notify_recent_telegram_users_persists_failed_skip_alias_to_sqlite_before_abort(
    tmp_path: Path,
    monkeypatch,
) -> None:
    sqlite_path = tmp_path / "memory.sqlite3"
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", "sqlite")
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_SQLITE_PATH", str(sqlite_path))
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:username:ada", display_label="Already Failed")
    store.update_identity_route("telegram:username:ada", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    store.resolve_or_create_account("telegram:username:zzlate", display_label="Abort")
    store.update_identity_route("telegram:username:zzlate", channel="telegram", chat_id="222", chat_type="private", adapter_slot=1)
    store.write_instance_json_state(
        "Version_Notifications.json",
        "version_notifications",
        {
            "versions": {
                "1.0.3": {
                    "sent_identities": [],
                    "failed_identities": {"telegram:user:111": {"reason": "chat not found"}},
                }
            }
        },
    )
    attempts: list[int] = []

    def send_message(chat_id: int, _text: str) -> None:
        attempts.append(chat_id)
        raise KeyboardInterrupt("runtime stopped")

    with pytest.raises(KeyboardInterrupt):
        notify_recent_telegram_users_for_version(
            version="1.0.3",
            instances_dir=tmp_path / "instances",
            instance_name="Demo",
            account_store=store,
            send_message=send_message,
            now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
        )

    assert attempts == [222]
    state = store.read_instance_json_state("Version_Notifications.json", "version_notifications", {"versions": {}})
    failed = state["versions"]["1.0.3"]["failed_identities"]
    assert failed["telegram:user:111"] == {"reason": "chat not found"}
    assert failed["telegram:username:ada"]["account_id"] == account_id
    assert failed["telegram:username:ada"]["chat_id"] == 111
    assert failed["telegram:username:ada"]["adapter_slot"] == 1
    assert failed["telegram:username:ada"]["reason"] == "chat not found"


def test_notify_recent_telegram_users_migrates_runtime_state_path_to_sqlite_when_store_root_differs(
    tmp_path: Path,
    monkeypatch,
) -> None:
    sqlite_path = tmp_path / "memory.sqlite3"
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", "sqlite")
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_SQLITE_PATH", str(sqlite_path))
    store = AccountStore(
        tmp_path / "alternate" / "Demo" / "data" / "accounts",
        "Demo",
        secret_provider=StaticSecretProvider(b"x" * 32),
    )
    store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "v1.0.3": {
                        "sent_identities": [" telegram:user:111 "],
                        "failed_identities": {},
                        "updated_at": "2026-06-14T11:59:00+00:00",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    sent: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, text: sent.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 0
    assert sent == []
    assert not state_path.exists()
    state = store.read_instance_json_state("Version_Notifications.json", "version_notifications", {"versions": {}})
    assert list(state["versions"]) == ["1.0.3"]
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111"]
    raw_db = sqlite_path.read_bytes()
    assert b"telegram:user:111" not in raw_db


def test_notify_recent_telegram_users_migrates_legacy_state_to_sqlite_without_github_when_delivered(
    tmp_path: Path,
    monkeypatch,
) -> None:
    sqlite_path = tmp_path / "memory.sqlite3"
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", "sqlite")
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_SQLITE_PATH", str(sqlite_path))

    def fail_github_lookup(*_args: object, **_kwargs: object) -> bool:
        raise AssertionError("already delivered legacy state must not check GitHub")

    monkeypatch.setattr("TeeBotus.core.version_notifications.github_has_version", fail_github_lookup)
    monkeypatch.setattr("TeeBotus.core.version_notifications.github_repo_url", fail_github_lookup)
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": ["telegram:user:111"],
                        "failed_identities": {},
                        "updated_at": "2026-06-14T11:59:00+00:00",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    sent: list[int] = []
    skips: list[str] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: sent.append(chat_id),
        repo_root=tmp_path,
        repo_url="https://github.com/example/project",
        on_skip=skips.append,
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 0
    assert sent == []
    assert skips == []
    assert not state_path.exists()
    state = store.read_instance_json_state("Version_Notifications.json", "version_notifications", {"versions": {}})
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111"]
    raw_db = sqlite_path.read_bytes()
    assert b"telegram:user:111" not in raw_db


def test_notify_recent_telegram_users_normalizes_plaintext_legacy_state_without_github_when_delivered(
    tmp_path: Path,
    monkeypatch,
) -> None:
    def fail_github_lookup(*_args: object, **_kwargs: object) -> bool:
        raise AssertionError("already delivered legacy state must not check GitHub")

    monkeypatch.setattr("TeeBotus.core.version_notifications.github_has_version", fail_github_lookup)
    monkeypatch.setattr("TeeBotus.core.version_notifications.github_repo_url", fail_github_lookup)
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "v1.0.3": {
                        "sent_identities": [" telegram:user:111 "],
                        "failed_identities": {},
                        "updated_at": "2026-06-14T11:59:00+00:00",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    sent: list[int] = []
    skips: list[str] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: sent.append(chat_id),
        repo_root=tmp_path,
        repo_url="https://github.com/example/project",
        on_skip=skips.append,
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 0
    assert sent == []
    assert skips == []
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert list(state["versions"]) == ["1.0.3"]
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111"]


def test_notify_recent_telegram_users_cleans_invalid_sqlite_state_before_github_tag_gate(
    tmp_path: Path,
    monkeypatch,
) -> None:
    sqlite_path = tmp_path / "memory.sqlite3"
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", "sqlite")
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_SQLITE_PATH", str(sqlite_path))
    monkeypatch.setattr("TeeBotus.core.version_notifications.github_has_version", lambda _repo_root, _version: False)
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    store.write_instance_json_state(
        "Version_Notifications.json",
        "version_notifications",
        {
            "versions": {"": {"sent_identities": ["telegram:user:111"]}, "v": {"failed_identities": {}}},
            "debug": {"secret": "raw"},
            "schema_version": 99,
        },
    )
    sent: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: sent.append(chat_id),
        repo_root=tmp_path,
        repo_url="https://github.com/example/project",
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 0
    assert sent == []
    state = store.read_instance_json_state("Version_Notifications.json", "version_notifications", {"versions": {}})
    assert state == {"versions": {}}


def test_notify_recent_telegram_users_recovers_corrupt_primary_sqlite_state_from_fallback_without_sending(
    tmp_path: Path,
    monkeypatch,
) -> None:
    sqlite_path = tmp_path / "memory.sqlite3"
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", "sqlite")
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_SQLITE_PATH", str(sqlite_path))
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    store.write_instance_json_state(
        "Version_Notifications.json",
        "version_notifications",
        {"versions": {"1.0.3": {"sent_identities": ["telegram:user:111"]}}},
    )
    with sqlite3.connect(sqlite_path) as connection:
        connection.execute(
            """
            UPDATE account_jsonl_collections
            SET payload_ciphertext = ?
            WHERE account_id = ? AND collection = ?
            """,
            (b"broken", INSTANCE_STATE_ACCOUNT_ID, "version_notifications"),
        )
    sent: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: sent.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 0
    assert sent == []


def test_notify_recent_telegram_users_refuses_unrecoverable_corrupt_sqlite_state_before_sending(
    tmp_path: Path,
    monkeypatch,
) -> None:
    sqlite_path = tmp_path / "memory.sqlite3"
    fallback_path = tmp_path / "memory.backup.sqlite3"
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", "sqlite")
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_SQLITE_PATH", str(sqlite_path))
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_SQLITE_FALLBACK_PATH", str(fallback_path))
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    store.write_instance_json_state(
        "Version_Notifications.json",
        "version_notifications",
        {"versions": {"1.0.3": {"sent_identities": ["telegram:user:111"]}}},
    )
    for path in (sqlite_path, fallback_path):
        with sqlite3.connect(path) as connection:
            connection.execute(
                """
                UPDATE account_jsonl_collections
                SET payload_ciphertext = ?
                WHERE account_id = ? AND collection = ?
                """,
                (b"broken", INSTANCE_STATE_ACCOUNT_ID, "version_notifications"),
            )
    sent: list[int] = []

    with pytest.raises(AccountStoreError, match="version_notifications"):
        notify_recent_telegram_users_for_version(
            version="1.0.3",
            instances_dir=tmp_path / "instances",
            instance_name="Demo",
            account_store=store,
            send_message=lambda chat_id, _text: sent.append(chat_id),
            now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
        )

    assert sent == []


def test_read_instance_json_state_recovers_unreadable_primary_sqlite_from_usable_fallback(
    tmp_path: Path,
    monkeypatch,
) -> None:
    sqlite_path = tmp_path / "memory.sqlite3"
    fallback_path = tmp_path / "memory.backup.sqlite3"
    sqlite_path.mkdir()
    fallback_backend = SQLiteAccountMemoryBackend(
        instance_name="Demo",
        provider=StaticSecretProvider(b"x" * 32),
        purpose=ACCOUNT_MEMORY_KEY_PURPOSE,
        config=SQLiteMemoryConfig(path=fallback_path, fallback_path=None),
    )
    fallback_backend.write_collection(
        INSTANCE_STATE_ACCOUNT_ID,
        "version_notifications",
        [{"versions": {"1.0.3": {"sent_identities": ["telegram:user:111"]}}}],
    )
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", "sqlite")
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_SQLITE_PATH", str(sqlite_path))
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_SQLITE_FALLBACK_PATH", str(fallback_path))
    store = _store(tmp_path)

    state = store.read_instance_json_state(
        "Version_Notifications.json",
        "version_notifications",
        {"versions": {}},
        fallback_to_legacy_on_read_error=False,
    )

    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111"]


def test_notify_recent_telegram_users_does_not_use_legacy_state_when_sqlite_state_is_unreadable(
    tmp_path: Path,
    monkeypatch,
) -> None:
    sqlite_path = tmp_path / "memory.sqlite3"
    fallback_path = tmp_path / "memory.backup.sqlite3"
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", "sqlite")
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_SQLITE_PATH", str(sqlite_path))
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_SQLITE_FALLBACK_PATH", str(fallback_path))
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    store.write_instance_json_state(
        "Version_Notifications.json",
        "version_notifications",
        {"versions": {"1.0.3": {"sent_identities": ["telegram:user:111"]}}},
    )
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({"versions": {}}), encoding="utf-8")
    for path in (sqlite_path, fallback_path):
        with sqlite3.connect(path) as connection:
            connection.execute(
                """
                UPDATE account_jsonl_collections
                SET payload_ciphertext = ?
                WHERE account_id = ? AND collection = ?
                """,
                (b"broken", INSTANCE_STATE_ACCOUNT_ID, "version_notifications"),
            )
    sent: list[int] = []

    with pytest.raises(AccountStoreError, match="version_notifications"):
        notify_recent_telegram_users_for_version(
            version="1.0.3",
            instances_dir=tmp_path / "instances",
            instance_name="Demo",
            account_store=store,
            send_message=lambda chat_id, _text: sent.append(chat_id),
            now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
        )

    assert sent == []
    assert state_path.exists()


def test_notify_recent_telegram_users_ignores_malformed_plaintext_legacy_state_when_sqlite_is_available(
    tmp_path: Path,
    monkeypatch,
) -> None:
    sqlite_path = tmp_path / "memory.sqlite3"
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", "sqlite")
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_SQLITE_PATH", str(sqlite_path))
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text("{not-json", encoding="utf-8")
    sent: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, text: sent.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 1
    assert sent == [111]
    assert not state_path.exists()
    state = store.read_instance_json_state("Version_Notifications.json", "version_notifications", {"versions": {}})
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111"]


def test_notify_recent_telegram_users_recovers_non_utf8_plaintext_legacy_state(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_bytes(b"\xff\xfe\x00not-json")
    sent: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: sent.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 1
    assert sent == [111]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111"]


def test_notify_recent_telegram_users_merges_sqlite_and_legacy_sent_identities(tmp_path: Path, monkeypatch) -> None:
    sqlite_path = tmp_path / "memory.sqlite3"
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", "sqlite")
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_SQLITE_PATH", str(sqlite_path))
    store = _store(tmp_path)
    for sender_id in ("111", "222", "333"):
        store.resolve_or_create_account(f"telegram:user:{sender_id}", display_label=f"User {sender_id}")
    store.write_instance_json_state(
        "Version_Notifications.json",
        "version_notifications",
        {
            "versions": {
                "1.0.3": {
                    "sent_identities": ["telegram:user:222"],
                    "failed_identities": {},
                    "updated_at": "2026-06-14T11:58:00+00:00",
                }
            }
        },
    )
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": ["telegram:user:111"],
                        "failed_identities": {},
                        "updated_at": "2026-06-14T11:59:00+00:00",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    sent: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, text: sent.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 1
    assert sent == [333]
    state = store.read_instance_json_state("Version_Notifications.json", "version_notifications", {"versions": {}})
    assert state["versions"]["1.0.3"]["sent_identities"] == [
        "telegram:user:111",
        "telegram:user:222",
        "telegram:user:333",
    ]


def test_notify_recent_telegram_users_drops_legacy_failure_after_sqlite_sent_identity(tmp_path: Path, monkeypatch) -> None:
    sqlite_path = tmp_path / "memory.sqlite3"
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", "sqlite")
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_SQLITE_PATH", str(sqlite_path))
    store = _store(tmp_path)
    for sender_id in ("111", "222"):
        store.resolve_or_create_account(f"telegram:user:{sender_id}", display_label=f"User {sender_id}")
    store.write_instance_json_state(
        "Version_Notifications.json",
        "version_notifications",
        {
            "versions": {
                "1.0.3": {
                    "sent_identities": ["telegram:user:111"],
                    "failed_identities": {},
                    "updated_at": "2026-06-14T12:00:00+00:00",
                }
            }
        },
    )
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": [],
                        "failed_identities": {
                            "telegram:user:111": {
                                "adapter_slot": 1,
                                "chat_id": 111,
                                "reason": "old chat not found",
                            }
                        },
                        "updated_at": "2026-06-14T11:59:00+00:00",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    sent: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, text: sent.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 1
    assert sent == [222]
    assert not state_path.exists()
    state = store.read_instance_json_state("Version_Notifications.json", "version_notifications", {"versions": {}})
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111", "telegram:user:222"]
    assert state["versions"]["1.0.3"]["failed_identities"] == {}


def test_notify_recent_telegram_users_merges_multiple_sqlite_state_rows(tmp_path: Path, monkeypatch) -> None:
    sqlite_path = tmp_path / "memory.sqlite3"
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", "sqlite")
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_SQLITE_PATH", str(sqlite_path))
    store = _store(tmp_path)
    for sender_id in ("111", "222", "333"):
        store.resolve_or_create_account(f"telegram:user:{sender_id}", display_label=f"User {sender_id}")
    backend = store.account_memory_backend
    assert backend is not None
    backend.write_collection(
        INSTANCE_STATE_ACCOUNT_ID,
        "version_notifications",
        [
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": ["telegram:user:111"],
                        "failed_identities": {},
                        "updated_at": "2026-06-14T11:58:00+00:00",
                    }
                }
            },
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": ["telegram:user:222"],
                        "failed_identities": {},
                        "updated_at": "2026-06-14T11:59:00+00:00",
                    }
                }
            },
        ],
    )
    sent: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, text: sent.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 1
    assert sent == [333]
    state = store.read_instance_json_state("Version_Notifications.json", "version_notifications", {"versions": {}})
    assert state["versions"]["1.0.3"]["sent_identities"] == [
        "telegram:user:111",
        "telegram:user:222",
        "telegram:user:333",
    ]
    compacted = backend.read_collection(INSTANCE_STATE_ACCOUNT_ID, "version_notifications")
    assert compacted == [state]


def test_notify_recent_telegram_users_records_permanent_error_when_on_error_fails(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Broken")
    attempts: list[int] = []

    def send_message(chat_id: int, text: str) -> None:
        attempts.append(chat_id)
        raise RuntimeError('Telegram HTTP error 400: {"description":"Bad Request: chat not found"}')

    def broken_error_hook(_recipient, _exc) -> None:
        raise RuntimeError("logger failed")

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=send_message,
        on_error=broken_error_hook,
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )
    count_again = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=send_message,
        on_error=broken_error_hook,
        now=datetime(2026, 6, 14, 12, 1, tzinfo=timezone.utc),
    )
    state = json.loads((tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json").read_text(encoding="utf-8"))

    assert count == 0
    assert count_again == 0
    assert attempts == [111]
    assert "telegram:user:111" in state["versions"]["1.0.3"]["failed_identities"]


def test_notify_recent_telegram_users_retries_transient_delivery_error(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Flaky")
    attempts: list[int] = []

    def send_message(chat_id: int, text: str) -> None:
        attempts.append(chat_id)
        raise RuntimeError("temporary network timeout")

    notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=send_message,
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )
    notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=send_message,
        now=datetime(2026, 6, 14, 12, 1, tzinfo=timezone.utc),
    )

    assert attempts == [111, 111]
    assert not (tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json").exists()


def test_notify_recent_telegram_users_retries_when_failed_route_changes(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Moved")
    attempts: list[int] = []
    sent: list[int] = []

    def send_message(chat_id: int, text: str) -> None:
        attempts.append(chat_id)
        if chat_id == 111:
            raise RuntimeError('Telegram HTTP error 400: {"description":"Bad Request: chat not found"}')
        sent.append(chat_id)

    notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=send_message,
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )
    store.update_identity_route("telegram:user:111", channel="telegram", chat_id="222", chat_type="private", adapter_slot=2)
    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=send_message,
        adapter_slot=2,
        now=datetime(2026, 6, 14, 12, 1, tzinfo=timezone.utc),
    )

    assert attempts == [111, 222]
    assert sent == [222]
    assert count == 1
    state = json.loads((tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json").read_text(encoding="utf-8"))
    assert state["versions"]["1.0.3"]["failed_identities"] == {}


def test_notify_recent_telegram_users_keeps_alias_failure_for_different_adapter_slot_after_successful_delivery(tmp_path: Path) -> None:
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="Moved")
    identities = store._load_identities()
    username_payload = dict(identities["telegram:user:111"])
    username_payload["identity_key"] = "telegram:username:ada"
    username_payload["account_id"] = account_id
    identities["telegram:username:ada"] = username_payload
    store._save_identities(identities)
    store.update_identity_route("telegram:user:111", channel="telegram", chat_id="222", chat_type="private", adapter_slot=2)
    store.update_identity_route("telegram:username:ada", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": [],
                        "failed_identities": {
                            "telegram:username:ada": {
                                "adapter_slot": 1,
                                "chat_id": 111,
                                "reason": "chat not found",
                            }
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    sent: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, text: sent.append(chat_id),
        adapter_slot=2,
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 1
    assert sent == [222]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["versions"]["1.0.3"]["failed_identities"] == {
        "telegram:username:ada": {
            "adapter_slot": 1,
            "chat_id": 111,
            "reason": "chat not found",
        }
    }


def test_notify_recent_telegram_users_skips_failed_route_across_identity_alias(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Moved")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": [],
                        "failed_identities": {
                            "telegram:username:ada": {
                                "adapter_slot": 1,
                                "chat_id": 111,
                                "reason": "chat not found",
                            }
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    attempts: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, text: attempts.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 0
    assert attempts == []
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert "telegram:username:ada" in state["versions"]["1.0.3"]["failed_identities"]


def test_notify_recent_telegram_users_does_not_skip_failure_from_different_account(tmp_path: Path) -> None:
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="Ada")
    other_account_id = "b" * 128
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": [],
                        "failed_identities": {
                            "telegram:user:222": {
                                "account_id": other_account_id,
                                "adapter_slot": 1,
                                "chat_id": 111,
                                "reason": "chat not found",
                            }
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    sent: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: sent.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 1
    assert sent == [111]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111"]
    assert state["versions"]["1.0.3"]["failed_identities"]["telegram:user:222"]["account_id"] == other_account_id
    assert account_id != other_account_id


def test_notify_recent_telegram_users_ignores_invalid_failure_account_id_for_matching_route(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Ada")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": [],
                        "failed_identities": {
                            "telegram:user:111": {
                                "account_id": "not-a-valid-account-id",
                                "adapter_slot": 1,
                                "chat_id": 111,
                                "reason": "chat not found",
                            }
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    sent: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: sent.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 0
    assert sent == []


def test_notify_recent_telegram_users_ignores_non_telegram_failure_identity(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Ada")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": [],
                        "failed_identities": {
                            "signal:uuid:abc": {
                                "adapter_slot": 1,
                                "chat_id": 111,
                                "reason": "chat not found",
                            }
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    sent: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: sent.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )
    state = json.loads(state_path.read_text(encoding="utf-8"))

    assert count == 1
    assert sent == [111]
    assert state["versions"]["1.0.3"]["failed_identities"] == {}


def test_notify_recent_telegram_users_ignores_non_telegram_sent_identity(tmp_path: Path) -> None:
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="Ada")
    identities = store._load_identities()
    signal_payload = dict(identities["telegram:user:111"])
    signal_payload["identity_key"] = "signal:uuid:abc"
    identities["signal:uuid:abc"] = signal_payload
    store._save_identities(identities)
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps({"versions": {"1.0.3": {"sent_identities": ["signal:uuid:abc"], "failed_identities": {}}}}),
        encoding="utf-8",
    )
    sent: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: sent.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )
    state = json.loads(state_path.read_text(encoding="utf-8"))

    assert count == 1
    assert sent == [111]
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111"]
    assert account_id == identities["signal:uuid:abc"]["account_id"]


def test_notify_recent_telegram_users_skips_sent_account_across_identity_alias(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Ada")
    identities = store._load_identities()
    username_payload = dict(identities["telegram:user:111"])
    username_payload["identity_key"] = "telegram:username:ada"
    identities["telegram:username:ada"] = username_payload
    store._save_identities(identities)
    store.update_identity_route("telegram:user:111", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    store.update_identity_route("telegram:username:ada", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps({"versions": {"1.0.3": {"sent_identities": ["telegram:username:ada"], "failed_identities": {}}}}),
        encoding="utf-8",
    )
    attempts: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, text: attempts.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 0
    assert attempts == []
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111", "telegram:username:ada"]


def test_notify_recent_telegram_users_skips_sent_account_after_route_change(tmp_path: Path) -> None:
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="Ada")
    identities = store._load_identities()
    username_payload = dict(identities["telegram:user:111"])
    username_payload["identity_key"] = "telegram:username:ada"
    username_payload["account_id"] = account_id
    identities["telegram:username:ada"] = username_payload
    store._save_identities(identities)
    store.update_identity_route("telegram:user:111", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    store.update_identity_route("telegram:username:ada", channel="telegram", chat_id="222", chat_type="private", adapter_slot=1)
    identities = store._load_identities()
    identities["telegram:user:111"]["last_seen_at"] = "2026-06-13T12:00:00+00:00"
    identities["telegram:username:ada"]["last_seen_at"] = "2026-06-14T11:59:00+00:00"
    store._save_identities(identities)
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps({"versions": {"1.0.3": {"sent_identities": ["telegram:user:111"], "failed_identities": {}}}}),
        encoding="utf-8",
    )
    attempts: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: attempts.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 0
    assert attempts == []
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111", "telegram:username:ada"]


def test_notify_recent_telegram_users_does_not_skip_sent_account_on_different_adapter_slot(tmp_path: Path) -> None:
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="Ada")
    identities = store._load_identities()
    user_payload = dict(identities["telegram:user:111"])
    user_payload["last_route"] = {
        "channel": "telegram",
        "chat_id": "111",
        "chat_type": "private",
        "adapter_slot": 1,
    }
    username_payload = dict(user_payload)
    username_payload["identity_key"] = "telegram:username:ada"
    username_payload["account_id"] = account_id
    username_payload["last_route"] = {
        "channel": "telegram",
        "chat_id": "222",
        "chat_type": "private",
        "adapter_slot": 2,
    }
    identities["telegram:user:111"] = user_payload
    identities["telegram:username:ada"] = username_payload
    store._save_identities(identities)
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps({"versions": {"1.0.3": {"sent_identities": ["telegram:user:111"], "failed_identities": {}}}}),
        encoding="utf-8",
    )
    attempts: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: attempts.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 1
    assert attempts == [222]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111", "telegram:username:ada"]


def test_notify_recent_telegram_users_does_not_clear_failures_for_different_adapter_slot(tmp_path: Path) -> None:
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="Primary")
    _secret = store.register_account(account_id)[1]
    store.link_identity("telegram:username:ada", account_id, _secret, display_label="Slot-2")
    store.update_identity_route("telegram:user:111", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    store.update_identity_route("telegram:username:ada", channel="telegram", chat_id="222", chat_type="private", adapter_slot=2)
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": [],
                        "failed_identities": {
                            "telegram:username:ada": {
                                "account_id": account_id,
                                "adapter_slot": 2,
                                "chat_id": 222,
                                "reason": "chat not found",
                            }
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    attempts: list[int] = []

    def send_message(chat_id: int, _text: str) -> None:
        attempts.append(chat_id)
        if chat_id == 222:
            raise RuntimeError("chat not found")

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=send_message,
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 1
    assert attempts == [111]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["versions"]["1.0.3"]["failed_identities"] == {
        "telegram:username:ada": {
            "account_id": account_id,
            "adapter_slot": 2,
            "chat_id": 222,
            "reason": "chat not found",
        }
    }
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111"]


def test_notify_recent_telegram_users_does_not_clear_incomplete_failures_for_different_adapter_slot(tmp_path: Path) -> None:
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="Primary")
    _secret = store.register_account(account_id)[1]
    store.link_identity("telegram:username:ada", account_id, _secret, display_label="Slot-2")
    store.update_identity_route("telegram:user:111", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    store.update_identity_route("telegram:username:ada", channel="telegram", chat_id="222", chat_type="private", adapter_slot=2)
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": [],
                        "failed_identities": {
                            "telegram:username:ada": {
                                "account_id": account_id,
                                "reason": "chat not found",
                            }
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    sent: list[int] = []
    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: sent.append(chat_id),
        adapter_slot=1,
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 1
    assert sent == [111]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["versions"]["1.0.3"]["failed_identities"] == {
        "telegram:username:ada": {
            "account_id": account_id,
            "reason": "chat not found",
        }
    }
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111"]
    assert account_id


def test_notify_recent_telegram_users_does_not_clear_incomplete_failures_without_account_id_for_different_adapter_slot(tmp_path: Path) -> None:
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="Primary")
    _secret = store.register_account(account_id)[1]
    store.link_identity("telegram:username:ada", account_id, _secret, display_label="Slot-2")
    store.update_identity_route("telegram:user:111", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    store.update_identity_route("telegram:username:ada", channel="telegram", chat_id="222", chat_type="private", adapter_slot=2)
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": [],
                        "failed_identities": {
                            "telegram:username:ada": {"reason": "chat not found"},
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    sent: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: sent.append(chat_id),
        adapter_slot=1,
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 1
    assert sent == [111]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["versions"]["1.0.3"]["failed_identities"] == {
        "telegram:username:ada": {"reason": "chat not found"},
    }
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111"]
    assert account_id


def test_notify_recent_telegram_users_clears_missing_identity_payload_incomplete_failure_with_matching_chat_id(tmp_path: Path) -> None:
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="Primary")
    store.update_identity_route("telegram:user:111", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": [],
                        "failed_identities": {
                            "telegram:username:ada": {
                                "account_id": account_id,
                                "chat_id": 111,
                                "reason": "chat not found",
                            }
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    sent: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: sent.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 1
    assert sent == [111]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["versions"]["1.0.3"]["failed_identities"] == {}
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111"]


def test_notify_recent_telegram_users_does_not_clear_missing_identity_payload_incomplete_failure_with_different_chat_id(tmp_path: Path) -> None:
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="Primary")
    store.update_identity_route("telegram:user:111", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": [],
                        "failed_identities": {
                            "telegram:username:ada": {
                                "account_id": account_id,
                                "chat_id": 222,
                                "reason": "chat not found",
                            }
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    sent: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: sent.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 1
    assert sent == [111]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["versions"]["1.0.3"]["failed_identities"] == {
        "telegram:username:ada": {
            "account_id": account_id,
            "chat_id": 222,
            "reason": "chat not found",
        }
    }
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111"]


def test_notify_recent_telegram_users_does_not_clear_slot_only_failures_without_account_id_for_different_adapter_slot(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="Primary")
    _secret = store.register_account(account_id)[1]
    store.link_identity("telegram:username:ada", account_id, _secret, display_label="Slot-2")
    store.update_identity_route("telegram:user:111", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    store.update_identity_route("telegram:username:ada", channel="telegram", chat_id="222", chat_type="private", adapter_slot=2)
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": [],
                        "failed_identities": {"telegram:username:ada": {"adapter_slot": 2, "reason": "chat not found"}},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    sent: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: sent.append(chat_id),
        adapter_slot=1,
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 1
    assert sent == [111]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["versions"]["1.0.3"]["failed_identities"] == {"telegram:username:ada": {"adapter_slot": 2, "reason": "chat not found"}}
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111"]
    assert account_id


def test_notify_recent_telegram_users_does_not_clear_complete_failures_without_account_id_for_different_adapter_slot(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="Primary")
    _secret = store.register_account(account_id)[1]
    store.link_identity("telegram:username:ada", account_id, _secret, display_label="Slot-2")
    store.update_identity_route("telegram:user:111", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    store.update_identity_route("telegram:username:ada", channel="telegram", chat_id="222", chat_type="private", adapter_slot=2)
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": [],
                        "failed_identities": {
                            "telegram:username:ada": {
                                "chat_id": 222,
                                "adapter_slot": 2,
                                "reason": "chat not found",
                            }
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    sent: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: sent.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 1
    assert sent == [111]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["versions"]["1.0.3"]["failed_identities"] == {
        "telegram:username:ada": {
            "account_id": account_id,
            "chat_id": 222,
            "adapter_slot": 2,
            "reason": "chat not found",
        }
    }
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111"]


def test_notify_recent_telegram_users_does_not_skip_sent_different_account_on_different_route(tmp_path: Path) -> None:
    store = _store(tmp_path)
    sent_account_id = store.resolve_or_create_account("telegram:user:111", display_label="Already Sent")
    current_account_id = store.resolve_or_create_account("telegram:user:222", display_label="Current")
    store.update_identity_route("telegram:user:111", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    store.update_identity_route("telegram:user:222", channel="telegram", chat_id="222", chat_type="private", adapter_slot=1)
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps({"versions": {"1.0.3": {"sent_identities": ["telegram:user:111"], "failed_identities": {}}}}),
        encoding="utf-8",
    )
    attempts: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: attempts.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 1
    assert attempts == [222]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111", "telegram:user:222"]
    assert sent_account_id != current_account_id


def test_notify_recent_telegram_users_does_not_apply_encoded_sent_route_when_identity_payload_moved(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    sent_account_id = store.resolve_or_create_account("telegram:user:111", display_label="Already Sent")
    current_account_id = store.resolve_or_create_account("telegram:username:ada", display_label="Current")
    store.update_identity_route("telegram:user:111", channel="telegram", chat_id="222", chat_type="private", adapter_slot=1)
    store.update_identity_route("telegram:username:ada", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps({"versions": {"1.0.3": {"sent_identities": ["telegram:user:111"], "failed_identities": {}}}}),
        encoding="utf-8",
    )
    attempts: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: attempts.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 1
    assert attempts == [111]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111", "telegram:username:ada"]
    assert sent_account_id != current_account_id


def test_notify_recent_telegram_users_skips_payload_sent_route_after_identity_route_change(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    sent_account_id = store.resolve_or_create_account("telegram:username:ada", display_label="Already Sent")
    _secret = store.register_account(sent_account_id)[1]
    store.link_identity("telegram:user:111", sent_account_id, _secret, display_label="Current")
    store.update_identity_route("telegram:username:ada", channel="telegram", chat_id="222", chat_type="private", adapter_slot=1)
    store.update_identity_route("telegram:user:111", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps({"versions": {"1.0.3": {"sent_identities": ["telegram:username:ada"], "failed_identities": {}}}}),
        encoding="utf-8",
    )
    attempts: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: attempts.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 0
    assert attempts == []
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert set(state["versions"]["1.0.3"]["sent_identities"]) == {"telegram:username:ada", "telegram:user:111"}
    assert sent_account_id


def test_notify_recent_telegram_users_skips_stale_sent_user_identity_key_by_route(tmp_path: Path) -> None:
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:username:ada", display_label="Ada")
    store.update_identity_route("telegram:username:ada", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps({"versions": {"1.0.3": {"sent_identities": ["telegram:user:111"], "failed_identities": {}}}}),
        encoding="utf-8",
    )
    sent: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: sent.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 0
    assert sent == []
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111", "telegram:username:ada"]
    assert account_id


def test_notify_recent_telegram_users_skips_stale_failed_user_identity_key_by_route(tmp_path: Path) -> None:
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:username:ada", display_label="Ada")
    store.update_identity_route("telegram:username:ada", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": [],
                        "failed_identities": {"telegram:user:111": {"reason": "chat not found"}},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    attempts: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: attempts.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 0
    assert attempts == []
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert "telegram:user:111" in state["versions"]["1.0.3"]["failed_identities"]
    assert account_id


def test_notify_recent_telegram_users_does_not_apply_encoded_failure_route_when_identity_payload_moved(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    failed_account_id = store.resolve_or_create_account("telegram:user:111", display_label="Failed")
    current_account_id = store.resolve_or_create_account("telegram:username:ada", display_label="Current")
    store.update_identity_route("telegram:user:111", channel="telegram", chat_id="222", chat_type="private", adapter_slot=1)
    store.update_identity_route("telegram:username:ada", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": [],
                        "failed_identities": {"telegram:user:111": {"reason": "chat not found"}},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    attempts: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: attempts.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 2
    assert attempts == [222, 111]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["versions"]["1.0.3"]["failed_identities"] == {}
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111", "telegram:username:ada"]
    assert failed_account_id != current_account_id


def test_notify_recent_telegram_users_does_not_apply_payload_failure_route_when_identity_payload_moved(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    failed_account_id = store.resolve_or_create_account("telegram:username:ada", display_label="Failed")
    _secret = store.register_account(failed_account_id)[1]
    store.link_identity("telegram:user:111", failed_account_id, _secret, display_label="Current")
    store.update_identity_route("telegram:username:ada", channel="telegram", chat_id="222", chat_type="private", adapter_slot=1)
    store.update_identity_route("telegram:user:111", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": [],
                        "failed_identities": {
                            "telegram:username:ada": {
                                "account_id": failed_account_id,
                                "chat_id": 222,
                                "adapter_slot": 1,
                                "reason": "chat not found",
                            }
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    attempts: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: attempts.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 1
    assert attempts == [111]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["versions"]["1.0.3"]["failed_identities"] == {}
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111"]


def test_notify_recent_telegram_users_retries_partial_stale_failed_identity_route_metadata(tmp_path: Path) -> None:
    store = _store(tmp_path)
    failed_account_id = store.resolve_or_create_account("telegram:username:ada", display_label="Ada")
    store.update_identity_route("telegram:username:ada", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": [],
                        "failed_identities": {
                            "telegram:user:111": {
                                "account_id": failed_account_id,
                                "adapter_slot": 1,
                                "reason": "chat not found",
                            }
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    attempts: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: attempts.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 1
    assert attempts == [111]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["versions"]["1.0.3"]["failed_identities"] == {}
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:username:ada"]


def test_notify_recent_telegram_users_retries_chat_only_stale_failed_identity_route_metadata(tmp_path: Path) -> None:
    store = _store(tmp_path)
    failed_account_id = store.resolve_or_create_account("telegram:username:ada", display_label="Ada")
    store.update_identity_route("telegram:username:ada", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": [],
                        "failed_identities": {
                            "telegram:user:111": {
                                "account_id": failed_account_id,
                                "chat_id": 111,
                                "reason": "chat not found",
                            }
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    attempts: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: attempts.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 1
    assert attempts == [111]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["versions"]["1.0.3"]["failed_identities"] == {}
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:username:ada"]


def test_notify_recent_telegram_users_does_not_clear_unknown_account_id_failure_on_different_slot(tmp_path: Path) -> None:
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="Primary")
    _secret = store.register_account(account_id)[1]
    store.link_identity("telegram:username:ada", account_id, _secret, display_label="Slot-2")
    store.update_identity_route("telegram:user:111", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    store.update_identity_route("telegram:username:ada", channel="telegram", chat_id="222", chat_type="private", adapter_slot=2)
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": [],
                        "failed_identities": {
                            "telegram:username:ada": {
                                "chat_id": 222,
                                "adapter_slot": 2,
                                "reason": "chat not found",
                            }
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    attempts: list[int] = []

    def send_message(chat_id: int, _text: str) -> None:
        attempts.append(chat_id)
        if chat_id == 222:
            raise RuntimeError("chat not found")

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=send_message,
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 1
    assert attempts == [111]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["versions"]["1.0.3"]["failed_identities"] == {
        "telegram:username:ada": {
            "account_id": account_id,
            "chat_id": 222,
            "adapter_slot": 2,
            "reason": "chat not found",
        }
    }
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111"]


def test_notify_recent_telegram_users_does_not_apply_payload_failure_route_from_filtered_slot(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    failed_account_id = store.resolve_or_create_account("telegram:user:111", display_label="Failed")
    current_account_id = store.resolve_or_create_account("telegram:username:ada", display_label="Current")
    store.update_identity_route("telegram:user:111", channel="telegram", chat_id="222", chat_type="private", adapter_slot=2)
    store.update_identity_route("telegram:username:ada", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": [],
                        "failed_identities": {
                            "telegram:user:111": {
                                "chat_id": 111,
                                "adapter_slot": 1,
                                "reason": "chat not found",
                            }
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    attempts: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: attempts.append(chat_id),
        adapter_slot=1,
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 1
    assert attempts == [111]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["versions"]["1.0.3"]["failed_identities"] == {
        "telegram:user:111": {
            "adapter_slot": 1,
            "chat_id": 111,
            "reason": "chat not found",
        }
    }
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:username:ada"]
    assert failed_account_id != current_account_id


def test_notify_recent_telegram_users_retries_empty_stale_failed_user_identity_key(tmp_path: Path) -> None:
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:username:ada", display_label="Ada")
    store.update_identity_route("telegram:username:ada", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": [],
                        "failed_identities": {
                            "telegram:user:111": {
                                "account_id": "not-a-valid-account-id",
                                "reason": {"not": "text"},
                            }
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    attempts: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: attempts.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 1
    assert attempts == [111]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["versions"]["1.0.3"]["failed_identities"] == {}
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:username:ada"]
    assert account_id


def test_notify_recent_telegram_users_clears_stale_route_failure_for_already_sent_alias(tmp_path: Path) -> None:
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:username:ada", display_label="Ada")
    store.update_identity_route("telegram:username:ada", channel="telegram", chat_id="111", chat_type="private", adapter_slot=1)
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": ["telegram:username:ada"],
                        "failed_identities": {"telegram:user:111": {"reason": "chat not found"}},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    attempts: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: attempts.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 0
    assert attempts == []
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["versions"]["1.0.3"]["failed_identities"] == {}
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:username:ada"]
    assert account_id


def test_notify_recent_telegram_users_clears_failure_for_already_sent_identity(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Ada")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": ["telegram:user:111"],
                        "failed_identities": {
                            "telegram:user:111": {
                                "adapter_slot": 1,
                                "chat_id": 111,
                                "reason": "chat not found",
                            }
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    attempts: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, _text: attempts.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 0
    assert attempts == []
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["versions"]["1.0.3"]["failed_identities"] == {}


def test_notify_recent_telegram_users_retries_malformed_route_failure(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Moved")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "versions": {
                    "1.0.3": {
                        "sent_identities": [],
                        "failed_identities": {"telegram:user:111": {"reason": "chat not found"}},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    sent: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, text: sent.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 1
    assert sent == [111]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["versions"]["1.0.3"]["failed_identities"] == {}


def test_notify_recent_telegram_users_recovers_malformed_version_state(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({"versions": {"1.0.3": ["not", "an", "object"]}}), encoding="utf-8")
    sent: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, text: sent.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )
    state = json.loads(state_path.read_text(encoding="utf-8"))

    assert count == 1
    assert sent == [111]
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111"]
    assert state["versions"]["1.0.3"]["failed_identities"] == {}


def test_notify_recent_telegram_users_recovers_malformed_sent_identity_list(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps({"versions": {"1.0.3": {"sent_identities": "telegram:user:111", "failed_identities": {}}}}),
        encoding="utf-8",
    )
    sent: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.3",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, text: sent.append(chat_id),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )
    state = json.loads(state_path.read_text(encoding="utf-8"))

    assert count == 1
    assert sent == [111]
    assert state["versions"]["1.0.3"]["sent_identities"] == ["telegram:user:111"]
    assert "t" not in state["versions"]["1.0.3"]["sent_identities"]


def test_notify_recent_telegram_users_requires_github_version_when_repo_root_is_given(tmp_path: Path, monkeypatch) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    sent: list[int] = []
    skips: list[str] = []

    monkeypatch.setattr("TeeBotus.core.version_notifications.github_has_version", lambda repo_root, version: False)

    count = notify_recent_telegram_users_for_version(
        version="1.0.99",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, text: sent.append(chat_id),
        repo_root=tmp_path,
        on_skip=lambda reason: skips.append(reason),
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 0
    assert sent == []
    assert skips == ["GitHub tag v1.0.99 not found on remote"]


def test_notify_recent_telegram_users_does_not_check_github_when_version_already_delivered(
    tmp_path: Path,
    monkeypatch,
) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    state_path = tmp_path / "instances" / "Demo" / "data" / "Version_Notifications.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps({"versions": {"1.0.99": {"sent_identities": ["telegram:user:111"]}}}),
        encoding="utf-8",
    )

    def fail_github_lookup(*_args: object, **_kwargs: object) -> bool:
        raise AssertionError("already delivered versions must not check GitHub")

    monkeypatch.setattr("TeeBotus.core.version_notifications.github_has_version", fail_github_lookup)
    monkeypatch.setattr("TeeBotus.core.version_notifications.github_repo_url", fail_github_lookup)
    sent: list[int] = []

    count = notify_recent_telegram_users_for_version(
        version="1.0.99",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, text: sent.append(chat_id),
        repo_root=tmp_path,
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 0
    assert sent == []


def test_notify_recent_telegram_users_includes_normalized_github_repo_link(tmp_path: Path, monkeypatch) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    sent: list[str] = []

    monkeypatch.setattr("TeeBotus.core.version_notifications.github_has_version", lambda repo_root, version: True)
    monkeypatch.setattr("TeeBotus.core.version_notifications.github_repo_url", lambda repo_root: "https://github.com/example/project")

    count = notify_recent_telegram_users_for_version(
        version="1.0.99",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, text: sent.append(text),
        repo_root=tmp_path,
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 1
    assert "Repo: https://github.com/example/project" in sent[0]


def test_notify_recent_telegram_users_treats_empty_repo_url_as_remote_lookup(
    tmp_path: Path,
    monkeypatch,
) -> None:
    store = _store(tmp_path)
    store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    sent: list[str] = []

    monkeypatch.setattr("TeeBotus.core.version_notifications.github_has_version", lambda repo_root, version: True)
    monkeypatch.setattr("TeeBotus.core.version_notifications.github_repo_url", lambda repo_root: "https://github.com/example/project")

    count = notify_recent_telegram_users_for_version(
        version="1.0.99",
        instances_dir=tmp_path / "instances",
        instance_name="Demo",
        account_store=store,
        send_message=lambda chat_id, text: sent.append(text),
        repo_root=tmp_path,
        repo_url="",
        now=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    assert count == 1
    assert "Repo: https://github.com/example/project" in sent[0]


def test_github_has_version_normalizes_uppercase_version_prefix(tmp_path: Path, monkeypatch) -> None:
    calls: list[tuple[list[str], dict[str, object]]] = []

    class Result:
        returncode = 0
        stdout = "refs/tags/v1.0.3"

    def fake_run(args, **_kwargs):
        calls.append((list(args), dict(_kwargs)))
        return Result()

    monkeypatch.setattr("TeeBotus.core.version_notifications.subprocess.run", fake_run)

    assert github_has_version(tmp_path, "V1.0.3") is True
    assert calls[0][0][-1] == "v1.0.3"
    assert calls[0][1].get("cwd") == tmp_path.resolve()


def test_github_has_version_uses_normalized_repo_root_for_cwd(tmp_path: Path, monkeypatch) -> None:
    class Result:
        returncode = 0
        stdout = "refs/tags/v1.0.3"

    calls: list[object] = []

    def fake_run(args, **kwargs):
        calls.append(kwargs["cwd"])
        return Result()

    monkeypatch.setattr("TeeBotus.core.version_notifications.subprocess.run", fake_run)
    normalized_root = (tmp_path / "..").resolve()

    assert github_has_version(tmp_path / "..", "1.0.3") is True

    assert calls[0] == normalized_root


def test_github_has_version_rejects_unrelated_remote_tag_output(tmp_path: Path, monkeypatch) -> None:
    class Result:
        returncode = 0
        stdout = "a" * 40 + "\trefs/tags/v9.9.9\n"

    monkeypatch.setattr("TeeBotus.core.version_notifications.subprocess.run", lambda *args, **kwargs: Result())

    assert github_has_version(tmp_path, "1.0.3") is False


def test_github_repo_url_normalizes_https_remote(tmp_path: Path, monkeypatch) -> None:
    class Result:
        returncode = 0
        stdout = "https://github.com/H234598/TeeBotus.git\n"

    monkeypatch.setattr("TeeBotus.core.version_notifications.subprocess.run", lambda *args, **kwargs: Result())

    assert github_repo_url(tmp_path) == "https://github.com/H234598/TeeBotus"


def test_github_repo_url_upgrades_http_remote_to_https(tmp_path: Path, monkeypatch) -> None:
    class Result:
        returncode = 0
        stdout = "http://github.com/H234598/TeeBotus.git\n"

    monkeypatch.setattr("TeeBotus.core.version_notifications.subprocess.run", lambda *args, **kwargs: Result())

    assert github_repo_url(tmp_path) == "https://github.com/H234598/TeeBotus"


def test_github_repo_url_strips_https_remote_credentials(tmp_path: Path, monkeypatch) -> None:
    leaked_token = "github_pat_" + "A" * 24

    class Result:
        returncode = 0
        stdout = f"https://user:{leaked_token}@github.com/H234598/TeeBotus.git?token={leaked_token}#frag\n"

    monkeypatch.setattr("TeeBotus.core.version_notifications.subprocess.run", lambda *args, **kwargs: Result())

    repo_url = github_repo_url(tmp_path)
    commit_url = github_commit_history_url(tmp_path)

    assert repo_url == "https://github.com/H234598/TeeBotus"
    assert commit_url == "https://github.com/H234598/TeeBotus/commits/main"
    assert leaked_token not in repo_url
    assert leaked_token not in commit_url


def test_github_repo_url_strips_ssh_remote_query_and_fragment(tmp_path: Path, monkeypatch) -> None:
    leaked_token = "github_pat_" + "B" * 24

    class Result:
        returncode = 0
        stdout = f"ssh://git@github.com/H234598/TeeBotus.git?token={leaked_token}#{leaked_token}\n"

    monkeypatch.setattr("TeeBotus.core.version_notifications.subprocess.run", lambda *args, **kwargs: Result())

    repo_url = github_repo_url(tmp_path)

    assert repo_url == "https://github.com/H234598/TeeBotus"
    assert leaked_token not in repo_url


def test_github_repo_url_strips_scp_like_remote_query_and_fragment(tmp_path: Path, monkeypatch) -> None:
    leaked_token = "github_pat_" + "C" * 24

    class Result:
        returncode = 0
        stdout = f"git@github.com:H234598/TeeBotus.git?token={leaked_token}#{leaked_token}\n"

    monkeypatch.setattr("TeeBotus.core.version_notifications.subprocess.run", lambda *args, **kwargs: Result())

    repo_url = github_repo_url(tmp_path)

    assert repo_url == "https://github.com/H234598/TeeBotus"
    assert leaked_token not in repo_url


def test_github_repo_url_normalizes_ssh_remote_with_port(tmp_path: Path, monkeypatch) -> None:
    class Result:
        returncode = 0
        stdout = "ssh://git@github.com:22/example/project.git\n"

    monkeypatch.setattr("TeeBotus.core.version_notifications.subprocess.run", lambda *args, **kwargs: Result())

    assert github_repo_url(tmp_path) == "https://github.com/example/project"


def test_github_repo_url_uses_default_for_local_remote_paths(tmp_path: Path, monkeypatch) -> None:
    class Result:
        returncode = 0
        stdout = "/home/teladi/private/TeeBotus.git\n"

    monkeypatch.setattr("TeeBotus.core.version_notifications.subprocess.run", lambda *args, **kwargs: Result())

    repo_url = github_repo_url(tmp_path)

    assert repo_url == "https://github.com/H234598/TeeBotus"
    assert "/home/teladi" not in repo_url


def test_github_repo_url_uses_default_for_non_github_https_remotes(tmp_path: Path, monkeypatch) -> None:
    class Result:
        returncode = 0
        stdout = "https://gitlab.internal.example/H234598/TeeBotus.git\n"

    monkeypatch.setattr("TeeBotus.core.version_notifications.subprocess.run", lambda *args, **kwargs: Result())

    repo_url = github_repo_url(tmp_path)

    assert repo_url == "https://github.com/H234598/TeeBotus"
    assert "gitlab.internal" not in repo_url


def test_github_repo_url_uses_default_for_invalid_remote_port(tmp_path: Path, monkeypatch) -> None:
    class Result:
        returncode = 0
        stdout = "https://github.com:bad/H234598/TeeBotus.git\n"

    monkeypatch.setattr("TeeBotus.core.version_notifications.subprocess.run", lambda *args, **kwargs: Result())

    assert github_repo_url(tmp_path) == "https://github.com/H234598/TeeBotus"


def test_github_repo_url_uses_default_for_path_traversal_remote(tmp_path: Path, monkeypatch) -> None:
    class Result:
        returncode = 0
        stdout = "https://github.com/../private.git\n"

    monkeypatch.setattr("TeeBotus.core.version_notifications.subprocess.run", lambda *args, **kwargs: Result())

    repo_url = github_repo_url(tmp_path)

    assert repo_url == "https://github.com/H234598/TeeBotus"
    assert ".." not in repo_url


def test_github_repo_url_uses_default_for_encoded_control_remote(tmp_path: Path, monkeypatch) -> None:
    class Result:
        returncode = 0
        stdout = "https://github.com/H234598/TeeBotus%0AInjected.git\n"

    monkeypatch.setattr("TeeBotus.core.version_notifications.subprocess.run", lambda *args, **kwargs: Result())

    repo_url = github_repo_url(tmp_path)

    assert repo_url == "https://github.com/H234598/TeeBotus"
    assert "%0A" not in repo_url


def test_github_repo_url_uses_normalized_repo_root_for_cwd(tmp_path: Path, monkeypatch) -> None:
    calls: list[object] = []

    class Result:
        returncode = 0
        stdout = "https://github.com/H234598/TeeBotus.git\n"

    def fake_run(args, **kwargs):
        calls.append(kwargs["cwd"])
        return Result()

    monkeypatch.setattr("TeeBotus.core.version_notifications.subprocess.run", fake_run)
    normalized_root = (tmp_path / "..").resolve()

    assert github_repo_url(tmp_path / "..") == "https://github.com/H234598/TeeBotus"
    assert calls[0] == normalized_root


def test_version_notification_text_strips_repo_url_credentials() -> None:
    leaked_token = "github_pat_" + "A" * 24

    text = build_version_notification_text(
        version="1.0.3",
        repo_url=f"https://user:{leaked_token}@github.com/H234598/TeeBotus.git?token={leaked_token}#frag",
    )

    assert "Repo: https://github.com/H234598/TeeBotus" in text
    assert leaked_token not in text
    assert "user:" not in text


def test_version_notification_text_normalizes_version_prefix() -> None:
    text = build_version_notification_text(version="v1.0.3")

    assert "Version 1.0.3" in text
    assert "Version v1.0.3" not in text


def test_version_notification_text_keeps_version_on_one_line() -> None:
    text = build_version_notification_text(version="v1.0.3\nRepo: https://evil.example\x00")

    assert "Version 1.0.3 Repo: https://evil.example" in text
    assert "\x00" not in text
    assert "\nRepo: https://evil.example" not in text


def test_version_notification_text_sanitizes_empty_version_fallback() -> None:
    text = build_version_notification_text(version="\x00")

    assert "\x00" not in text


def test_github_commit_history_url_appends_commits_main(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("TeeBotus.core.status.github_repo_url", lambda _repo_root: "https://github.com/H234598/TeeBotus")

    assert github_commit_history_url(tmp_path) == "https://github.com/H234598/TeeBotus/commits/main"


def test_codex_history_status_lines_report_counts_and_latest(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.append_codex_history_item(
        INSTANCE_STATE_ACCOUNT_ID,
        {
            "status": "accepted",
            "summary_prefix": "v1.8.0 #0001",
            "project": {"repo_id": "repo-teebotus", "repo_name": "TeeBotus"},
            "summary": {"title": "Erster Lauf"},
        },
    )
    store.append_codex_history_item(
        INSTANCE_STATE_ACCOUNT_ID,
        {
            "status": "failed",
            "kind": "codex_strategy_analysis",
            "summary_prefix": "v1.8.0 #0002",
            "project": {"repo_id": "repo-teebotus", "repo_name": "TeeBotus"},
            "summary": {"title": "Dispatch Fehler"},
        },
    )
    store.append_codex_history_item(
        INSTANCE_STATE_ACCOUNT_ID,
        {
            "status": "queued",
            "kind": "codex_graph_artifact",
            "summary_prefix": "v1.8.0 #0003",
            "project": {"repo_id": "repo-teebotus", "repo_name": "TeeBotus"},
            "summary": {"title": "Noch offen"},
        },
    )

    assert codex_history_status_lines(instance_name="Demo", account_store=store) == [
        (
            "codex_history=Demo status=warning queued=1 failed=1 total=3 problem_statuses=failed:1,queued:1 latest_repo=TeeBotus "
            "latest_prefix=v1.8.0_#0003 latest_kind=codex_graph_artifact "
            "run_summaries=1 strategies=1 graphs=1 other=0"
        ),
        (
            "codex_history_repo=Demo repo=TeeBotus status=warning queued=1 failed=1 total=3 problem_statuses=failed:1,queued:1 "
            "run_summaries=1 strategies=1 graphs=1 other=0 latest_prefix=v1.8.0_#0003 "
            "latest_status=queued latest_kind=codex_graph_artifact latest_title=Noch_offen"
        ),
    ]


def test_codex_history_status_warns_for_skipped_item(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.append_codex_history_item(
        INSTANCE_STATE_ACCOUNT_ID,
        {
            "status": "skipped",
            "summary_prefix": "v1.8.0 #0001",
            "project": {"repo_name": "TeeBotus"},
            "summary": {"title": "Keine Empfaenger"},
        },
    )

    lines = codex_history_status_lines(instance_name="Demo", account_store=store)

    assert "codex_history=Demo status=warning queued=0 failed=0 total=1 skipped=1" in lines[0]
    assert "problem_statuses=skipped:1 skip_reasons=unknown:1" in lines[0]
    assert "codex_history_repo=Demo repo=TeeBotus status=warning queued=0 failed=0 total=1 skipped=1" in lines[1]
    assert "problem_statuses=skipped:1 skip_reasons=unknown:1" in lines[1]


def test_codex_history_status_preserves_dispatcher_terminal_status_tokens(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.append_codex_history_item(
        INSTANCE_STATE_ACCOUNT_ID,
        {
            "status": "discarded",
            "summary_prefix": "v1.8.0 #0001",
            "project": {"repo_name": "TeeBotus"},
            "summary": {"title": "Verworfen"},
        },
    )
    store.append_codex_history_item(
        INSTANCE_STATE_ACCOUNT_ID,
        {
            "status": "delivering",
            "summary_prefix": "v1.8.0 #0002",
            "project": {"repo_name": "TeeBotus"},
            "summary": {"title": "In Zustellung"},
        },
    )

    lines = codex_history_status_lines(instance_name="Demo", account_store=store)

    assert "problem_statuses=delivering:1,discarded:1" in lines[0]
    assert "problem_statuses=delivering:1,discarded:1" in lines[1]
    assert "latest_status=delivering" in lines[1]
    assert "unknown:2" not in "\n".join(lines)


def test_codex_history_status_warns_for_malformed_backend_row() -> None:
    class MalformedHistoryStore:
        def read_codex_history_outbox(self, _account_id: str):
            return [None]

    lines = codex_history_status_lines(instance_name="Demo", account_store=MalformedHistoryStore())

    assert lines == [
        "codex_history=Demo status=warning queued=0 failed=0 total=1 problem_statuses=malformed:1 latest_repo=<none> "
        "latest_prefix=<none> latest_kind=<none> run_summaries=0 strategies=0 graphs=0 other=0"
    ]


def test_codex_history_status_rejects_malformed_backend_container() -> None:
    class MalformedHistoryStore:
        def read_codex_history_outbox(self, _account_id: str):
            return {"history": []}

    lines = codex_history_status_lines(instance_name="Demo", account_store=MalformedHistoryStore())

    assert lines == [
        "codex_history=Demo status=unknown error=codex_history_outbox_has_invalid_shape_(expected_list)",
    ]


def test_codex_history_status_prefers_readonly_store_reader() -> None:
    class ReadOnlyHistoryStore:
        def read_codex_history_outbox_readonly(self, _account_id: str):
            return [{"id": "history", "status": "accepted", "project": {"repo_name": "TeeBotus"}}]

        def read_codex_history_outbox(self, _account_id: str):
            raise AssertionError("status must not use migrating Codex-History reader")

    lines = codex_history_status_lines(instance_name="Demo", account_store=ReadOnlyHistoryStore())

    assert lines[0].startswith("codex_history=Demo status=ok")
    assert lines[1].startswith("codex_history_repo=Demo repo=TeeBotus status=ok")


def test_codex_history_status_normalizes_unknown_status_token(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.append_codex_history_item(
        INSTANCE_STATE_ACCOUNT_ID,
        {
            "status": "queued\nsecret",
            "summary_prefix": "v1.8.0 #0001",
            "project": {"repo_name": "TeeBotus"},
            "summary": {"title": "Statusfehler"},
        },
    )

    lines = codex_history_status_lines(instance_name="Demo", account_store=store)

    assert lines[0].startswith("codex_history=Demo status=warning")
    assert "latest_kind=codex_run_summary" in lines[0]
    assert "codex_history_repo=Demo repo=TeeBotus status=warning" in lines[1]
    assert "latest_status=unknown" in lines[1]


def test_codex_history_status_uses_creation_time_for_latest_entry(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.append_codex_history_item(
        INSTANCE_STATE_ACCOUNT_ID,
        {
            "status": "accepted",
            "summary_prefix": "v1.0.0 #0002",
            "created_at": "2026-07-13T10:00:00+00:00",
            "project": {"repo_name": "TeeBotus"},
            "summary": {"title": "Neuere Summary"},
        },
    )
    store.append_codex_history_item(
        INSTANCE_STATE_ACCOUNT_ID,
        {
            "status": "accepted",
            "summary_prefix": "v1.0.0 #0001",
            "created_at": "2026-07-12T10:00:00+00:00",
            "project": {"repo_name": "TeeBotus"},
            "summary": {"title": "Aeltere Summary"},
        },
    )

    lines = codex_history_status_lines(instance_name="Demo", account_store=store)

    assert "latest_prefix=v1.0.0_#0002" in lines[0]
    assert "latest_prefix=v1.0.0_#0002" in lines[1]
    assert all("\n" not in line for line in lines)


def test_codex_history_status_lines_validates_and_normalizes_instance_name(tmp_path: Path) -> None:
    store = _store(tmp_path)

    invalid = codex_history_status_lines(instance_name="../outside", account_store=store)
    normalized = codex_history_status_lines(instance_name=" Demo ", account_store=store)

    assert invalid == ["codex_history=../outside status=unknown error=invalid_instance_name"]
    assert normalized == [
        "codex_history=Demo status=ok queued=0 failed=0 total=0 latest_repo=<none> latest_prefix=<none> "
        "latest_kind=<none> run_summaries=0 strategies=0 graphs=0 other=0",
    ]


def test_account_memory_index_health_lines_report_broken_account(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("TeeBotus.core.status.SecretToolInstanceSecretProvider", lambda **_kwargs: StaticSecretProvider(b"x" * 32))
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    store.write_memory_entries(account_id, [{"id": "mem_live", "user_text": "Mond"}])
    store.write_memory_index(
        account_id,
        {
            "scope": "legacy",
            "index": {
                "recent_ids": ["mem_missing"],
                "keywords": {"mond": ["mem_live"]},
                "entries": {"mem_live": {}, "mem_missing": {}},
            },
        },
    )

    lines = account_memory_index_health_lines(instance_name="Demo", project_root=tmp_path)

    assert len(lines) == 2
    assert lines[0].startswith(f"account_memory=Demo/{account_id} status=broken error=")
    assert "index scope is not account" in lines[0]
    assert "recent_ids missing entries: mem_missing" in lines[0]
    assert "index.entries missing entries: mem_missing" in lines[0]
    assert lines[1] == (
        f'account_memory_recovery=Demo status=needed command="python3 -m TeeBotus.admin memory-recovery --instances-dir {tmp_path / "instances"} --instances Demo"'
    )


def test_account_memory_index_health_sqlite_env_does_not_create_missing_database(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("TeeBotus.core.status.SecretToolInstanceSecretProvider", lambda **_kwargs: StaticSecretProvider(b"x" * 32))
    monkeypatch.delenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", raising=False)
    monkeypatch.delenv("TEEBOTUS_ACCOUNT_MEMORY_SQLITE_PATH", raising=False)
    monkeypatch.delenv("TEEBOTUS_ACCOUNT_MEMORY_SQLITE_FALLBACK_PATH", raising=False)
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    store.write_memory_entries(account_id, [{"id": "mem_live", "user_text": "Mond"}])
    store.write_memory_index(
        account_id,
        {
            "scope": "legacy",
            "index": {
                "recent_ids": ["mem_missing"],
                "keywords": {"mond": ["mem_live"]},
                "entries": {"mem_live": {}, "mem_missing": {}},
            },
        },
    )
    accounts_root = tmp_path / "instances" / "Demo" / "data" / "accounts"
    primary = accounts_root / "Account_Memory.sqlite3"
    fallback = accounts_root / "Account_Memory.backup.sqlite3"
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", "sqlite")

    lines = account_memory_index_health_lines(instance_name="Demo", project_root=tmp_path)

    assert any("index scope is not account" in line for line in lines)
    assert not primary.exists()
    assert not fallback.exists()


def test_account_memory_index_health_warns_for_uninitialized_sqlite_backend(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", "sqlite")
    monkeypatch.delenv("TEEBOTUS_ACCOUNT_MEMORY_SQLITE_PATH", raising=False)
    monkeypatch.delenv("TEEBOTUS_ACCOUNT_MEMORY_SQLITE_FALLBACK_PATH", raising=False)
    monkeypatch.setattr("TeeBotus.core.status.SecretToolInstanceSecretProvider", lambda **_kwargs: StaticSecretProvider(b"x" * 32))
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="Fresh")

    lines = account_memory_index_health_lines(instance_name="Demo", project_root=tmp_path)

    assert lines == [f"account_memory=Demo/{account_id} status=ok warning=memory_database_uninitialized"]
    accounts_root = tmp_path / "instances" / "Demo" / "data" / "accounts"
    assert not (accounts_root / "Account_Memory.sqlite3").exists()
    assert not (accounts_root / "Account_Memory.backup.sqlite3").exists()


def test_account_memory_index_health_rejects_instance_path_traversal(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "accounts").write_text("must not be inspected", encoding="utf-8")

    lines = account_memory_index_health_lines(instance_name="../outside", project_root=tmp_path)

    assert lines == ["account_memory=../outside status=unknown error=invalid_instance_name"]


def test_account_memory_index_health_uses_database_when_profile_envelope_is_stale(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", "sqlite")
    monkeypatch.setattr("TeeBotus.core.status.SecretToolInstanceSecretProvider", lambda **_kwargs: StaticSecretProvider(b"x" * 32))
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    store.append_structured_memory_entry(account_id, {"id": "mem_live", "user_text": "Mond", "bot_text": "Tee"})
    stale_profile_store = AccountStore(
        tmp_path / "instances" / "Demo" / "data" / "accounts",
        "Demo",
        secret_provider=StaticSecretProvider(b"y" * 32),
        create_dirs=False,
    )
    profile_path = stale_profile_store.account_dir(account_id) / "Account_Profile.json"
    stale_profile = {"schema_version": 1, "instance": "Demo", "account_id": account_id, "status": "active"}
    profile_path.write_bytes(
        stale_profile_store.vault.encrypt(
            json.dumps(stale_profile, sort_keys=True).encode("utf-8"),
            kind="Account_Profile.json",
        )
    )

    lines = account_memory_index_health_lines(instance_name="Demo", project_root=tmp_path)

    assert lines == [
        f"account_memory_metadata=Demo status=broken item=accounts_dir path={tmp_path / 'instances' / 'Demo' / 'data' / 'accounts' / 'accounts'} accounts={account_id[:12]} error=encrypted envelope authentication failed",
        f"account_memory=Demo/{account_id} status=broken error=profile_unreadable:encrypted envelope authentication failed",
        f'account_memory_recovery=Demo status=needed command="python3 -m TeeBotus.admin memory-recovery --instances-dir {tmp_path / "instances"} --instances Demo"',
    ]


def test_account_memory_index_health_reports_unreadable_account_metadata(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", "sqlite")
    monkeypatch.setattr("TeeBotus.core.status.SecretToolInstanceSecretProvider", lambda **_kwargs: StaticSecretProvider(b"x" * 32))
    accounts_root = tmp_path / "instances" / "Demo" / "data" / "accounts"
    bad_store = AccountStore(accounts_root, "Demo", secret_provider=StaticSecretProvider(b"y" * 32))
    account_id = bad_store.resolve_or_create_account("telegram:user:111", display_label="Stale")
    bad_store.vault.write_json(accounts_root / "Account_Secrets.json", {"schema_version": 1, "secrets": {}})

    lines = account_memory_index_health_lines(instance_name="Demo", project_root=tmp_path)

    assert any("account_memory_metadata=Demo status=broken item=account_index" in line for line in lines)
    assert any("account_memory_metadata=Demo status=broken item=identity_mapping" in line for line in lines)
    assert any("account_memory_metadata=Demo status=broken item=account_secrets" in line for line in lines)
    assert any("account_memory_metadata=Demo status=broken item=accounts_dir" in line and f"accounts={account_id[:12]}" in line for line in lines)
    assert any(
        line == (
            f"account_memory=Demo/{account_id} status=broken "
            "error=profile_unreadable:encrypted envelope authentication failed "
            "warning=memory_database_uninitialized"
        )
        for line in lines
    )
    assert lines[-1] == (
        f'account_memory_recovery=Demo status=needed command="python3 -m TeeBotus.admin memory-recovery --instances-dir {tmp_path / "instances"} --instances Demo"'
    )


def test_account_metadata_health_lines_fail_closed_on_value_error(tmp_path: Path) -> None:
    root = tmp_path / "accounts"
    metadata_path = root / "Account_Index.json"
    metadata_path.parent.mkdir(parents=True)
    metadata_path.write_text("{\"accounts\": []}", encoding="utf-8")
    metadata_path.write_text("malformed", encoding="utf-8")
    account_dir = root / "accounts" / ("a" * 128)
    account_dir.mkdir(parents=True)
    (account_dir / "Account_Profile.json").write_text("malformed", encoding="utf-8")

    class BrokenVault:
        def read_json(self, _path: Path, _default: object) -> object:
            raise ValueError("metadata parser failed")

    store = SimpleNamespace(root=root, vault=BrokenVault(), accounts_dir=root / "accounts")

    lines = _account_metadata_health_lines(store, [account_dir], instance_name="Demo")

    assert lines == [
        f"account_memory_metadata=Demo status=broken item=account_index path={metadata_path} error=metadata parser failed",
        f"account_memory_metadata=Demo status=broken item=accounts_dir path={root / 'accounts'} accounts={'a' * 12} error=metadata parser failed",
    ]


def test_account_metadata_health_lines_fail_closed_on_unexpected_error(tmp_path: Path) -> None:
    root = tmp_path / "accounts"
    metadata_path = root / "Account_Index.json"
    metadata_path.parent.mkdir(parents=True)
    metadata_path.write_text("{}", encoding="utf-8")
    account_dir = root / "accounts" / ("a" * 128)
    account_dir.mkdir(parents=True)
    (account_dir / "Account_Profile.json").write_text("{}", encoding="utf-8")

    class BrokenVault:
        def read_json(self, _path: Path, _default: object) -> object:
            raise RuntimeError("unexpected vault failure")

    store = SimpleNamespace(root=root, vault=BrokenVault(), accounts_dir=root / "accounts")

    lines = _account_metadata_health_lines(store, [account_dir], instance_name="Demo")

    assert lines == [
        f"account_memory_metadata=Demo status=broken item=account_index path={metadata_path} error=unexpected vault failure",
        f"account_memory_metadata=Demo status=broken item=accounts_dir path={root / 'accounts'} accounts={'a' * 12} error=unexpected vault failure",
    ]


def test_account_metadata_health_lines_rejects_non_object_documents(tmp_path: Path) -> None:
    root = tmp_path / "accounts"
    metadata_path = root / "Account_Index.json"
    metadata_path.parent.mkdir(parents=True)
    metadata_path.write_text("[]", encoding="utf-8")

    class BrokenShapeVault:
        def read_json(self, _path: Path, _default: object) -> object:
            return []

    store = SimpleNamespace(root=root, vault=BrokenShapeVault(), accounts_dir=root / "accounts")

    lines = _account_metadata_health_lines(store, [], instance_name="Demo")

    assert lines == [
        f"account_memory_metadata=Demo status=broken item=account_index path={metadata_path} error=metadata document is not an object",
    ]


def test_account_metadata_health_lines_rejects_invalid_account_index_shape(tmp_path: Path) -> None:
    root = tmp_path / "accounts"
    metadata_path = root / "Account_Index.json"
    metadata_path.parent.mkdir(parents=True)
    metadata_path.write_text("{\"accounts\": []}", encoding="utf-8")

    class BrokenShapeVault:
        def read_json(self, _path: Path, _default: object) -> object:
            return {"accounts": []}

    store = SimpleNamespace(root=root, vault=BrokenShapeVault(), accounts_dir=root / "accounts")

    lines = _account_metadata_health_lines(store, [], instance_name="Demo")

    assert lines == [
        f"account_memory_metadata=Demo status=broken item=account_index path={metadata_path} error=account index accounts is not an object",
    ]


def test_account_memory_index_health_reports_recovery_when_store_open_fails(tmp_path: Path, monkeypatch) -> None:
    account_id = "a" * 128
    account_dir = tmp_path / "instances" / "Demo" / "data" / "accounts" / "accounts" / account_id
    account_dir.mkdir(parents=True)

    class FailingStore:
        def __init__(self, *_args, **_kwargs) -> None:
            raise AccountStoreError("instance secret is missing")

    monkeypatch.setattr("TeeBotus.core.status.AccountStore", FailingStore)

    lines = account_memory_index_health_lines(instance_name="Demo", project_root=tmp_path)

    assert lines == [
        "account_memory=Demo status=broken error=AccountStoreError: instance secret is missing",
        f"account_memory=Demo/{account_id} status=broken error=account_store_unavailable:AccountStoreError: instance secret is missing",
        f'account_memory_recovery=Demo status=needed command="python3 -m TeeBotus.admin memory-recovery --instances-dir {tmp_path / "instances"} --instances Demo"',
    ]


def test_account_memory_index_health_suppresses_expected_database_decryption_logs(tmp_path: Path, monkeypatch, caplog) -> None:
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", "sqlite")
    monkeypatch.setattr("TeeBotus.core.status.SecretToolInstanceSecretProvider", lambda **_kwargs: StaticSecretProvider(b"x" * 32))
    store = _store(tmp_path)
    account_id = store.resolve_or_create_account("telegram:user:111", display_label="Fresh")
    old_backend = SQLiteAccountMemoryBackend(
        instance_name="Demo",
        provider=StaticSecretProvider(b"y" * 32),
        purpose=ACCOUNT_MEMORY_KEY_PURPOSE,
        config=SQLiteMemoryConfig(
            path=tmp_path / "instances" / "Demo" / "data" / "accounts" / "Account_Memory.sqlite3",
            fallback_path=None,
        ),
    )
    old_backend.write_entries(account_id, [{"id": "mem_live", "user_text": "Mond"}])
    old_backend.write_index(account_id, {"scope": "account", "index": {}})

    with caplog.at_level("CRITICAL", logger="TeeBotus"):
        lines = account_memory_index_health_lines(instance_name="Demo", project_root=tmp_path)

    assert len(lines) == 2
    assert "status=broken" in lines[0]
    assert "database entries unreadable" in lines[0]
    assert "database index unreadable" in lines[0]
    assert lines[1].startswith("account_memory_recovery=Demo status=needed")
    assert "SQLite account-memory skipped corrupt rows" not in caplog.text
    assert "SQLite account-memory index could not be decrypted" not in caplog.text


def test_account_memory_index_health_reports_stale_fallback_sync(tmp_path: Path, monkeypatch) -> None:
    account_id = "a" * 128
    account_dir = tmp_path / "instances" / "Demo" / "data" / "accounts" / "accounts" / account_id
    account_dir.mkdir(parents=True)

    class Backend:
        stale_fallback_entry_account_ids = (account_id,)
        stale_fallback_index_account_ids: tuple[str, ...] = ()
        last_fallback_sync_error = "write_entries: fallback unavailable"

    class FakeStore:
        account_memory_backend = Backend()

        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def _read_account_profile(self, _account_id: str) -> dict[str, object]:
            return {"status": "active"}

        def check_structured_memory_index(
            self,
            _account_id: str,
            *,
            require_resolvable: bool = True,
            read_only: bool = False,
        ) -> object:
            return SimpleNamespace(ok=True, errors=())

    monkeypatch.setattr("TeeBotus.core.status.AccountStore", FakeStore)

    lines = account_memory_index_health_lines(instance_name="Demo", project_root=tmp_path)

    assert lines == [
        f"account_memory=Demo/{account_id} status=ok warning=fallback_sync_stale:entries:write_entries: fallback unavailable"
    ]


def test_account_memory_index_health_survives_broken_fallback_diagnostics(tmp_path: Path, monkeypatch) -> None:
    account_id = "a" * 128
    account_dir = tmp_path / "instances" / "Demo" / "data" / "accounts" / "accounts" / account_id
    account_dir.mkdir(parents=True)

    class Backend:
        @property
        def stale_fallback_entry_account_ids(self):
            raise RuntimeError("fallback diagnostics unavailable")

    class FakeStore:
        account_memory_backend = Backend()

        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def _read_account_profile(self, _account_id: str) -> dict[str, object]:
            return {"status": "active"}

        def check_structured_memory_index(
            self,
            _account_id: str,
            *,
            require_resolvable: bool = True,
            read_only: bool = False,
        ) -> object:
            return SimpleNamespace(ok=True, errors=())

    monkeypatch.setattr("TeeBotus.core.status.AccountStore", FakeStore)

    lines = account_memory_index_health_lines(instance_name="Demo", project_root=tmp_path)

    assert lines == [
        "account_memory=Demo/__instance_state status=warning warning=memory_backend_status_unavailable:RuntimeError: fallback diagnostics unavailable",
        f"account_memory=Demo/{account_id} status=ok warning=memory_backend_status_unavailable:RuntimeError: fallback diagnostics unavailable"
    ]


def test_account_memory_index_health_uses_account_specific_fallback_error(tmp_path: Path, monkeypatch) -> None:
    account_a = "a" * 128
    account_b = "b" * 128
    for account_id in (account_a, account_b):
        (tmp_path / "instances" / "Demo" / "data" / "accounts" / "accounts" / account_id).mkdir(parents=True)

    class Backend:
        stale_fallback_entry_account_ids = (account_a, account_b)
        stale_fallback_index_account_ids: tuple[str, ...] = ()
        stale_fallback_collection_account_ids: tuple[str, ...] = ()

        def fallback_sync_error_for_account(self, account_id: str) -> str:
            return f"error-{account_id[0]}"

    class FakeStore:
        account_memory_backend = Backend()

        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def _read_account_profile(self, _account_id: str) -> dict[str, object]:
            return {"status": "active"}

        def check_structured_memory_index(
            self,
            _account_id: str,
            *,
            require_resolvable: bool = True,
            read_only: bool = False,
        ) -> object:
            return SimpleNamespace(ok=True, errors=())

    monkeypatch.setattr("TeeBotus.core.status.AccountStore", FakeStore)

    lines = account_memory_index_health_lines(instance_name="Demo", project_root=tmp_path)

    assert lines == [
        f"account_memory=Demo/{account_a} status=ok warning=fallback_sync_stale:entries:error-a",
        f"account_memory=Demo/{account_b} status=ok warning=fallback_sync_stale:entries:error-b",
    ]


def test_account_memory_index_health_reports_stale_instance_collection_sync(tmp_path: Path, monkeypatch) -> None:
    account_id = "a" * 128
    account_dir = tmp_path / "instances" / "Demo" / "data" / "accounts" / "accounts" / account_id
    account_dir.mkdir(parents=True)

    class Backend:
        stale_fallback_entry_account_ids: tuple[str, ...] = ()
        stale_fallback_index_account_ids: tuple[str, ...] = ()
        stale_fallback_collection_account_ids = (INSTANCE_STATE_ACCOUNT_ID,)
        last_fallback_sync_error = "write_collection:version_notifications: fallback unavailable"

    class FakeStore:
        account_memory_backend = Backend()

        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def _read_account_profile(self, _account_id: str) -> dict[str, object]:
            return {"status": "active"}

        def check_structured_memory_index(
            self,
            _account_id: str,
            *,
            require_resolvable: bool = True,
            read_only: bool = False,
        ) -> object:
            return SimpleNamespace(ok=True, errors=())

    monkeypatch.setattr("TeeBotus.core.status.AccountStore", FakeStore)

    lines = account_memory_index_health_lines(instance_name="Demo", project_root=tmp_path)

    assert lines == [
        "account_memory=Demo/__instance_state status=warning "
        "warning=fallback_sync_stale:collections:write_collection:version_notifications: fallback unavailable",
        f"account_memory=Demo/{account_id} status=ok",
    ]


def test_account_memory_index_health_reports_none_without_accounts_or_instance_state(tmp_path: Path, monkeypatch) -> None:
    class Backend:
        stale_fallback_entry_account_ids: tuple[str, ...] = ()
        stale_fallback_index_account_ids: tuple[str, ...] = ()
        stale_fallback_collection_account_ids: tuple[str, ...] = ()
        last_fallback_sync_error = ""

    class FakeStore:
        account_memory_backend = Backend()

        def __init__(self, *_args, **_kwargs) -> None:
            pass

    monkeypatch.setattr("TeeBotus.core.status.AccountStore", FakeStore)

    lines = account_memory_index_health_lines(instance_name="Demo", project_root=tmp_path)

    assert lines == ["account_memory=Demo status=none"]


def test_account_memory_index_health_reports_sqlite_account_without_profile(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", "sqlite")
    sqlite_path = tmp_path / "instances" / "Demo" / "data" / "accounts" / "Account_Memory.sqlite3"
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_SQLITE_PATH", str(sqlite_path))
    monkeypatch.setattr(
        "TeeBotus.core.status.SecretToolInstanceSecretProvider",
        lambda **_kwargs: StaticSecretProvider(b"x" * 32),
    )
    backend = SQLiteAccountMemoryBackend(
        instance_name="Demo",
        provider=StaticSecretProvider(b"x" * 32),
        purpose=ACCOUNT_MEMORY_KEY_PURPOSE,
        config=SQLiteMemoryConfig(path=sqlite_path, fallback_path=None),
    )
    account_id = "a" * 128
    backend.write_entries(account_id, [{"id": "mem_orphan", "user_text": "orphan"}])
    backend.write_index(account_id, {"scope": "account", "index": {}})

    lines = account_memory_index_health_lines(instance_name="Demo", project_root=tmp_path)

    account_line = next(line for line in lines if line.startswith(f"account_memory=Demo/{account_id} "))
    assert "status=broken" in account_line
    assert "profile_missing_for_database_account" in account_line
    assert "account_memory=Demo status=none" not in lines


def test_account_memory_index_health_ignores_sqlite_artifact_only_accounts(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", "sqlite")
    sqlite_path = tmp_path / "instances" / "Demo" / "data" / "accounts" / "Account_Memory.sqlite3"
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_SQLITE_PATH", str(sqlite_path))
    monkeypatch.setattr(
        "TeeBotus.core.status.SecretToolInstanceSecretProvider",
        lambda **_kwargs: StaticSecretProvider(b"x" * 32),
    )
    backend = SQLiteAccountMemoryBackend(
        instance_name="Demo",
        provider=StaticSecretProvider(b"x" * 32),
        purpose=ACCOUNT_MEMORY_KEY_PURPOSE,
        config=SQLiteMemoryConfig(path=sqlite_path, fallback_path=None),
    )
    backend.write_collection("a" * 128, "status_outbox", [{"id": "status-1"}])

    lines = account_memory_index_health_lines(instance_name="Demo", project_root=tmp_path)

    assert lines == ["account_memory=Demo status=none"]


def test_account_memory_index_health_skips_lock_only_account_dir(tmp_path: Path) -> None:
    account_dir = tmp_path / "instances" / "Demo" / "data" / "accounts" / "accounts" / ("a" * 128)
    account_dir.mkdir(parents=True)
    (account_dir / "session.lock").write_text("", encoding="utf-8")

    lines = account_memory_index_health_lines(instance_name="Demo", project_root=tmp_path)

    assert lines == ["account_memory=Demo status=none"]


def test_account_memory_index_health_reports_stale_instance_collection_without_account_dirs(
    tmp_path: Path,
    monkeypatch,
) -> None:
    class Backend:
        stale_fallback_entry_account_ids: tuple[str, ...] = ()
        stale_fallback_index_account_ids: tuple[str, ...] = ()
        stale_fallback_collection_account_ids = (INSTANCE_STATE_ACCOUNT_ID,)
        last_fallback_sync_error = "write_collection:version_notifications: fallback unavailable"

    class FakeStore:
        account_memory_backend = Backend()

        def __init__(self, *_args, **_kwargs) -> None:
            pass

    monkeypatch.setattr("TeeBotus.core.status.AccountStore", FakeStore)

    lines = account_memory_index_health_lines(instance_name="Demo", project_root=tmp_path)

    assert lines == [
        "account_memory=Demo/__instance_state status=warning "
        "warning=fallback_sync_stale:collections:write_collection:version_notifications: fallback unavailable"
    ]


def test_version_notification_text_does_not_expose_memory_files() -> None:
    text = build_version_notification_text(version="1.0.3", memory_text="User_Habbits_and_behave.md crypto secret")

    assert "User_Habbits_and_behave" not in text
    assert ".md" not in text
    assert "Version 1.0.3" in text
    assert "Repo: https://github.com/H234598/TeeBotus" in text
