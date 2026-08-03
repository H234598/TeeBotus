from __future__ import annotations

import asyncio
import copy
import hashlib
import io
import json
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

import TeeBotus.admin.wp070_canary as wp070
from TeeBotus.admin.__main__ import main as admin_main
from TeeBotus.runtime.accounts import AccountStore, StaticSecretProvider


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
    )
    return instances_dir, store, provider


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
        instance_name="TeeBotus_Logger",
        provider=provider,
        env=env,
        include_sender=True,
    )

    assert [route.account_id for route in preview_routes] == [expected]
    assert [route.account_id for route in apply_routes] == [expected]
    assert callable(apply_routes[0].sender)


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
