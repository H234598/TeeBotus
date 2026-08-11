from __future__ import annotations

import json
from pathlib import Path

from TeeBotus.admin.codex_history import main as codex_history_main
from TeeBotus.history_dispatcher_migration import migrate_codex_history_to_dispatcher
import TeeBotus.history_dispatcher_migration_cli as migration_cli
from TeeBotus.runtime.accounts import INSTANCE_STATE_ACCOUNT_ID, AccountStore, StaticSecretProvider


CANONICAL_INSTANCE = "TeeBotus_Logger"


class FakeClient:
    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, object]]] = []
        self.deduplicated = False

    def request(self, operation: str, body: dict[str, object]) -> dict[str, object]:
        self.requests.append((operation, body))
        return {"ok": True, "data": {"deduplicated": self.deduplicated}}


def _store(tmp_path: Path) -> AccountStore:
    instance_dir = tmp_path / CANONICAL_INSTANCE
    (instance_dir / "data" / "accounts").mkdir(parents=True)
    return AccountStore(
        instance_dir / "data" / "accounts",
        CANONICAL_INSTANCE,
        StaticSecretProvider(b"m" * 32),
    )


def _row() -> dict[str, object]:
    return {
        "id": "legacy-migration-1",
        "kind": "codex_run_summary",
        "source": "teebotus-legacy",
        "summary": {"text": "sensitive history payload"},
    }


def test_migrate_to_dispatcher_dry_run_is_write_free(tmp_path: Path, capsys) -> None:
    store = _store(tmp_path)
    store.write_codex_history_outbox(INSTANCE_STATE_ACCOUNT_ID, [_row()])
    before = {path.relative_to(tmp_path): path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}

    result = codex_history_main(
        [
            "migrate-to-dispatcher",
            "--instances-dir",
            str(tmp_path),
            "--instance",
            CANONICAL_INSTANCE,
            "--dry-run",
            "--format",
            "json",
        ],
        provider=StaticSecretProvider(b"m" * 32),
    )

    payload = json.loads(capsys.readouterr().out)
    after = {path.relative_to(tmp_path): path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    assert result == 0
    assert payload["dry_run"] is True
    assert payload["imported"] == 1
    assert payload["source_digest"]
    assert after == before


def test_migrate_to_dispatcher_streams_without_plaintext_staging(tmp_path: Path, monkeypatch) -> None:
    store = _store(tmp_path)
    store.write_codex_history_outbox(INSTANCE_STATE_ACCOUNT_ID, [_row()])
    fake = FakeClient()
    monkeypatch.setattr(migration_cli, "HistoryDispatcherClient", lambda *_args, **_kwargs: fake)
    args = migration_cli.argparse.Namespace(
        instances_dir=str(tmp_path),
        instance=CANONICAL_INSTANCE,
        dry_run=False,
        limit=0,
        format="json",
    )

    payload = migration_cli.run_migration(args, provider=StaticSecretProvider(b"m" * 32))

    assert payload["ok"] is True
    assert fake.requests[0][0] == "history.append"
    assert not any("migration" in path.name.casefold() for path in tmp_path.iterdir())


def test_migrate_to_dispatcher_requires_explicit_canonical_instance(tmp_path: Path, capsys) -> None:
    _store(tmp_path)

    result = codex_history_main(
        [
            "migrate-to-dispatcher",
            "--instances-dir",
            str(tmp_path),
            "--instance",
            "TBL",
            "--dry-run",
        ],
        provider=StaticSecretProvider(b"m" * 32),
    )

    assert result == 2
    assert "canonical instance TeeBotus_Logger" in capsys.readouterr().err


def test_migrate_to_dispatcher_replay_is_idempotent(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.write_codex_history_outbox(INSTANCE_STATE_ACCOUNT_ID, [_row()])
    fake = FakeClient()
    first = migrate_codex_history_to_dispatcher(store, fake)
    fake.deduplicated = True
    second = migrate_codex_history_to_dispatcher(store, fake)

    assert first["imported"] == 1
    assert first["deduplicated"] == 0
    assert second["imported"] == 0
    assert second["deduplicated"] == 1
    assert first["source_digest"] == second["source_digest"]


def test_migrate_to_dispatcher_json_report_contains_source_digest(tmp_path: Path, capsys) -> None:
    _store(tmp_path)

    result = codex_history_main(
        [
            "migrate-to-dispatcher",
            "--instances-dir",
            str(tmp_path),
            "--instance",
            CANONICAL_INSTANCE,
            "--dry-run",
            "--format",
            "json",
        ],
        provider=StaticSecretProvider(b"m" * 32),
    )

    payload = json.loads(capsys.readouterr().out)
    assert result == 0
    assert set(payload) >= {"ok", "total", "imported", "deduplicated", "failures", "source_digest"}
    assert len(payload["source_digest"]) == 64
