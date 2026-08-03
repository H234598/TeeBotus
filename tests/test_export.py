from __future__ import annotations

import builtins
import json
import sys
import types

import pytest

from TeeBotus.core.export import ExportError, export_account_data, export_account_data_from_store
from TeeBotus.runtime.accounts import AccountStore, StaticSecretProvider, telegram_identity_key

ACCOUNT_ID = "c" * 128


def make_account_dir(tmp_path):
    account_dir = tmp_path / ACCOUNT_ID
    account_dir.mkdir()
    (account_dir / "Account_Profile.json").write_text(json.dumps({"account_id": ACCOUNT_ID, "secret_verifier": "do-not-export"}), encoding="utf-8")
    (account_dir / "User_Memory_Index.json").write_text(json.dumps({"topic": "tea"}), encoding="utf-8")
    (account_dir / "User_Memory_Entries.jsonl").write_text('{"entry":"hello"}\n', encoding="utf-8")
    (account_dir / "Agent_State.json").write_text(json.dumps({"proactive": {"enabled": True}}), encoding="utf-8")
    (account_dir / "Proactive_Outbox.jsonl").write_text('{"message_text":"hello later"}\n', encoding="utf-8")
    (account_dir / "User_Habbits_and_behave.md").write_text("manual note", encoding="utf-8")
    return account_dir


def test_json_export_redacts_secret_verifier(tmp_path):
    account_dir = make_account_dir(tmp_path)
    result = export_account_data(ACCOUNT_ID, account_dir, "json")

    payload = json.loads(result.data.decode("utf-8"))
    assert payload["files"]["Account_Profile.json"]["secret_verifier"] == "<REDACTED>"
    assert b"do-not-export" not in result.data


def test_export_explains_semantic_index_cache(tmp_path):
    account_dir = make_account_dir(tmp_path)
    json_result = export_account_data(ACCOUNT_ID, account_dir, "json")
    md_result = export_account_data(ACCOUNT_ID, account_dir, "md")
    csv_result = export_account_data(ACCOUNT_ID, account_dir, "csv")

    payload = json.loads(json_result.data.decode("utf-8"))
    note = payload["export_notes"]["semantic_memory_index"]

    assert note["truth_store"] == "AccountStore"
    assert "not Qdrant vectors" in note["exported_truth"]
    assert "schema, schema_version" in note["qdrant_payload"]
    assert "derived account_scope" in note["qdrant_payload"]
    assert "must not be stored in Qdrant" in note["plaintext_policy"]
    assert "memory-rebuild" in note["rebuild_command"]
    assert "Bot_Verhalten.md" in note["rebuild_config"]
    assert b"semantic_memory_index" in md_result.data
    assert b"semantic_memory_index.qdrant_payload" in csv_result.data


def test_markdown_and_csv_exports(tmp_path):
    account_dir = make_account_dir(tmp_path)
    md = export_account_data(ACCOUNT_ID, account_dir, "md")
    csv = export_account_data(ACCOUNT_ID, account_dir, "cls")

    assert md.content_type == "text/markdown"
    assert b"manual note" not in md.data
    assert b"User_Habbits_and_behave" not in md.data
    assert csv.filename.endswith(".cls")
    assert b"User_Memory_Index.json" in csv.data


def test_pdf_degrades_to_markdown_without_engine(monkeypatch, tmp_path):
    original_import = builtins.__import__

    def import_without_weasyprint(name, *args, **kwargs):
        if name == "weasyprint":
            raise ImportError("blocked for test")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_without_weasyprint)
    account_dir = make_account_dir(tmp_path)
    result = export_account_data(ACCOUNT_ID, account_dir, "pdf")

    assert result.degraded is True
    assert result.filename.endswith(".md")
    assert b"TeeBotus Account Export" in result.data


def test_pdf_uses_weasyprint_when_available(monkeypatch, tmp_path):
    account_dir = make_account_dir(tmp_path)
    captured = {}

    class FakeHTML:
        def __init__(self, *, string):
            captured["html"] = string

        def write_pdf(self):
            return b"%PDF-1.7\nfake\n"

    monkeypatch.setitem(sys.modules, "weasyprint", types.SimpleNamespace(HTML=FakeHTML))

    result = export_account_data(ACCOUNT_ID, account_dir, "pdf")

    assert result.degraded is False
    assert result.filename.endswith(".pdf")
    assert result.content_type == "application/pdf"
    assert result.data.startswith(b"%PDF")
    assert "secret_verifier" in captured["html"]
    assert "do-not-export" not in captured["html"]


def test_pdf_falls_back_when_weasyprint_render_fails(monkeypatch, tmp_path):
    account_dir = make_account_dir(tmp_path)

    class BrokenHTML:
        def __init__(self, *, string):
            pass

        def write_pdf(self):
            raise RuntimeError("render failed")

    monkeypatch.setitem(sys.modules, "weasyprint", types.SimpleNamespace(HTML=BrokenHTML))

    result = export_account_data(ACCOUNT_ID, account_dir, "pdf")

    assert result.degraded is True
    assert result.filename.endswith(".md")
    assert result.content_type == "text/markdown"


def test_export_from_store_decrypts_structured_memory(tmp_path, monkeypatch):
    monkeypatch.delenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", raising=False)
    monkeypatch.delenv("TEEBOTUS_ACCOUNT_MEMORY_SQLITE_PATH", raising=False)
    monkeypatch.delenv("TEEBOTUS_ACCOUNT_MEMORY_SQLITE_FALLBACK_PATH", raising=False)
    store = AccountStore(tmp_path / "accounts", "Bot", StaticSecretProvider(b"f" * 32))
    account_id = store.resolve_or_create_account(telegram_identity_key(1))
    store.write_memory_index(account_id, {"topic": "encrypted tea"})
    store.write_memory_entries(account_id, [{"entry": "encrypted hello"}])
    (store.account_dir(account_id) / "User_Habbits_and_behave.md").write_text("manual note", encoding="utf-8")

    raw = (store.account_dir(account_id) / "User_Memory_Index.json").read_text(encoding="utf-8")
    assert "encrypted tea" not in raw
    result = export_account_data_from_store(store, account_id, "json")
    payload = json.loads(result.data.decode("utf-8"))
    assert payload["files"]["User_Memory_Index.json"]["topic"] == "encrypted tea"
    assert payload["files"]["User_Memory_Entries.jsonl"] == [{"entry": "encrypted hello"}]
    assert payload["files"]["LLM_State.json"] == {}
    assert "OpenAI_State.json" not in payload["files"]
    assert payload["files"]["Agent_State.json"] == {}
    assert payload["files"]["Proactive_Outbox.jsonl"] == []
    assert payload["files"]["Proactive_Audit.jsonl"] == []
    assert payload["files"]["Proactive_Dispatch_Results.jsonl"] == []
    assert "User_Habbits_and_behave.md" not in payload["files"]


def test_feature_sections_cannot_replace_core_export_fields(tmp_path, monkeypatch):
    monkeypatch.delenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", raising=False)
    store = AccountStore(tmp_path / "accounts", "Bot", StaticSecretProvider(b"f" * 32))
    account_id = store.resolve_or_create_account(telegram_identity_key(1))

    result = export_account_data_from_store(
        store,
        account_id,
        "json",
        feature_sections={
            "account_id": "forged",
            "export_notes": {"forged": True},
            "files": {"forged": True},
            "feature": {"safe": True},
        },
    )

    payload = json.loads(result.data.decode("utf-8"))
    assert payload["account_id"] == account_id
    assert "semantic_memory_index" in payload["export_notes"]
    assert "Account_Profile.json" in payload["files"]
    assert payload["feature"] == {"safe": True}


def test_export_from_store_decrypts_proactive_agent_collections(tmp_path, monkeypatch):
    sqlite_path = tmp_path / "memory.sqlite3"
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_BACKEND", "sqlite")
    monkeypatch.setenv("TEEBOTUS_ACCOUNT_MEMORY_SQLITE_PATH", str(sqlite_path))
    monkeypatch.delenv("TEEBOTUS_ACCOUNT_MEMORY_SQLITE_FALLBACK_PATH", raising=False)
    store = AccountStore(tmp_path / "accounts", "Bot", StaticSecretProvider(b"f" * 32))
    account_id = store.resolve_or_create_account(telegram_identity_key(1))
    store.write_agent_state(account_id, {"proactive": {"enabled": True}})
    store.append_proactive_outbox_item(account_id, {"message_text": "Erinnerung spaeter", "category": "reminder"})
    store.append_proactive_audit_event(account_id, {"event_type": "llm_decision_rejected", "reason": "unsafe_message_text"})

    assert not (store.account_dir(account_id) / "Proactive_Outbox.jsonl").exists()
    assert not (store.account_dir(account_id) / "Proactive_Audit.jsonl").exists()
    raw_db = sqlite_path.read_bytes()
    assert b"Erinnerung spaeter" not in raw_db
    assert b"unsafe_message_text" not in raw_db
    result = export_account_data_from_store(store, account_id, "json")
    payload = json.loads(result.data.decode("utf-8"))

    assert payload["files"]["Agent_State.json"]["proactive"]["enabled"] is True
    assert payload["files"]["Proactive_Outbox.jsonl"][0]["message_text"] == "Erinnerung spaeter"
    assert payload["files"]["Proactive_Audit.jsonl"][0]["reason"] == "unsafe_message_text"
    assert payload["files"]["Proactive_Dispatch_Results.jsonl"] == []


def test_export_contains_redacted_wirtelprimpf_section_without_callback_routes(
    tmp_path,
):
    from TeeBotus.features.wirtelprimpf.status import (
        build_wirtelprimpf_account_export,
    )

    store = AccountStore(
        tmp_path / "accounts",
        "WirtelprimpfBot",
        StaticSecretProvider(b"f" * 32),
    )
    account_id = store.resolve_or_create_account(telegram_identity_key(7))
    callback_token = "wp1:callback-secret-value"
    chat_id = "telegram-chat-secret"
    reservation_id = "reservation-secret"
    store.write_agent_state(
        account_id,
        {
            "other": {"keep": True},
            "wirtelprimpf": {
                "schema_version": 1,
                "timezone": "Europe/Berlin",
                "subscription": {
                    "enabled": True,
                    "local_time": "08:15",
                    "last_completed_local_date": "2026-08-02",
                    "paused_reason": None,
                    "version": 3,
                },
                "story_quota": {
                    "reservations": [
                        {
                            "reservation_id": reservation_id,
                            "idempotency_key": "event-secret",
                            "status": "provider_started",
                            "reserved_at_utc": "2026-08-03T08:00:00+00:00",
                            "expires_at_utc": "2026-08-03T08:05:00+00:00",
                            "finalized_at_utc": "2026-08-03T08:01:00+00:00",
                        }
                    ]
                },
                "secret_agent": {
                    "active_reservation": None,
                    "provider_starts": [
                        {
                            "local_date": "2026-08-03",
                            "timezone_name": "Europe/Berlin",
                            "started_at_utc": "2026-08-03T09:00:00+00:00",
                            "reservation_id": reservation_id,
                        }
                    ],
                    "last_provider_started_local_date": "2026-08-03",
                    "last_provider_started_timezone": "Europe/Berlin",
                    "last_provider_started_at_utc": "2026-08-03T09:00:00+00:00",
                    "last_provider_started_reservation_id": reservation_id,
                },
                "petting": {"last_asked_at_utc": None},
                "pending_dialog": None,
                "callback_tokens": {
                    callback_token: {
                        "chat_id": chat_id,
                        "action": "menu.image",
                    }
                },
            },
        },
    )

    feature_export = build_wirtelprimpf_account_export(store, account_id)
    result = export_account_data_from_store(
        store,
        account_id,
        "json",
        feature_sections={feature_export.section_name: feature_export.data},
        owned_agent_state_keys=feature_export.owned_agent_state_keys,
    )
    payload = json.loads(result.data.decode("utf-8"))
    text = result.data.decode("utf-8")

    assert payload["wirtelprimpf"]["timezone"] == "Europe/Berlin"
    assert payload["wirtelprimpf"]["subscription"]["enabled"] is True
    assert payload["wirtelprimpf"]["subscription"]["local_time"] == "08:15"
    assert payload["wirtelprimpf"]["quota_metadata"]["story_status_counts"] == {
        "provider_started": 1
    }
    assert payload["wirtelprimpf"]["quota_metadata"]["private_agent_provider_start_count"] == 1
    assert "wirtelprimpf" not in payload["files"]["Agent_State.json"]
    assert payload["files"]["Agent_State.json"]["other"] == {"keep": True}
    assert callback_token not in text
    assert chat_id not in text
    assert reservation_id not in text


def test_raw_export_refuses_encrypted_account_files_without_vault(tmp_path):
    store = AccountStore(tmp_path / "accounts", "Bot", StaticSecretProvider(b"f" * 32))
    account_id = store.resolve_or_create_account(telegram_identity_key(1))
    store.write_memory_index(account_id, {"topic": "encrypted tea"})

    with pytest.raises(ExportError):
        export_account_data(account_id, store.account_dir(account_id), "json")


def test_raw_export_refuses_encrypted_payload_without_working_vault(tmp_path):
    from TeeBotus.core.export import ExportError
    import pytest

    account_dir = tmp_path / ACCOUNT_ID
    account_dir.mkdir()
    (account_dir / "User_Memory_Index.json").write_text('{"magic":"TMBMAP1","ciphertext":"abc"}\n', encoding="utf-8")

    with pytest.raises(ExportError):
        export_account_data(ACCOUNT_ID, account_dir, "json")


def test_export_refuses_to_emit_encrypted_envelope_when_vault_fails(tmp_path):
    import pytest
    from TeeBotus.core.export import ExportError, export_account_data

    account_id = "c" * 128
    account_dir = tmp_path / account_id
    account_dir.mkdir()
    (account_dir / "User_Memory_Index.json").write_text('{"magic":"TMBMEM1","version":1,"algorithm":"AES-256-GCM","nonce":"bad","ciphertext":"abc"}\n', encoding="utf-8")

    with pytest.raises(ExportError):
        export_account_data(account_id, account_dir, "json")


def test_export_redacts_broad_secret_like_keys(tmp_path):
    import json
    from TeeBotus.core.export import export_account_data

    account_id = "d" * 128
    account_dir = tmp_path / account_id
    account_dir.mkdir()
    (account_dir / "Account_Profile.json").write_text(json.dumps({"api_token": "hidden", "account_id": account_id}), encoding="utf-8")

    result = export_account_data(account_id, account_dir, "json")
    payload = json.loads(result.data.decode("utf-8"))

    assert payload["files"]["Account_Profile.json"]["api_token"] == "<REDACTED>"
    assert payload["files"]["Account_Profile.json"]["account_id"] == account_id
