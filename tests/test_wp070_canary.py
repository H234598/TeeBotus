from __future__ import annotations

import asyncio
import copy
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

import TeeBotus.admin.wp070_canary as wp070
import TeeBotus.runtime.proactive_backends as proactive_backends
from TeeBotus.admin.__main__ import main as admin_main
from TeeBotus.history_dispatcher_bridge import HistoryDispatcherClient
from TeeBotus.runtime.accounts import (
    INSTANCE_STATE_ACCOUNT_ID,
    AccountStore,
    StaticSecretProvider,
)


CANARY_ID = "sha256:" + "1" * 64
NOW = datetime(2026, 8, 4, 8, 0, tzinfo=timezone.utc)
ACCOUNT_A = "a" * 128
ACCOUNT_B = "b" * 128


def _recipient_hash(account_id: str) -> str:
    return "sha256:" + hashlib.sha256(account_id.encode()).hexdigest()


def _route(
    account_id: str = ACCOUNT_A,
    *,
    chat_id: str = "998877",
    sender: object | None = None,
) -> Any:
    return wp070.CanaryRoute(
        account_id=account_id,
        route={
            "channel": "telegram",
            "chat_type": "private",
            "chat_id": chat_id,
            "adapter_slot": 1,
            "route_source_instance": "TeeBotus_Logger",
        },
        sender_credential_identity="hmac-sha256:" + "c" * 64,
        sender=sender,
    )


def _preview(
    routes: list[Any],
    *,
    recipient_id_hash: str = "",
    now: datetime = NOW,
) -> dict[str, Any]:
    return wp070.preview_wp070_canary(
        instance_name="TeeBotus_Logger",
        canary_id=CANARY_ID,
        recipient_id_hash=recipient_id_hash,
        provider=StaticSecretProvider(b"k" * 32),
        route_loader=lambda _include_sender: list(routes),
        now=now,
        nonce_factory=lambda _size: b"n" * 32,
    )


def test_admin_entrypoint_registers_wp070_canary(capsys) -> None:
    with pytest.raises(SystemExit) as exc_info:
        admin_main(["wp070-canary", "--help"])

    assert exc_info.value.code == 0
    assert "preview" in capsys.readouterr().out


def test_wp070_preview_selects_only_eligible_route_without_side_effects(tmp_path: Path) -> None:
    calls: list[bool] = []
    before = list(tmp_path.rglob("*"))

    preview = wp070.preview_wp070_canary(
        instance_name="TeeBotus_Logger",
        canary_id=CANARY_ID,
        recipient_id_hash="",
        provider=StaticSecretProvider(b"k" * 32),
        route_loader=lambda include_sender: calls.append(include_sender) or [_route()],
        now=NOW,
        nonce_factory=lambda _size: b"n" * 32,
    )

    receipt = preview["receipt"]
    assert set(preview) == {
        "schema_version",
        "suite",
        "authorization_receipt_hash",
        "receipt",
        "signature",
    }
    assert set(receipt) == {
        "schema_version",
        "suite",
        "authorization",
        "instance",
        "provider_id",
        "target",
        "canary_id",
        "recipient_id_hash",
        "route_fingerprint",
        "issued_at",
        "expires_at",
        "nonce_hash",
    }
    assert receipt["recipient_id_hash"] == _recipient_hash(ACCOUNT_A)
    assert receipt["expires_at"] == "2026-08-04T08:05:00Z"
    assert calls == [False]
    assert list(tmp_path.rglob("*")) == before
    rendered = json.dumps(preview, sort_keys=True)
    for forbidden in (
        ACCOUNT_A,
        "998877",
        "telegram:user:",
        "bot_token",
        "secret",
        "/home/",
        "adapter_slot",
        "route_source_instance",
    ):
        assert forbidden not in rendered


@pytest.mark.parametrize("case", ["zero", "multiple"])
def test_wp070_preview_fails_closed_for_zero_or_multiple_routes(case: str) -> None:
    routes = [] if case == "zero" else [_route(), _route(ACCOUNT_B, chat_id="112233")]
    with pytest.raises(wp070.WP070CanaryError, match="route selection failed"):
        _preview(routes)


def test_wp070_preview_explicit_hash_selects_one_route() -> None:
    preview = _preview(
        [_route(), _route(ACCOUNT_B, chat_id="112233")],
        recipient_id_hash=_recipient_hash(ACCOUNT_B),
    )

    assert preview["receipt"]["recipient_id_hash"] == _recipient_hash(ACCOUNT_B)


class FakeCanaryBridge:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.claim_count = 0

    async def provider_v2_spool_is_empty(self) -> bool:
        self.calls.append(("spool-gate", {}))
        return True

    async def heartbeat_provider_v2(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("heartbeat", dict(kwargs)))
        return {"ok": True}

    async def claim_provider_v2(self, worker_id: str, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append(("claim", {"worker_id": worker_id, **kwargs}))
        self.claim_count += 1
        if self.claim_count == 2:
            return []
        canary = dict(kwargs["canary"])
        return [{
            "target_delivery_id": "delivery-" + "d" * 64,
            "route_plan_id": "route_1",
            "event_id": "sha256:f3e5720d26218cb5ee77036cbb343519e3bbd7c556c1871129ee968a8f4aed2b",
            "target_id": "telegram",
            "provider_id": "teebotus",
            "provider_schema_version": 1,
            "binding": {
                "schema_version": 1,
                "provider": "teebotus",
                "bridge_capability": "history-dispatcher-telegram-v2",
            },
            "attempt_no": 1,
            "worker_id": worker_id,
            "capability_version": "history-dispatcher-telegram-v2",
            "claim_token": "token_" + "a" * 40,
            "claim_expires_at": "2026-08-04T08:02:00Z",
            "payload": {
                "text": "WP070 authorized Telegram canary.",
                "project_id": "sha256:14b3611b89e7ebcf11e0131b6bcdb24c6ef27faa57f9d23f3c8338259fa4c0cd",
            },
            "successful_recipient_refs": [],
            "open_recipient_refs": [],
            "canary": canary,
        }]

    async def register_provider_v2_recipients(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("register", dict(kwargs)))
        return {
            "ok": True,
            "recipients": [{"recipient_ref": kwargs["recipient_refs"][0], "state": "pending"}],
        }

    async def renew_provider_v2_claim(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("renew", dict(kwargs)))
        return {"ok": True}

    async def record_provider_v2_recipients(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("record", dict(kwargs)))
        return {
            "ok": True,
            "recipients": [{
                "recipient_ref": kwargs["outcomes"][0]["recipient_ref"],
                "state": kwargs["outcomes"][0]["status"],
            }],
        }

    async def complete_provider_v2_claim(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("complete", dict(kwargs)))
        return {"ok": True, "state": kwargs["outcome"]}


def test_wp070_apply_verifies_receipt_then_emits_exact_hash_only_evidence(tmp_path: Path) -> None:
    preview = _preview([_route()])
    bridge = FakeCanaryBridge()
    factories: list[str] = []
    sender_calls: list[str] = []
    before = list(tmp_path.rglob("*"))

    async def send(_claim: Mapping[str, Any], recipient_id_hash: str) -> str:
        sender_calls.append(recipient_id_hash)
        return "telegram-message-7788"

    evidence = asyncio.run(
        wp070.apply_wp070_canary(
            instance_name="TeeBotus_Logger",
            authorization=preview,
            provider=StaticSecretProvider(b"k" * 32),
            route_loader=lambda _include_sender: [_route(sender=lambda *_args: None)],
            bridge_factory=lambda: factories.append("bridge") or bridge,
            send_factory=lambda _route: send,
            now=NOW + timedelta(minutes=1),
            request_id_factory=lambda phase, target, attempt: f"canary-{phase}-{target}-{attempt}",
        )
    )

    assert set(evidence) == {
        "schema_version",
        "suite",
        "target",
        "ok",
        "canary_id",
        "unapproved_deliveries",
        "authorization",
        "authorization_receipt_hash",
        "provider_id",
        "provider_call",
        "delivery_state",
        "event_id",
        "target_delivery_id",
        "recipient_id_hash",
        "external_message_ref_hash",
    }
    assert evidence["ok"] is True
    assert evidence["delivery_state"] == "delivered"
    assert evidence["authorization_receipt_hash"] == preview["authorization_receipt_hash"]
    assert sender_calls == [_recipient_hash(ACCOUNT_A)]
    assert factories == ["bridge"]
    assert list(tmp_path.rglob("*")) == before
    rendered = json.dumps(evidence, sort_keys=True)
    assert ACCOUNT_A not in rendered
    assert "998877" not in rendered
    assert "telegram-message-7788" not in rendered


@pytest.mark.parametrize("case", ["tamper", "expired", "future", "wrong-instance"])
def test_wp070_apply_rejects_invalid_authorization_before_claim(case: str) -> None:
    preview_now = NOW + timedelta(minutes=1) if case == "future" else NOW
    authorization = _preview([_route()], now=preview_now)
    apply_now = NOW + timedelta(minutes=6) if case == "expired" else NOW
    instance_name = "Other_Instance" if case == "wrong-instance" else "TeeBotus_Logger"
    if case == "tamper":
        authorization = copy.deepcopy(authorization)
        authorization["receipt"]["recipient_id_hash"] = "sha256:" + "9" * 64
    factories: list[str] = []

    with pytest.raises(wp070.WP070CanaryError):
        asyncio.run(
            wp070.apply_wp070_canary(
                instance_name=instance_name,
                authorization=authorization,
                provider=StaticSecretProvider(b"k" * 32),
                route_loader=lambda _include_sender: [_route(sender=lambda *_args: None)],
                bridge_factory=lambda: factories.append("bridge"),
                send_factory=lambda _route: None,
                now=apply_now,
            )
        )

    assert factories == []


@pytest.mark.parametrize("case", ["route", "auth-or-sender"])
def test_wp070_apply_rejects_route_auth_or_sender_change_before_claim(case: str) -> None:
    routes = [_route(chat_id="changed", sender=lambda *_args: None)] if case == "route" else []
    authorization = _preview([_route()])
    factories: list[str] = []

    with pytest.raises(wp070.WP070CanaryError):
        asyncio.run(
            wp070.apply_wp070_canary(
                instance_name="TeeBotus_Logger",
                authorization=authorization,
                provider=StaticSecretProvider(b"k" * 32),
                route_loader=lambda _include_sender: routes,
                bridge_factory=lambda: factories.append("bridge"),
                send_factory=lambda _route: None,
                now=NOW + timedelta(minutes=1),
            )
        )

    assert factories == []


def _runtime_store(tmp_path: Path) -> tuple[Path, AccountStore, StaticSecretProvider]:
    instances_dir = tmp_path / "instances"
    instance_dir = instances_dir / "TeeBotus_Logger"
    instance_dir.mkdir(parents=True)
    (instance_dir / "Bot_Verhalten.md").write_text("# Logger\n", encoding="utf-8")
    provider = StaticSecretProvider(b"k" * 32)
    store = AccountStore(
        instance_dir / "data" / "accounts",
        "TeeBotus_Logger",
        provider,
        memory_backend_enabled=False,
    )
    return instances_dir, store, provider


def test_wp070_stores_use_configured_memory_backend(tmp_path: Path) -> None:
    instances_dir, store, provider = _runtime_store(tmp_path)

    assert store.memory_backend_enabled is False
    assert wp070._instance_store(
        instances_dir,
        "TeeBotus_Logger",
        provider,
    ).memory_backend_enabled is True


def _add_status_route(
    store: AccountStore,
    identity: str,
    *,
    chat_id: str,
    chat_type: str = "private",
    adapter_slot: int = 1,
    authorized: bool = True,
    opted_out: bool = False,
) -> str:
    account_id = store.resolve_or_create_account(identity, display_label="Canary")
    store.update_identity_route(
        identity,
        channel="telegram",
        chat_id=chat_id,
        chat_type=chat_type,
        adapter_slot=adapter_slot,
    )
    store.write_status_auth_state(
        account_id,
        {
            "schema_version": 1,
            "authorized": authorized,
            "admin_opt_out": opted_out,
        },
    )
    return account_id


def test_runtime_route_loader_filters_auth_privacy_opt_out_and_sender_slot(tmp_path: Path) -> None:
    instances_dir, store, provider = _runtime_store(tmp_path)
    expected = _add_status_route(store, "telegram:user:1", chat_id="101")
    _add_status_route(store, "telegram:user:2", chat_id="202", authorized=False)
    _add_status_route(store, "telegram:user:3", chat_id="303", opted_out=True)
    _add_status_route(store, "telegram:user:4", chat_id="404", chat_type="group")
    _add_status_route(store, "telegram:user:5", chat_id="505", adapter_slot=2)
    env = {
        "TEEBOTUS_INSTANCES_DIR": str(instances_dir),
        "TEEBOTUS_LOGGER_TELEGRAM_TOKEN": "configured-slot-one",
    }

    preview_routes = wp070.load_eligible_canary_routes(
        instances_dir=instances_dir,
        instance_name="TeeBotus_Logger",
        provider=provider,
        env=env,
        include_sender=False,
    )
    apply_routes = wp070.load_eligible_canary_routes(
        instances_dir=instances_dir,
        instance_name="  TeeBotus_Logger  ",
        provider=provider,
        env=env,
        include_sender=True,
    )

    assert [route.account_id for route in preview_routes] == [expected]
    assert [route.account_id for route in apply_routes] == [expected]
    assert callable(apply_routes[0].sender)
    assert apply_routes[0].route["route_source_instance"] == "TeeBotus_Logger"


def test_runtime_route_loader_reads_authorization_from_sql_backend(
    tmp_path: Path,
    monkeypatch,
) -> None:
    instances_dir, mapping_store, provider = _runtime_store(tmp_path)
    account_id = mapping_store.resolve_or_create_account(
        "telegram:user:sql",
        display_label="Canary",
    )
    mapping_store.update_identity_route(
        "telegram:user:sql",
        channel="telegram",
        chat_id="909",
        chat_type="private",
        adapter_slot=1,
    )
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", "sqlite")
    monkeypatch.setenv(
        "TEEBOTUS_ACCOUNT_MEMORY_SQLITE_PATH",
        str(tmp_path / "account-memory.sqlite3"),
    )
    monkeypatch.setenv(
        "TEEBOTUS_ACCOUNT_MEMORY_SQLITE_FALLBACK_PATH",
        str(tmp_path / "account-memory.backup.sqlite3"),
    )
    runtime_store = AccountStore(
        instances_dir / "TeeBotus_Logger" / "data" / "accounts",
        "TeeBotus_Logger",
        provider,
    )
    runtime_store.write_status_auth_state(
        account_id,
        {
            "schema_version": 1,
            "authorized": True,
            "admin_opt_out": False,
            "updated_at": "2026-08-04T08:00:00+00:00",
        },
    )
    mapping_store.write_status_auth_state(
        account_id,
        {
            "schema_version": 1,
            "authorized": False,
            "admin_opt_out": False,
            "updated_at": "2026-08-03T08:00:00+00:00",
        },
    )

    routes = wp070.load_eligible_canary_routes(
        instances_dir=instances_dir,
        instance_name="TeeBotus_Logger",
        provider=provider,
        env={
            "TEEBOTUS_INSTANCES_DIR": str(instances_dir),
            "TEEBOTUS_LOGGER_TELEGRAM_TOKEN": "configured-slot-one",
        },
        include_sender=False,
    )

    assert runtime_store.account_memory_backend is not None
    assert [route.account_id for route in routes] == [account_id]


def test_wp070_apply_rejects_same_slot_telegram_token_rotation_before_bridge(
    tmp_path: Path,
) -> None:
    instances_dir, store, provider = _runtime_store(tmp_path)
    account_id = _add_status_route(store, "telegram:user:6", chat_id="606")
    preview_env = {
        "TEEBOTUS_INSTANCES_DIR": str(instances_dir),
        "TEEBOTUS_LOGGER_TELEGRAM_TOKEN": "preview-slot-one",
    }
    apply_env = {
        "TEEBOTUS_INSTANCES_DIR": str(instances_dir),
        "TEEBOTUS_LOGGER_TELEGRAM_TOKEN": "rotated-slot-one",
    }
    authorization = wp070.preview_wp070_canary(
        instance_name="TeeBotus_Logger",
        canary_id=CANARY_ID,
        recipient_id_hash=_recipient_hash(account_id),
        provider=provider,
        route_loader=lambda include_sender: wp070.load_eligible_canary_routes(
            instances_dir=instances_dir,
            instance_name="TeeBotus_Logger",
            provider=provider,
            env=preview_env,
            include_sender=include_sender,
        ),
        now=NOW,
        nonce_factory=lambda _size: b"n" * 32,
    )
    bridge_factories: list[str] = []

    with pytest.raises(wp070.WP070CanaryError, match="authorization is invalid"):
        asyncio.run(
            wp070.apply_wp070_canary(
                instance_name="TeeBotus_Logger",
                authorization=authorization,
                provider=provider,
                route_loader=lambda include_sender: wp070.load_eligible_canary_routes(
                    instances_dir=instances_dir,
                    instance_name="TeeBotus_Logger",
                    provider=provider,
                    env=apply_env,
                    include_sender=include_sender,
                ),
                bridge_factory=lambda: bridge_factories.append("bridge")
                or FakeCanaryBridge(),
                send_factory=lambda _route: (
                    lambda _claim, _recipient: "telegram-message-7788"
                ),
                now=NOW + timedelta(minutes=1),
            )
        )

    assert bridge_factories == []


def test_wp070_preview_cli_loads_project_dotenv_without_live_calls(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    instances_dir, store, provider = _runtime_store(tmp_path)
    account_id = _add_status_route(store, "telegram:user:7", chat_id="707")
    (tmp_path / ".env").write_text(
        "TEEBOTUS_LOGGER_TELEGRAM_TOKEN=dotenv-slot-one\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("TEEBOTUS_LOGGER_TELEGRAM_TOKEN", raising=False)

    result = wp070.main(
        [
            "preview",
            "--instances-dir",
            str(instances_dir),
            "--instance",
            "TeeBotus_Logger",
            "--canary-id",
            CANARY_ID,
            "--recipient-id-hash",
            _recipient_hash(account_id),
            "--format",
            "json",
        ],
        provider=provider,
    )

    assert result == 0
    output = capsys.readouterr()
    preview = json.loads(output.out)
    assert preview["receipt"]["recipient_id_hash"] == _recipient_hash(account_id)
    assert output.err == ""


def _preview_cli_args(instances_dir: Path, account_id: str, output: Path) -> list[str]:
    return [
        "preview",
        "--instances-dir",
        str(instances_dir),
        "--instance",
        "TeeBotus_Logger",
        "--canary-id",
        CANARY_ID,
        "--recipient-id-hash",
        _recipient_hash(account_id),
        "--output",
        str(output),
    ]


def test_wp070_preview_output_is_owner_only_under_default_umask(
    tmp_path: Path,
    capsys,
) -> None:
    instances_dir, store, provider = _runtime_store(tmp_path)
    account_id = _add_status_route(store, "telegram:user:8", chat_id="808")
    (tmp_path / ".env").write_text(
        "TEEBOTUS_LOGGER_TELEGRAM_TOKEN=dotenv-slot-one\n",
        encoding="utf-8",
    )
    output_path = tmp_path / "authorization.json"
    previous_umask = os.umask(0o022)
    try:
        result = wp070.main(
            _preview_cli_args(instances_dir, account_id, output_path),
            provider=provider,
        )
    finally:
        os.umask(previous_umask)

    assert result == 0
    assert capsys.readouterr().out == ""
    metadata = output_path.stat()
    assert metadata.st_mode & 0o777 == 0o600
    assert metadata.st_nlink == 1
    assert json.loads(output_path.read_text(encoding="utf-8"))["suite"] == "wp070-canary"


def _wp070_output_temps(path: Path) -> list[Path]:
    return list(path.parent.glob(f".{path.name}.*.tmp"))


def test_owner_only_json_serialization_failure_preserves_existing_output(
    tmp_path: Path,
) -> None:
    output_path = tmp_path / "authorization.json"
    output_path.write_text("old authorization\n", encoding="utf-8")
    output_path.chmod(0o600)

    with pytest.raises(wp070.WP070CanaryError, match="output path is unsafe"):
        wp070.write_owner_only_json(output_path, {"invalid": object()})

    assert output_path.read_text(encoding="utf-8") == "old authorization\n"
    assert _wp070_output_temps(output_path) == []


@pytest.mark.parametrize("failure", ["write", "fsync", "replace"])
def test_owner_only_json_failure_before_commit_preserves_existing_output(
    tmp_path: Path,
    monkeypatch,
    failure: str,
) -> None:
    output_path = tmp_path / "evidence.json"
    output_path.write_text("old evidence\n", encoding="utf-8")
    output_path.chmod(0o600)
    real_write = wp070.os.write
    write_calls = 0

    def fail(*_args: Any, **_kwargs: Any) -> None:
        nonlocal write_calls
        if failure == "write" and write_calls == 0:
            write_calls += 1
            descriptor, data = _args
            real_write(descriptor, data[: max(1, len(data) // 2)])
        raise OSError(f"injected {failure} failure")

    monkeypatch.setattr(wp070.os, failure, fail)

    with pytest.raises(wp070.WP070CanaryError, match="output path is unsafe"):
        wp070.write_owner_only_json(output_path, {"ok": True})

    assert output_path.read_text(encoding="utf-8") == "old evidence\n"
    assert _wp070_output_temps(output_path) == []


def test_owner_only_json_retries_short_writes_and_fsyncs_file_and_directory(
    tmp_path: Path,
    monkeypatch,
) -> None:
    output_path = tmp_path / "evidence.json"
    output_path.write_text("old evidence\n", encoding="utf-8")
    output_path.chmod(0o600)
    real_write = wp070.os.write
    real_fsync = wp070.os.fsync
    write_calls = 0
    fsync_calls = 0

    def short_first_write(descriptor: int, data: bytes) -> int:
        nonlocal write_calls
        write_calls += 1
        if write_calls == 1:
            return real_write(descriptor, data[: max(1, len(data) // 2)])
        return real_write(descriptor, data)

    def record_fsync(descriptor: int) -> None:
        nonlocal fsync_calls
        fsync_calls += 1
        real_fsync(descriptor)

    monkeypatch.setattr(wp070.os, "write", short_first_write)
    monkeypatch.setattr(wp070.os, "fsync", record_fsync)

    wp070.write_owner_only_json(output_path, {"ok": True})

    assert json.loads(output_path.read_text(encoding="utf-8")) == {"ok": True}
    assert write_calls >= 2
    assert fsync_calls == 2
    assert output_path.stat().st_mode & 0o777 == 0o600
    assert output_path.stat().st_nlink == 1
    assert _wp070_output_temps(output_path) == []


@pytest.mark.parametrize("attacker_mode", [0o600, 0o644])
def test_owner_only_json_rejects_temp_path_substitution_and_restores_existing_output(
    tmp_path: Path,
    monkeypatch,
    attacker_mode: int,
) -> None:
    output_path = tmp_path / "evidence.json"
    output_path.write_text("old evidence\n", encoding="utf-8")
    output_path.chmod(0o600)
    real_replace = wp070.os.replace
    replace_calls = 0

    def substitute_temp_before_replace(
        source: str,
        target: str,
        *,
        src_dir_fd: int,
        dst_dir_fd: int,
    ) -> None:
        nonlocal replace_calls
        replace_calls += 1
        if replace_calls == 1:
            os.unlink(source, dir_fd=src_dir_fd)
            attacker = os.open(
                source,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                attacker_mode,
                dir_fd=src_dir_fd,
            )
            try:
                os.fchmod(attacker, attacker_mode)
                os.write(attacker, b'{"attacker": true}\n')
            finally:
                os.close(attacker)
        real_replace(
            source,
            target,
            src_dir_fd=src_dir_fd,
            dst_dir_fd=dst_dir_fd,
        )

    monkeypatch.setattr(wp070.os, "replace", substitute_temp_before_replace)

    with pytest.raises(wp070.WP070CanaryError, match="output path is unsafe"):
        wp070.write_owner_only_json(output_path, {"ok": True})

    assert output_path.read_text(encoding="utf-8") == "old evidence\n"
    assert output_path.stat().st_mode & 0o777 == 0o600
    assert output_path.stat().st_nlink == 1
    assert _wp070_output_temps(output_path) == []


def test_owner_only_json_rejects_group_writable_parent(tmp_path: Path) -> None:
    output_dir = tmp_path / "shared"
    output_dir.mkdir(mode=0o770)
    output_dir.chmod(0o770)
    output_path = output_dir / "evidence.json"

    with pytest.raises(wp070.WP070CanaryError, match="output path is unsafe"):
        wp070.write_owner_only_json(output_path, {"ok": True})

    assert not output_path.exists()
    assert _wp070_output_temps(output_path) == []


def test_owner_only_json_rejects_private_parent_below_writable_nonsticky_ancestor(
    tmp_path: Path,
) -> None:
    writable_ancestor = tmp_path / "shared"
    writable_ancestor.mkdir(mode=0o777)
    writable_ancestor.chmod(0o777)
    private_parent = writable_ancestor / "private"
    private_parent.mkdir(mode=0o700)
    output_path = private_parent / "evidence.json"
    output_path.write_text("old evidence\n", encoding="utf-8")
    output_path.chmod(0o600)

    with pytest.raises(wp070.WP070CanaryError, match="output path is unsafe"):
        wp070.write_owner_only_json(output_path, {"ok": True})

    assert output_path.read_text(encoding="utf-8") == "old evidence\n"
    assert output_path.stat().st_mode & 0o777 == 0o600
    assert _wp070_output_temps(output_path) == []


def test_owner_only_json_allows_private_chain_below_root_owned_sticky_tmp(
    tmp_path: Path,
) -> None:
    tmp_metadata = Path("/tmp").stat()
    if tmp_metadata.st_uid != 0 or not tmp_metadata.st_mode & stat.S_ISVTX:
        pytest.skip("/tmp is not a root-owned sticky directory")
    private_parent = tmp_path / "private"
    private_parent.mkdir(mode=0o700)
    output_path = private_parent / "evidence.json"

    wp070.write_owner_only_json(output_path, {"ok": True})

    assert json.loads(output_path.read_text(encoding="utf-8")) == {"ok": True}
    assert output_path.stat().st_mode & 0o777 == 0o600
    assert _wp070_output_temps(output_path) == []


def test_owner_only_json_rejects_fifo_without_blocking(tmp_path: Path) -> None:
    output_path = tmp_path / "evidence.fifo"
    os.mkfifo(output_path, mode=0o600)
    command = """
import sys
from TeeBotus.admin.wp070_canary import WP070CanaryError, write_owner_only_json

try:
    write_owner_only_json(sys.argv[1], {"ok": True})
except WP070CanaryError:
    raise SystemExit(0)
raise SystemExit(1)
"""

    result = subprocess.run(
        [sys.executable, "-c", command, str(output_path)],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=8,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert output_path.is_fifo()


def test_wp070_apply_rejects_untrusted_output_chain_before_bridge_creation(
    tmp_path: Path,
    capsys,
) -> None:
    instances_dir, store, provider = _runtime_store(tmp_path)
    account_id = _add_status_route(store, "telegram:user:preflight", chat_id="1111")
    (tmp_path / ".env").write_text(
        "TEEBOTUS_LOGGER_TELEGRAM_TOKEN=dotenv-slot-one\n",
        encoding="utf-8",
    )
    authorization_path = tmp_path / "authorization.json"
    assert wp070.main(
        _preview_cli_args(instances_dir, account_id, authorization_path),
        provider=provider,
    ) == 0
    assert capsys.readouterr().out == ""
    writable_ancestor = tmp_path / "shared-output"
    writable_ancestor.mkdir(mode=0o777)
    writable_ancestor.chmod(0o777)
    private_parent = writable_ancestor / "private"
    private_parent.mkdir(mode=0o700)
    evidence_path = private_parent / "evidence.json"
    evidence_path.write_text("old evidence\n", encoding="utf-8")
    evidence_path.chmod(0o600)
    bridge_calls = 0

    def forbidden_bridge() -> Any:
        nonlocal bridge_calls
        bridge_calls += 1
        raise AssertionError("bridge creation must follow output preflight")

    result = wp070.main(
        [
            "apply",
            "--instances-dir",
            str(instances_dir),
            "--instance",
            "TeeBotus_Logger",
            "--authorization-json",
            str(authorization_path),
            "--output",
            str(evidence_path),
        ],
        provider=provider,
        bridge_factory=forbidden_bridge,
    )

    assert result == 2
    assert bridge_calls == 0
    assert evidence_path.read_text(encoding="utf-8") == "old evidence\n"
    assert _wp070_output_temps(evidence_path) == []
    assert "wp070_canary_rejected" in capsys.readouterr().err


@pytest.mark.parametrize("unsafe_kind", ["symlink", "hardlink", "mode"])
def test_wp070_preview_output_rejects_unsafe_existing_file(
    tmp_path: Path,
    capsys,
    unsafe_kind: str,
) -> None:
    instances_dir, store, provider = _runtime_store(tmp_path)
    account_id = _add_status_route(store, "telegram:user:9", chat_id="909")
    (tmp_path / ".env").write_text(
        "TEEBOTUS_LOGGER_TELEGRAM_TOKEN=dotenv-slot-one\n",
        encoding="utf-8",
    )
    output_path = tmp_path / "authorization.json"
    target = tmp_path / "existing.json"
    target.write_text("unchanged", encoding="utf-8")
    target.chmod(0o600)
    if unsafe_kind == "symlink":
        output_path.symlink_to(target)
    elif unsafe_kind == "hardlink":
        os.link(target, output_path)
    else:
        output_path.write_text("unchanged", encoding="utf-8")
        output_path.chmod(0o644)

    result = wp070.main(
        _preview_cli_args(instances_dir, account_id, output_path),
        provider=provider,
    )

    assert result == 2
    assert target.read_text(encoding="utf-8") == "unchanged"
    if unsafe_kind == "mode":
        assert output_path.read_text(encoding="utf-8") == "unchanged"
    assert "wp070_canary_rejected" in capsys.readouterr().err


def test_wp070_apply_cli_uses_production_wiring_without_normal_outbox_writes(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    instances_dir, store, provider = _runtime_store(tmp_path)
    account_id = _add_status_route(store, "telegram:user:10", chat_id="1010")
    (tmp_path / ".env").write_text(
        "TEEBOTUS_LOGGER_TELEGRAM_TOKEN=dotenv-slot-one\n",
        encoding="utf-8",
    )
    authorization_path = tmp_path / "authorization.json"
    evidence_path = tmp_path / "evidence.json"
    assert wp070.main(
        _preview_cli_args(instances_dir, account_id, authorization_path),
        provider=provider,
    ) == 0
    assert capsys.readouterr().out == ""

    dispatcher_calls: list[str] = []
    claim_count = 0

    async def fake_dispatcher_request(
        _client: HistoryDispatcherClient,
        operation: str,
        body: Mapping[str, Any] | None = None,
        *,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        nonlocal claim_count
        del request_id
        payload = dict(body or {})
        dispatcher_calls.append(operation)
        if operation == "provider.v2.claim":
            claim_count += 1
            claims: list[dict[str, Any]] = []
            if claim_count == 1:
                claims = [{
                    "target_delivery_id": "delivery-" + "d" * 64,
                    "route_plan_id": "route_1",
                    "event_id": "sha256:f3e5720d26218cb5ee77036cbb343519e3bbd7c556c1871129ee968a8f4aed2b",
                    "target_id": "telegram",
                    "provider_id": "teebotus",
                    "provider_schema_version": 1,
                    "binding": {
                        "schema_version": 1,
                        "provider": "teebotus",
                        "bridge_capability": "history-dispatcher-telegram-v2",
                    },
                    "attempt_no": 1,
                    "worker_id": "teebotus:telegram",
                    "capability_version": "history-dispatcher-telegram-v2",
                    "claim_token": "token_" + "a" * 40,
                    "claim_expires_at": "2026-08-04T08:02:00Z",
                    "payload": {
                        "text": "WP070 authorized Telegram canary.",
                        "project_id": "sha256:14b3611b89e7ebcf11e0131b6bcdb24c6ef27faa57f9d23f3c8338259fa4c0cd",
                        "project_label": "History Dispatcher",
                        "history_kind": "task_completion",
                        "timestamp": "2026-08-04T08:00:00Z",
                        "source_ordinal": 1,
                    },
                    "successful_recipient_refs": [],
                    "open_recipient_refs": [],
                    "canary": payload["canary"],
                }]
            return {
                "ok": True,
                "data": {"ok": True, "schema_version": 2, "claims": claims},
            }
        if operation == "provider.v2.register_recipients":
            return {
                "ok": True,
                "data": {
                    "ok": True,
                    "recipients": [{
                        "recipient_ref": payload["recipient_refs"][0],
                        "state": "pending",
                    }],
                },
            }
        if operation == "provider.v2.record_recipients":
            return {
                "ok": True,
                "data": {
                    "ok": True,
                    "recipients": [{
                        "recipient_ref": payload["outcomes"][0]["recipient_ref"],
                        "state": "delivered",
                    }],
                },
            }
        if operation == "provider.v2.complete":
            return {"ok": True, "data": {"ok": True, "state": "delivered"}}
        return {"ok": True, "data": {"ok": True}}

    telegram_calls: list[list[Any]] = []

    def fake_telegram_send(_api: Any, actions: list[Any]) -> list[int]:
        telegram_calls.append(actions)
        return [7788]

    outbox_writes: list[str] = []

    def forbid_outbox_write(_store: AccountStore, *_args: Any, **_kwargs: Any) -> None:
        outbox_writes.append("write")
        raise AssertionError("normal outbox write is forbidden")

    monkeypatch.setattr(HistoryDispatcherClient, "request_async", fake_dispatcher_request)
    monkeypatch.setattr(proactive_backends, "send_telegram_actions", fake_telegram_send)
    monkeypatch.setattr(AccountStore, "write_codex_history_outbox", forbid_outbox_write)
    monkeypatch.setattr(
        AccountStore,
        "write_codex_history_dispatch_results",
        forbid_outbox_write,
    )
    monkeypatch.setattr(AccountStore, "write_status_outbox", forbid_outbox_write)
    monkeypatch.setattr(AccountStore, "write_status_dispatch_results", forbid_outbox_write)

    result = wp070.main(
        [
            "apply",
            "--instances-dir",
            str(instances_dir),
            "--instance",
            "TeeBotus_Logger",
            "--authorization-json",
            str(authorization_path),
            "--output",
            str(evidence_path),
        ],
        provider=provider,
    )

    assert result == 0
    assert capsys.readouterr().out == ""
    assert len(telegram_calls) == 1
    assert len(telegram_calls[0]) == 1
    assert dispatcher_calls == [
        "provider.v2.heartbeat",
        "provider.v2.claim",
        "provider.v2.register_recipients",
        "provider.v2.renew",
        "provider.v2.record_recipients",
        "provider.v2.complete",
        "provider.v2.claim",
    ]
    assert outbox_writes == []
    assert store.read_codex_history_outbox(INSTANCE_STATE_ACCOUNT_ID) == []
    assert store.read_codex_history_dispatch_results(INSTANCE_STATE_ACCOUNT_ID) == []
    assert store.read_status_outbox(account_id) == []
    assert store.read_status_dispatch_results(account_id) == []
    assert evidence_path.stat().st_mode & 0o777 == 0o600
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert evidence["ok"] is True
    assert evidence["external_message_ref_hash"] == (
        "sha256:" + hashlib.sha256(b"7788").hexdigest()
    )


def test_authorization_file_requires_owner_only_regular_file(tmp_path: Path) -> None:
    authorization = _preview([_route()])
    path = tmp_path / "authorization.json"
    path.write_text(json.dumps(authorization), encoding="utf-8")
    path.chmod(0o600)

    assert wp070.read_authorization_json(str(path)) == authorization

    path.chmod(0o640)
    with pytest.raises(wp070.WP070CanaryError, match="authorization input is unsafe"):
        wp070.read_authorization_json(str(path))
    path.chmod(0o600)
    link = tmp_path / "authorization-link.json"
    link.symlink_to(path)
    with pytest.raises(wp070.WP070CanaryError, match="authorization input is unsafe"):
        wp070.read_authorization_json(str(link))


def test_authorization_json_accepts_stdin_without_argv_payload() -> None:
    authorization = _preview([_route()])
    stream = io.StringIO(json.dumps(authorization))

    assert wp070.read_authorization_json("-", stdin=stream) == authorization
