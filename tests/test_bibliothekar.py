from __future__ import annotations

import gc
import hashlib
import json
import os
import sys
import threading
import time
import types
import weakref
import zipfile
from pathlib import Path

import pytest

import TeeBotus.runtime.bibliothekar as bibliothekar_module
import TeeBotus.runtime.bibliothekar_service as bibliothekar_service_module
from TeeBotus.bibliothekar.cli import main as bibliothekar_cli_main
from TeeBotus.bibliothekar.source_harvester import SourceHarvester
from TeeBotus.instructions import BotInstructions, parse_instructions
from TeeBotus.openai_client import OpenAIResponse
from TeeBotus.runtime.accounts import AccountStore, StaticSecretProvider, telegram_identity_key
from TeeBotus.runtime.actions import SendText
from TeeBotus.runtime.bibliothekar import BibliothekarStore, LIBRARY_SCHEMA_VERSION, _is_allowed_library_source_path
from TeeBotus.runtime.bibliothekar_service import (
    BibliothekarQuery,
    BibliothekarService,
    HaystackBibliothekarBackend,
    LlamaIndexBibliothekarBackend,
    LocalBibliothekarBackend,
    check_bibliothekar_service,
)
from TeeBotus.runtime.engine import TeeBotusEngine
from TeeBotus.runtime.events import IncomingEvent
from TeeBotus.runtime.qdrant import QDRANT_BIBLIOTHEKAR_COLLECTION
from TeeBotus.runtime.source_quality import FakeNLIVerifier, SourceQualityPipeline


def test_bibliothekar_indexes_txt_epub_docx_and_retrieves_cited_chunks(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "depression.txt").write_text(
        "Depression Therapie Schlaf Aktivierung Tagesstruktur.\n"
        "Bei depressiver Erschoepfung helfen kleine Aufgaben und regelmaessige Ruhezeiten.\n",
        encoding="utf-8",
    )
    _write_docx(library_dir / "notizen.docx", ["Kognitive Therapie nutzt Gedankenprotokolle.", "Schlafhygiene bleibt wichtig."])
    _write_epub(library_dir / "handbuch.epub", "<html><body><p>Angst und Depression brauchen sanfte Planung.</p></body></html>")

    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    index = store.rebuild()
    selection = store.select("Was steht zur Depression Therapie und Schlaf?", max_chunks=3)
    payload = json.loads(selection.prompt_text)

    assert index["chunk_count"] >= 3
    assert payload["scope"] == "instance_library"
    assert payload["selected_library_chunks"]
    assert all("chunk_id" in chunk for chunk in payload["selected_library_chunks"])
    assert all("file" in chunk and "locator" in chunk for chunk in payload["selected_library_chunks"])
    assert "genaue Quelle" in " ".join(payload["citation_rules"])


def test_bibliothekar_select_streams_ranked_chunk_candidates(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "notes.txt").write_text("Needle source text.", encoding="utf-8")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    store.rebuild()
    seed_chunk = store.read_chunks()[0]

    def iter_chunks(_path, **_kwargs):
        for index in range(100):
            yield {**seed_chunk, "chunk_id": f"chunk-{index}", "text": f"Needle candidate {index}"}

    def reject_materialized_read(_path):
        raise AssertionError("select must not materialize the complete chunk store")

    monkeypatch.setattr(bibliothekar_module, "_iter_chunks", iter_chunks, raising=False)
    monkeypatch.setattr(bibliothekar_module, "_read_chunks", reject_materialized_read)

    selection = store.select("needle", max_chunks=3)

    assert selection.selected_ids == ("chunk-0", "chunk-1", "chunk-2")


def test_bibliothekar_rebuild_rejects_epub_text_beyond_archive_budget(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    safe_marker = "SAFE_ARCHIVE_NEIGHBOR"
    oversized_marker = "OVERSIZED_EPUB_PAYLOAD"
    (library_dir / "safe.txt").write_text(safe_marker, encoding="utf-8")
    _write_epub(
        library_dir / "oversized.epub",
        f"<html><body>{oversized_marker * 32}</body></html>",
    )
    monkeypatch.setattr(bibliothekar_module, "MAX_ARCHIVE_TEXT_BYTES", 128, raising=False)

    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    index = store.rebuild()
    chunks_text = store.chunks_path.read_text(encoding="utf-8")
    document = next(item for item in index["documents"].values() if item["relative_path"] == "oversized.epub")

    assert safe_marker in chunks_text
    assert oversized_marker not in chunks_text
    assert index["chunk_count"] == 1
    assert "archive text budget" in document["error"]


def test_bibliothekar_rebuild_rejects_epub_beyond_archive_entry_budget(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    marker = "TOO_MANY_ARCHIVE_ENTRIES"
    epub_path = library_dir / "many-entries.epub"
    with zipfile.ZipFile(epub_path, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip")
        for index in range(4):
            archive.writestr(f"OPS/chapter-{index}.xhtml", f"<html><body>{marker}</body></html>")
    monkeypatch.setattr(bibliothekar_module, "MAX_ARCHIVE_ENTRIES", 3, raising=False)

    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    index = store.rebuild()
    chunks_text = store.chunks_path.read_text(encoding="utf-8")
    document = next(iter(index["documents"].values()))

    assert marker not in chunks_text
    assert index["chunk_count"] == 0
    assert "archive entry budget" in document["error"]


def test_bibliothekar_rebuild_rejects_epub_member_beyond_archive_member_budget(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    marker = "OVERSIZED_ARCHIVE_MEMBER"
    _write_epub(library_dir / "large-member.epub", f"<html><body>{marker * 32}</body></html>")
    monkeypatch.setattr(bibliothekar_module, "MAX_ARCHIVE_MEMBER_BYTES", 128, raising=False)

    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    index = store.rebuild()
    chunks_text = store.chunks_path.read_text(encoding="utf-8")
    document = next(iter(index["documents"].values()))

    assert marker not in chunks_text
    assert index["chunk_count"] == 0
    assert "archive member budget" in document["error"]


def test_bibliothekar_rebuild_rejects_epub_compression_bomb_before_extraction(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    marker = "COMPRESSED_ARCHIVE_BOMB"
    epub_path = library_dir / "compression-bomb.epub"
    with zipfile.ZipFile(epub_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("mimetype", "application/epub+zip")
        archive.writestr("OPS/chapter.xhtml", f"<html><body>{marker * 128}</body></html>")
    monkeypatch.setattr(bibliothekar_module, "MIN_ARCHIVE_RATIO_CHECK_BYTES", 128, raising=False)
    monkeypatch.setattr(bibliothekar_module, "MAX_ARCHIVE_COMPRESSION_RATIO", 2.0, raising=False)

    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    index = store.rebuild()
    chunks_text = store.chunks_path.read_text(encoding="utf-8")
    document = next(iter(index["documents"].values()))

    assert marker not in chunks_text
    assert index["chunk_count"] == 0
    assert "archive compression ratio" in document["error"]


def test_bibliothekar_rebuild_rejects_text_beyond_source_budget(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    safe_marker = "SAFE_TEXT_NEIGHBOR"
    oversized_marker = "OVERSIZED_TEXT_PAYLOAD"
    (library_dir / "safe.txt").write_text(safe_marker, encoding="utf-8")
    (library_dir / "oversized.md").write_text(oversized_marker * 32, encoding="utf-8")
    monkeypatch.setattr(bibliothekar_module, "MAX_TEXT_SOURCE_BYTES", 128, raising=False)

    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    index = store.rebuild()
    chunks_text = store.chunks_path.read_text(encoding="utf-8")
    document = next(item for item in index["documents"].values() if item["relative_path"] == "oversized.md")

    assert safe_marker in chunks_text
    assert oversized_marker not in chunks_text
    assert index["chunk_count"] == 1
    assert "text source budget" in document["error"]


def test_bibliothekar_rebuild_rejects_pdf_beyond_page_budget(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    marker = "PDF_PAGE_BUDGET_PAYLOAD"
    (library_dir / "oversized.pdf").write_bytes(b"%PDF fake")

    class FakePage:
        def extract_text(self):
            return marker

    class FakePdfReader:
        def __init__(self, _source):
            self.pages = [FakePage(), FakePage(), FakePage()]

    fake_pypdf = types.ModuleType("pypdf")
    fake_pypdf.PdfReader = FakePdfReader
    monkeypatch.setitem(sys.modules, "pypdf", fake_pypdf)
    monkeypatch.setattr(bibliothekar_module, "MAX_PDF_PAGES", 2, raising=False)

    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    index = store.rebuild()
    chunks_text = store.chunks_path.read_text(encoding="utf-8")
    document = next(iter(index["documents"].values()))

    assert marker not in chunks_text
    assert index["chunk_count"] == 0
    assert "pdf page budget" in document["error"]


def test_bibliothekar_rebuild_rejects_pdf_text_beyond_text_budget(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    marker = "PDF_TEXT_BUDGET_PAYLOAD"
    (library_dir / "oversized.pdf").write_bytes(b"%PDF fake")

    class FakePage:
        def extract_text(self):
            return marker * 32

    class FakePdfReader:
        def __init__(self, _source):
            self.pages = [FakePage()]

    fake_pypdf = types.ModuleType("pypdf")
    fake_pypdf.PdfReader = FakePdfReader
    monkeypatch.setitem(sys.modules, "pypdf", fake_pypdf)
    monkeypatch.setattr(bibliothekar_module, "MAX_PDF_TEXT_BYTES", 128, raising=False)

    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    index = store.rebuild()
    chunks_text = store.chunks_path.read_text(encoding="utf-8")
    document = next(iter(index["documents"].values()))

    assert marker not in chunks_text
    assert index["chunk_count"] == 0
    assert "pdf text budget" in document["error"]


def test_bibliothekar_indexes_plan2_source_metadata_and_prompt_payload(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    source = library_dir / "therapie.txt"
    source.write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")

    index = store.rebuild()
    chunks = [json.loads(line) for line in store.chunks_path.read_text(encoding="utf-8").splitlines()]
    selection = store.select("Therapie", max_chunks=1)
    payload = json.loads(selection.prompt_text)
    document = next(iter(index["documents"].values()))
    chunk = chunks[0]
    assert all(item["instance_name"] == "Depressionsbot" for item in chunks)
    prompt_chunk = payload["selected_library_chunks"][0]

    assert index["schema_version"] == LIBRARY_SCHEMA_VERSION
    assert document["source_id"].startswith("sha256:")
    assert document["file_sha256"] == document["source_id"].removeprefix("sha256:")
    assert document["file_type"] == "txt"
    assert document["file_path"] == "therapie.txt"
    assert document["author"] == ""
    assert document["language"] == "de"
    assert document["embedding_model"] == "intfloat/multilingual-e5-small"
    assert chunk["source_id"] == document["source_id"]
    assert chunk["file_sha256"] == document["file_sha256"]
    assert chunk["file_type"] == "txt"
    assert chunk["author"] == ""
    assert chunk["chunk_index"] == 1
    assert chunk["section"] == "Zeilen 1-1"
    assert chunk["license"] == "private"
    assert chunk["source_quality"] == "unreviewed"
    assert chunk["citation_quality"] == "unreviewed"
    assert chunk["source_harvest_route"] == "manual"
    assert prompt_chunk["source_id"] == document["source_id"]
    assert prompt_chunk["file_path"] == document["file_path"]
    assert prompt_chunk["file_sha256"] == document["file_sha256"]
    assert prompt_chunk["file_type"] == "txt"
    assert prompt_chunk["author"] == ""
    assert prompt_chunk["language"] == "de"
    assert prompt_chunk["license"] == "private"
    assert prompt_chunk["source_quality"] == "unreviewed"
    assert prompt_chunk["citation_quality"] == "unreviewed"
    assert prompt_chunk["source_harvest_route"] == "manual"
    assert prompt_chunk["ingested_at"] == chunk["ingested_at"]
    assert prompt_chunk["chunk_index"] == 1
    assert prompt_chunk["embedding_model"] == "intfloat/multilingual-e5-small"


def test_bibliothekar_library_source_path_rejects_terminal_traversal_segments(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"

    assert _is_allowed_library_source_path(library_dir / "books" / "therapie.txt", library_dir) is True
    assert _is_allowed_library_source_path(library_dir / "..", library_dir) is False
    assert _is_allowed_library_source_path(library_dir / "books" / "..", library_dir) is False


def test_bibliothekar_rebuilds_legacy_schema_without_plan2_metadata(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    index = store.rebuild()
    index["schema_version"] = 1
    store.index_path.write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")

    selection = store.select("Therapie", max_chunks=1)
    payload = json.loads(selection.prompt_text)
    rebuilt = json.loads(store.index_path.read_text(encoding="utf-8"))

    assert rebuilt["schema_version"] == LIBRARY_SCHEMA_VERSION
    assert payload["selected_library_chunks"][0]["source_id"].startswith("sha256:")


def test_bibliothekar_ensure_rebuilds_existing_stale_index(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    index = store.rebuild()
    index["schema_version"] = 1
    store.index_path.write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")

    store.ensure()

    rebuilt = json.loads(store.index_path.read_text(encoding="utf-8"))
    assert rebuilt["schema_version"] == LIBRARY_SCHEMA_VERSION


def test_bibliothekar_instance_discovery_ignores_data_files(tmp_path):
    instances_dir = tmp_path / "instances"
    (instances_dir / "Good" / "data").mkdir(parents=True)
    (instances_dir / "Broken").mkdir(parents=True)
    (instances_dir / "Broken" / "data").write_text("not a directory", encoding="utf-8")

    assert list(bibliothekar_module._discover_instances(instances_dir)) == ["Good"]


def test_bibliothekar_instance_discovery_ignores_non_directory_root(tmp_path):
    instances_dir = tmp_path / "instances"
    instances_dir.write_text("not a directory", encoding="utf-8")

    assert tuple(bibliothekar_module._discover_instances(instances_dir)) == ()


def test_bibliothekar_instance_discovery_ignores_symlinked_instances(tmp_path):
    instances_dir = tmp_path / "instances"
    instances_dir.mkdir()
    external_instance = tmp_path / "external"
    (external_instance / "data").mkdir(parents=True)
    (instances_dir / "Linked").symlink_to(external_instance, target_is_directory=True)

    assert tuple(bibliothekar_module._discover_instances(instances_dir)) == ()


def test_bibliothekar_instance_discovery_ignores_symlinked_data_directories(tmp_path):
    instances_dir = tmp_path / "instances"
    instance_dir = instances_dir / "LinkedData"
    instance_dir.mkdir(parents=True)
    external_data = tmp_path / "external-data"
    external_data.mkdir()
    (instance_dir / "data").symlink_to(external_data, target_is_directory=True)

    assert tuple(bibliothekar_module._discover_instances(instances_dir)) == ()


@pytest.mark.parametrize("instance_name", (".", "..", "../escape", "nested/escape", "nested\\escape", "/tmp/escape"))
def test_bibliothekar_store_rejects_instance_paths(tmp_path, instance_name):
    with pytest.raises(ValueError, match="single folder name"):
        BibliothekarStore(instance_name, tmp_path / "instances")


@pytest.mark.parametrize("symlink_level", ("instance", "data", "library"))
def test_bibliothekar_store_refuses_symlinked_storage_components(tmp_path, symlink_level):
    instances_dir = tmp_path / "instances"
    instance_dir = instances_dir / "Linked"
    data_dir = instance_dir / "data"
    library_dir = data_dir / "Bibliothek"
    external = tmp_path / "external"
    external.mkdir()
    if symlink_level == "instance":
        instances_dir.mkdir()
        instance_dir.symlink_to(external, target_is_directory=True)
    elif symlink_level == "data":
        instance_dir.mkdir(parents=True)
        data_dir.symlink_to(external, target_is_directory=True)
    else:
        data_dir.mkdir(parents=True)
        library_dir.symlink_to(external, target_is_directory=True)

    with pytest.raises(OSError, match="symlinked storage"):
        BibliothekarStore("Linked", instances_dir).ensure()

    assert list(external.rglob(".bibliothekar")) == []


def test_bibliothekar_rebuild_keeps_meta_writes_on_pinned_storage_after_path_swap(tmp_path, monkeypatch):
    instances_dir = tmp_path / "instances"
    instance_dir = instances_dir / "Depressionsbot"
    library_dir = instance_dir / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    moved_instance = tmp_path / "moved-instance"
    external_instance = tmp_path / "external-instance"
    (external_instance / "data").mkdir(parents=True)
    original_write = bibliothekar_module._write_text_atomically
    swapped = False

    def swap_then_write(path, text, **kwargs):
        nonlocal swapped
        if not swapped:
            swapped = True
            instance_dir.rename(moved_instance)
            instance_dir.symlink_to(external_instance, target_is_directory=True)
        return original_write(path, text, **kwargs)

    monkeypatch.setattr(bibliothekar_module, "_write_text_atomically", swap_then_write)

    index = BibliothekarStore("Depressionsbot", instances_dir).rebuild()

    moved_meta = moved_instance / "data" / "Bibliothek" / ".bibliothekar"
    external_meta = external_instance / "data" / "Bibliothek" / ".bibliothekar"
    assert index["chunk_count"] == 1
    assert (moved_meta / "chunks.jsonl").is_file()
    assert (moved_meta / "index.json").is_file()
    assert "Depression Therapie Aktivierung." in (moved_meta / "chunks.jsonl").read_text(encoding="utf-8")
    assert not external_meta.exists()


def test_bibliothekar_storage_lock_rejects_non_regular_file(tmp_path):
    meta_dir = (
        tmp_path
        / "instances"
        / "Depressionsbot"
        / "data"
        / "Bibliothek"
        / bibliothekar_module.LIBRARY_META_DIRNAME
    )
    meta_dir.mkdir(parents=True)
    os.mkfifo(meta_dir / bibliothekar_module.LIBRARY_LOCK_FILENAME)

    with pytest.raises(OSError, match="unsafe Bibliothekar storage lock"):
        BibliothekarStore("Depressionsbot", tmp_path / "instances").ensure()


def test_bibliothekar_storage_lock_rejects_hardlinks(tmp_path):
    meta_dir = (
        tmp_path
        / "instances"
        / "Depressionsbot"
        / "data"
        / "Bibliothek"
        / bibliothekar_module.LIBRARY_META_DIRNAME
    )
    meta_dir.mkdir(parents=True)
    external_lock = tmp_path / "external-lock"
    external_lock.write_bytes(b"")
    os.link(external_lock, meta_dir / bibliothekar_module.LIBRARY_LOCK_FILENAME)

    with pytest.raises(OSError, match="unsafe Bibliothekar storage lock"):
        BibliothekarStore("Depressionsbot", tmp_path / "instances").ensure()


def test_bibliothekar_storage_lock_enforces_private_permissions(tmp_path):
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    store.meta_dir.mkdir(parents=True)
    store.lock_path.write_bytes(b"")
    store.lock_path.chmod(0o666)

    store.ensure()

    assert store.lock_path.stat().st_mode & 0o777 == 0o600


def test_bibliothekar_storage_enforces_private_meta_directory(tmp_path):
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    store.meta_dir.mkdir(parents=True)
    store.meta_dir.chmod(0o777)

    store.ensure()

    assert store.meta_dir.stat().st_mode & 0o777 == 0o700


def test_bibliothekar_index_stale_check_rejects_malformed_numeric_metadata(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    index = store.rebuild()
    document = next(iter(index["documents"].values()))

    index["schema_version"] = "broken"
    assert bibliothekar_module._index_is_stale(index, library_dir) is True

    index["schema_version"] = LIBRARY_SCHEMA_VERSION
    index["harvest_manifest"]["size_bytes"] = "broken"
    assert bibliothekar_module._index_is_stale(index, library_dir) is True

    index["harvest_manifest"] = bibliothekar_module._harvest_manifest_signature(library_dir)
    document["size_bytes"] = "broken"
    assert bibliothekar_module._index_is_stale(index, library_dir) is True


@pytest.mark.parametrize(("field", "value"), [("documents", []), ("harvest_manifest", [])])
def test_bibliothekar_index_stale_check_rejects_malformed_container_metadata(tmp_path, field, value):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    index = store.rebuild()
    index[field] = value

    assert bibliothekar_module._index_is_stale(index, library_dir) is True


def test_bibliothekar_index_stale_check_rejects_malformed_document_entry(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    index = store.rebuild()
    index["documents"] = {"broken": "not-a-document"}

    assert bibliothekar_module._index_is_stale(index, library_dir) is True


def test_bibliothekar_index_stale_check_rejects_duplicate_document_paths(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "notes.txt").write_text("Unique source.", encoding="utf-8")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    index = store.rebuild()
    document = next(iter(index["documents"].values()))
    index["documents"]["duplicate"] = dict(document)

    assert bibliothekar_module._index_is_stale(index, library_dir) is True


def test_bibliothekar_read_index_rebuilds_malformed_chunk_count(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    index = store.rebuild()
    index["chunk_count"] = "broken"
    store.index_path.write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")

    rebuilt = store.read_index()

    assert rebuilt["chunk_count"] == 1


@pytest.mark.parametrize("operation", ["read_index", "read_snapshot", "select"])
def test_bibliothekar_public_reads_reuse_validated_index(tmp_path, monkeypatch, operation):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    store.rebuild()
    original_read_json = bibliothekar_module._read_json
    read_count = 0

    def count_index_reads(path, **kwargs):
        nonlocal read_count
        read_count += 1
        return original_read_json(path, **kwargs)

    monkeypatch.setattr(bibliothekar_module, "_read_json", count_index_reads)

    if operation == "read_index":
        store.read_index()
    elif operation == "read_snapshot":
        store.read_snapshot()
    else:
        store.select("Therapie")

    assert read_count == 1


def test_bibliothekar_selection_waits_for_atomic_rebuild_snapshot(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    source = library_dir / "notes.txt"
    source.write_text("Alpha source text.", encoding="utf-8")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    store.rebuild()

    source.write_text("Beta source text.", encoding="utf-8")
    index_written = threading.Event()
    release_rebuild = threading.Event()
    original_write_json = bibliothekar_module._write_json

    def block_after_index_write(path, data, **kwargs):
        original_write_json(path, data, **kwargs)
        index_written.set()
        assert release_rebuild.wait(2)

    monkeypatch.setattr(bibliothekar_module, "_write_json", block_after_index_write)
    rebuild_thread = threading.Thread(target=store.rebuild)
    rebuild_thread.start()
    assert index_written.wait(2)

    selection_result: dict[str, str] = {}
    selection_done = threading.Event()

    def select_during_rebuild():
        selection_result["prompt"] = store.select("Beta", max_chunks=1).prompt_text
        selection_done.set()

    selection_thread = threading.Thread(target=select_during_rebuild)
    selection_thread.start()
    time.sleep(0.1)
    assert not selection_done.is_set()

    release_rebuild.set()
    rebuild_thread.join(timeout=2)
    selection_thread.join(timeout=2)
    assert not rebuild_thread.is_alive()
    assert not selection_thread.is_alive()
    assert "Beta source text." in selection_result["prompt"]


def test_bibliothekar_rebuild_streams_chunk_jsonl_to_atomic_writer(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "large.txt").write_text("Bibliothekar Streaming Inhalt. " * 500, encoding="utf-8")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    original_write_text_atomically = bibliothekar_module._write_text_atomically
    chunk_writes = 0

    def require_streaming_chunk_lines(path, text, **kwargs):
        nonlocal chunk_writes
        if path == store.chunks_path:
            chunk_writes += 1
            assert not isinstance(text, str)
        original_write_text_atomically(path, text, **kwargs)

    monkeypatch.setattr(bibliothekar_module, "_write_text_atomically", require_streaming_chunk_lines)

    index = store.rebuild()

    assert chunk_writes == 1
    assert len(store.chunks_path.read_text(encoding="utf-8").splitlines()) == index["chunk_count"]


def test_bibliothekar_atomic_writer_fsyncs_parent_directory_after_replace(tmp_path, monkeypatch):
    target = tmp_path / "atomic.txt"
    events = []
    original_replace = bibliothekar_module.os.replace
    original_fsync = bibliothekar_module.os.fsync

    def track_replace(source, destination, **kwargs):
        events.append("replace")
        original_replace(source, destination, **kwargs)

    def track_fsync(descriptor):
        original_fsync(descriptor)
        if events == ["replace"]:
            events.append(f"fsync:{tmp_path}")

    monkeypatch.setattr(bibliothekar_module.os, "replace", track_replace)
    monkeypatch.setattr(bibliothekar_module.os, "fsync", track_fsync)

    bibliothekar_module._write_text_atomically(target, "durable content")

    assert target.read_text(encoding="utf-8") == "durable content"
    assert events == ["replace", f"fsync:{tmp_path}"]


def test_bibliothekar_atomic_writer_keeps_pinned_parent_after_external_symlink_swap(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "notes.txt").write_text("Local source.", encoding="utf-8")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    outside_dir = tmp_path / "outside-meta"
    outside_dir.mkdir()
    original_write_text_atomically = bibliothekar_module._write_text_atomically
    swapped = False

    def swap_parent_before_write(path, text, **kwargs):
        nonlocal swapped
        if not swapped and path == store.chunks_path:
            swapped = True
            store.meta_dir.rename(store.library_dir / ".bibliothekar-original")
            store.meta_dir.symlink_to(outside_dir, target_is_directory=True)
        return original_write_text_atomically(path, text, **kwargs)

    monkeypatch.setattr(bibliothekar_module, "_write_text_atomically", swap_parent_before_write)

    index = store.rebuild()

    assert index["chunk_count"] == 1
    assert (store.library_dir / ".bibliothekar-original" / "chunks.jsonl").is_file()
    assert (store.library_dir / ".bibliothekar-original" / "index.json").is_file()
    assert list(outside_dir.iterdir()) == []


def test_bibliothekar_rebuild_indexes_documents_while_streaming_chunk_store(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "first.txt").write_text("Erste Bibliothekar Quelle.", encoding="utf-8")
    (library_dir / "second.txt").write_text("Zweite Bibliothekar Quelle.", encoding="utf-8")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    original_index_document = bibliothekar_module._index_document
    original_write_text_atomically = bibliothekar_module._write_text_atomically
    chunk_writer_active = False
    indexing_states = []

    def track_index_document(*args, **kwargs):
        indexing_states.append(chunk_writer_active)
        return original_index_document(*args, **kwargs)

    def track_chunk_writer(path, text, **kwargs):
        nonlocal chunk_writer_active
        if path != store.chunks_path:
            return original_write_text_atomically(path, text, **kwargs)
        chunk_writer_active = True
        try:
            return original_write_text_atomically(path, text, **kwargs)
        finally:
            chunk_writer_active = False

    monkeypatch.setattr(bibliothekar_module, "_index_document", track_index_document)
    monkeypatch.setattr(bibliothekar_module, "_write_text_atomically", track_chunk_writer)

    index = store.rebuild()

    assert index["chunk_count"] == 2
    assert indexing_states == [True, True]


def test_bibliothekar_rebuild_releases_document_chunks_before_indexing_next_document(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "first.txt").write_text("Erste Quelle.", encoding="utf-8")
    (library_dir / "second.txt").write_text("Zweite Quelle.", encoding="utf-8")
    live_first_chunks = weakref.WeakSet()
    first_chunks_live_during_second_index = []
    index_calls = 0

    class TrackedChunk(dict):
        __hash__ = object.__hash__

    def fake_index_document(path, _library_dir, _now, _source_metadata, **_kwargs):
        nonlocal index_calls
        index_calls += 1
        if index_calls == 2:
            gc.collect()
            first_chunks_live_during_second_index.append(bool(live_first_chunks))
        chunk = TrackedChunk(
            {
                "chunk_id": f"chunk-{index_calls}",
                "categories": ["allgemein"],
                "topics": ["quelle"],
                "text": path.stem,
            }
        )
        if index_calls == 1:
            live_first_chunks.add(chunk)
        return {"document_id": f"document-{index_calls}"}, [chunk]

    monkeypatch.setattr(bibliothekar_module, "_index_document", fake_index_document)
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")

    index = store.rebuild()
    persisted_ids = {
        json.loads(line)["chunk_id"]
        for line in store.chunks_path.read_text(encoding="utf-8").splitlines()
    }

    assert index["chunk_count"] == 2
    assert persisted_ids == {"chunk-1", "chunk-2"}
    assert first_chunks_live_during_second_index == [False]


def test_bibliothekar_streamed_index_summaries_match_persisted_chunks(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapy.txt").write_text("Depression Therapie Schlaf Aktivierung.", encoding="utf-8")
    (library_dir / "work.txt").write_text("Arbeit Projekt Team Termin Planung.", encoding="utf-8")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")

    index = store.rebuild()
    chunks = [json.loads(line) for line in store.chunks_path.read_text(encoding="utf-8").splitlines()]

    assert index["chunk_count"] == len(chunks)
    assert index["categories"] == bibliothekar_module._summarize_categories(chunks)
    assert index["topics"] == bibliothekar_module._top_keywords(
        " ".join(" ".join(chunk.get("topics", [])) for chunk in chunks),
        limit=48,
    )


def test_bibliothekar_detects_mixed_index_and_chunk_store_generations_with_same_count(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    source = library_dir / "notes.txt"
    source.write_text("Alpha source generation.", encoding="utf-8")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    old_index = store.rebuild()

    source.write_text("Bravo source generation.", encoding="utf-8")
    new_index = store.rebuild()

    assert old_index["chunk_count"] == new_index["chunk_count"] == 1
    assert new_index["chunk_store_sha256"] == bibliothekar_module._file_sha256(store.chunks_path)
    assert bibliothekar_module._chunk_store_is_stale(old_index, store.chunks_path) is True


def test_bibliothekar_chunk_store_signature_fast_path_skips_hash_and_parse(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "notes.txt").write_text("Fast path source generation.", encoding="utf-8")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    index = store.rebuild()

    monkeypatch.setattr(
        bibliothekar_module,
        "_file_sha256",
        lambda _path: (_ for _ in ()).throw(AssertionError("unchanged chunk store must not be hashed")),
    )
    monkeypatch.setattr(
        bibliothekar_module,
        "_read_chunks",
        lambda _path: (_ for _ in ()).throw(AssertionError("unchanged chunk store must not be parsed")),
    )

    assert bibliothekar_module._chunk_store_is_stale(index, store.chunks_path) is False


def test_bibliothekar_chunk_store_hashes_pinned_descriptor_after_signature_change(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "notes.txt").write_text("Pinned chunk store source.", encoding="utf-8")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    index = store.rebuild()
    chunk_stat = store.chunks_path.stat()
    os.utime(
        store.chunks_path,
        ns=(chunk_stat.st_atime_ns, chunk_stat.st_mtime_ns + 1_000_000),
    )
    monkeypatch.setattr(
        bibliothekar_module,
        "_file_sha256",
        lambda _path: (_ for _ in ()).throw(AssertionError("chunk store must be hashed via pinned descriptor")),
    )

    assert bibliothekar_module._chunk_store_is_stale(index, store.chunks_path) is False


def test_bibliothekar_chunk_store_detects_same_size_rewrite_with_restored_mtime(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "notes.txt").write_text("Integrity source generation.", encoding="utf-8")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    index = store.rebuild()
    original = store.chunks_path.read_bytes()
    original_stat = store.chunks_path.stat()
    modified = original.replace(b"Integrity", b"integrity", 1)
    assert modified != original
    assert len(modified) == len(original)

    store.chunks_path.write_bytes(modified)
    os.utime(store.chunks_path, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    modified_stat = store.chunks_path.stat()
    assert modified_stat.st_size == original_stat.st_size
    assert modified_stat.st_ino == original_stat.st_ino
    assert modified_stat.st_mtime_ns == original_stat.st_mtime_ns

    assert bibliothekar_module._chunk_store_is_stale(index, store.chunks_path) is True


def test_bibliothekar_read_chunks_refuses_symlinked_external_store(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "notes.txt").write_text("Local chunk source.", encoding="utf-8")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    store.rebuild()
    outside_chunks = tmp_path / "outside-chunks.jsonl"
    outside_chunks.write_bytes(store.chunks_path.read_bytes())
    store.chunks_path.unlink()
    store.chunks_path.symlink_to(outside_chunks)

    assert bibliothekar_module._read_chunks(store.chunks_path) == []


def test_bibliothekar_read_json_refuses_symlinked_external_index(tmp_path):
    outside_index = tmp_path / "outside-index.json"
    outside_index.write_text('{"schema_version": 4}', encoding="utf-8")
    index_path = tmp_path / "index.json"
    index_path.symlink_to(outside_index)

    assert bibliothekar_module._read_json(index_path) is None


def test_bibliothekar_read_json_refuses_index_beneath_symlinked_external_parent(tmp_path):
    outside_dir = tmp_path / "outside-meta"
    outside_dir.mkdir()
    (outside_dir / "index.json").write_text('{"schema_version": 6}', encoding="utf-8")
    linked_parent = tmp_path / "linked-meta"
    linked_parent.symlink_to(outside_dir, target_is_directory=True)

    assert bibliothekar_module._read_json(linked_parent / "index.json") is None


def test_bibliothekar_storage_refuses_symlinked_external_metadata_directory(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    outside_dir = tmp_path / "outside-meta"
    outside_dir.mkdir()
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    store.meta_dir.symlink_to(outside_dir, target_is_directory=True)

    with pytest.raises(OSError):
        store.rebuild()

    assert list(outside_dir.iterdir()) == []


def test_bibliothekar_storage_refuses_symlinked_external_lock_file(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    store.meta_dir.mkdir()
    outside_lock = tmp_path / "outside.lock"
    outside_lock.write_text("external lock", encoding="utf-8")
    store.lock_path.symlink_to(outside_lock)

    with pytest.raises(OSError):
        store.rebuild()

    assert outside_lock.read_text(encoding="utf-8") == "external lock"


def test_bibliothekar_generated_artifact_refuses_inbox_parent_swap(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    outside_dir = tmp_path / "outside-inbox"
    outside_dir.mkdir()
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    artifact_text = "Generated local reference."
    digest = hashlib.sha256(artifact_text.encode("utf-8")).hexdigest()
    artifact_name = f"generated-{digest[:24]}.md"
    expected_path = library_dir / "inbox" / artifact_name
    original_prepare = SourceHarvester.prepare
    original_open = bibliothekar_module.os.open
    external_writes = []
    swapped = False

    def swap_inbox_after_prepare(harvester):
        nonlocal swapped
        original_prepare(harvester)
        if not swapped:
            swapped = True
            inbox_dir = library_dir / "inbox"
            inbox_dir.rename(library_dir / "inbox-original")
            inbox_dir.symlink_to(outside_dir, target_is_directory=True)

    def track_open(path, flags, mode=0o777, *, dir_fd=None):
        descriptor = original_open(path, flags, mode, dir_fd=dir_fd)
        if Path(path) == expected_path and (outside_dir / artifact_name).exists():
            external_writes.append(True)
        return descriptor

    monkeypatch.setattr(SourceHarvester, "prepare", swap_inbox_after_prepare)
    monkeypatch.setattr(bibliothekar_module.os, "open", track_open)

    with pytest.raises((OSError, ValueError)):
        store.ingest_markdown_artifact(artifact_text)

    assert external_writes == []
    assert list(outside_dir.iterdir()) == []


def test_bibliothekar_generated_artifact_refuses_instance_ancestor_swap(tmp_path, monkeypatch):
    instances_dir = tmp_path / "instances"
    instance_dir = instances_dir / "Depressionsbot"
    library_dir = instance_dir / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    outside_instance = tmp_path / "outside-instance"
    outside_library = outside_instance / "data" / "Bibliothek"
    outside_library.mkdir(parents=True)
    moved_instance = tmp_path / "original-instance"
    store = BibliothekarStore("Depressionsbot", instances_dir)
    original_prepare = SourceHarvester.prepare
    swapped = False

    def swap_instance_before_prepare(harvester):
        nonlocal swapped
        if not swapped:
            swapped = True
            instance_dir.rename(moved_instance)
            instance_dir.symlink_to(outside_instance, target_is_directory=True)
        original_prepare(harvester)

    monkeypatch.setattr(SourceHarvester, "prepare", swap_instance_before_prepare)

    with pytest.raises(OSError, match="storage path changed"):
        store.ingest_markdown_artifact("Generated local reference.")

    assert list(outside_library.iterdir()) == []


def test_bibliothekar_file_sha256_refuses_symlinked_external_file(tmp_path):
    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("external content", encoding="utf-8")
    linked_file = tmp_path / "linked.txt"
    linked_file.symlink_to(outside_file)

    with pytest.raises(OSError):
        bibliothekar_module._file_sha256(linked_file)


def test_bibliothekar_index_stale_check_handles_source_disappearing_after_discovery(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    source = library_dir / "notes.txt"
    source.write_text("Transient source.", encoding="utf-8")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    index = store.rebuild()
    original_iter_document_paths = bibliothekar_module._iter_document_paths

    def disappear_after_discovery(active_library_dir, **kwargs):
        for path in original_iter_document_paths(active_library_dir, **kwargs):
            path.unlink()
            yield path

    monkeypatch.setattr(bibliothekar_module, "_iter_document_paths", disappear_after_discovery)

    assert bibliothekar_module._index_is_stale(index, library_dir) is True


def test_bibliothekar_index_stale_check_handles_directory_traversal_failure(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    index = store.rebuild()

    def fail_during_traversal(_library_dir, **_kwargs):
        raise OSError("directory traversal failed")
        yield

    monkeypatch.setattr(bibliothekar_module, "_iter_document_paths", fail_during_traversal)

    assert bibliothekar_module._index_is_stale(index, library_dir) is True


def test_bibliothekar_document_path_iteration_yields_before_consuming_later_tree(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    first_path = library_dir / "a-first.txt"
    first_path.write_text("First source.", encoding="utf-8")

    def fail_after_first_path(_path, _pattern):
        yield first_path
        raise AssertionError("later tree must not be consumed before first yield")

    monkeypatch.setattr(Path, "rglob", fail_after_first_path)

    assert next(iter(bibliothekar_module._iter_document_paths(library_dir))) == first_path


def test_bibliothekar_index_stale_check_accepts_unchanged_empty_source(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "empty.txt").write_bytes(b"")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")

    index = store.rebuild()

    assert bibliothekar_module._index_is_stale(index, library_dir) is False


def test_bibliothekar_chunk_store_stale_check_uses_empty_file_signature_fast_path(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "empty.txt").write_bytes(b"")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    index = store.rebuild()

    def reject_unnecessary_hash(_source):
        raise AssertionError("matching empty chunk-store signature must not be rehashed")

    monkeypatch.setattr(bibliothekar_module, "_binary_stream_sha256", reject_unnecessary_hash)
    assert bibliothekar_module._chunk_store_is_stale(index, store.chunks_path) is False


def test_bibliothekar_index_stale_check_rejects_symlink_swap_with_matching_stat(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    source = library_dir / "notes.txt"
    source.write_text("Indexed content.", encoding="utf-8")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    index = store.rebuild()
    indexed_document = next(iter(index["documents"].values()))
    outside = tmp_path / "outside.txt"
    outside.write_text("Outside content.", encoding="utf-8")
    os.utime(outside, ns=(indexed_document["mtime_ns"], indexed_document["mtime_ns"]))
    original_iter_document_paths = bibliothekar_module._iter_document_paths

    def swap_after_discovery(active_library_dir, **kwargs):
        for path in original_iter_document_paths(active_library_dir, **kwargs):
            path.unlink()
            path.symlink_to(outside)
            yield path

    monkeypatch.setattr(bibliothekar_module, "_iter_document_paths", swap_after_discovery)

    assert bibliothekar_module._index_is_stale(index, library_dir) is True


def test_bibliothekar_rebuilds_nonempty_chunk_store_for_zero_chunk_index(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    source = library_dir / "notes.txt"
    source.write_text("Stale source text.", encoding="utf-8")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    store.rebuild()

    source.unlink()
    index = json.loads(store.index_path.read_text(encoding="utf-8"))
    index["documents"] = {}
    index["chunk_count"] = 0
    store.index_path.write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")

    rebuilt_index, chunks = store.read_snapshot()

    assert rebuilt_index["chunk_count"] == 0
    assert chunks == []
    assert store.chunks_path.read_text(encoding="utf-8") == ""


def test_bibliothekar_rebuilds_local_chunk_store_without_citation_metadata(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    store.rebuild()
    uncited_marker = "UNCITED_LOCAL_CHUNK_MARKER_43A1"
    store.chunks_path.write_text(
        json.dumps(
            {
                "chunk_id": "legacy_uncited_chunk",
                "title": "Legacy",
                "text": f"Therapie ohne belastbare Quelle {uncited_marker}",
                "topics": ["therapie"],
                "categories": ["psychologie"],
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )

    selection = store.select("Therapie", max_chunks=1)
    payload = json.loads(selection.prompt_text)
    selected = payload["selected_library_chunks"][0]

    assert uncited_marker not in selection.prompt_text
    assert selected["file"] == "therapie.txt"
    assert selected["source_id"].startswith("sha256:")
    assert selected["locator"]
    assert "legacy_uncited_chunk" not in store.chunks_path.read_text(encoding="utf-8")


def test_bibliothekar_rebuilds_local_chunk_store_with_empty_text_citation_chunk(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    store.rebuild()
    valid_chunk = json.loads(store.chunks_path.read_text(encoding="utf-8").splitlines()[0])
    empty_text_marker = "EMPTY_TEXT_CITATION_CHUNK_MARKER"
    store.chunks_path.write_text(
        json.dumps(
            {
                **valid_chunk,
                "chunk_id": "empty_text_citation_chunk",
                "text": "",
                "topics": ["therapie"],
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )

    selection = store.select(f"Therapie {empty_text_marker}", max_chunks=1)
    payload = json.loads(selection.prompt_text)
    selected = payload["selected_library_chunks"][0]

    assert selected["file"] == "therapie.txt"
    assert selected["quote"]
    assert selected["chunk_id"] != "empty_text_citation_chunk"
    assert "empty_text_citation_chunk" not in store.chunks_path.read_text(encoding="utf-8")


def test_bibliothekar_rebuilds_when_harvest_manifest_quality_changes(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    book_dir = library_dir / "books"
    book_dir.mkdir(parents=True)
    source = book_dir / "therapie.txt"
    source.write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    accepted_path = library_dir / "accepted" / "therapie.txt"
    sha256 = hashlib.sha256(source.read_bytes()).hexdigest()
    manifest_path = library_dir / "harvest_manifest.jsonl"

    def write_manifest(status: str, reason: str) -> None:
        rows = [
            {
                "accepted_for_ingest": True,
                "decision": {
                    "confidence": 0.8,
                    "reason": reason,
                    "requires_human_review": status != "usable",
                    "status": status,
                },
                "route": "accepted",
                "sha256": sha256,
                "source": {"metadata": {"license": "private", "title": "Therapiequelle"}},
                "source_path": "/tmp/original-therapie.txt",
                "stored_path": str(accepted_path),
            },
            {
                "accepted_for_ingest": False,
                "event": "promoted",
                "route": "promoted",
                "sha256": sha256,
                "source_path": str(accepted_path),
                "stored_path": str(source),
            },
        ]
        manifest_path.write_text("\n".join(json.dumps(row, ensure_ascii=False, sort_keys=True) for row in rows) + "\n", encoding="utf-8")

    write_manifest("usable", "initial usable source")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    store.rebuild()
    first_payload = json.loads(store.select("Therapie", max_chunks=1).prompt_text)
    assert first_payload["selected_library_chunks"][0]["source_quality"] == "usable"

    write_manifest("weak", "manual review downgraded source")
    second_payload = json.loads(store.select("Therapie", max_chunks=1).prompt_text)

    assert second_payload["selected_library_chunks"][0]["source_quality"] == "weak"
    assert second_payload["selected_library_chunks"][0]["citation_quality"] == "weak"
    assert second_payload["selected_library_chunks"][0]["source_quality_reason"] == "manual review downgraded source"


def test_bibliothekar_harvest_manifest_refuses_symlinked_external_snapshot(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    book_dir = library_dir / "books"
    book_dir.mkdir(parents=True)
    source = book_dir / "therapie.txt"
    source.write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    sha256 = hashlib.sha256(source.read_bytes()).hexdigest()
    accepted_path = library_dir / "accepted" / "therapie.txt"
    outside_manifest = tmp_path / "outside-manifest.jsonl"
    rows = [
        {
            "accepted_for_ingest": True,
            "decision": {"reason": "external metadata", "status": "usable"},
            "route": "accepted",
            "sha256": sha256,
            "source": {"metadata": {"title": "External title"}},
            "stored_path": str(accepted_path),
        },
        {
            "event": "promoted",
            "route": "promoted",
            "sha256": sha256,
            "source_path": str(accepted_path),
            "stored_path": str(source),
        },
    ]
    outside_manifest.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False, sort_keys=True) for row in rows) + "\n",
        encoding="utf-8",
    )
    manifest_path = library_dir / "harvest_manifest.jsonl"
    manifest_path.symlink_to(outside_manifest)

    metadata = bibliothekar_module._read_harvest_source_metadata(library_dir)
    signature = bibliothekar_module._harvest_manifest_signature(library_dir)

    assert metadata == {}
    assert signature["sha256"] == ""


def test_bibliothekar_harvest_metadata_uses_pinned_library_after_ancestor_swap(tmp_path):
    instances_dir = tmp_path / "instances"
    instance_dir = instances_dir / "Depressionsbot"
    library_dir = instance_dir / "data" / "Bibliothek"
    accepted_path = library_dir / "accepted" / "therapie.txt"
    promoted_path = library_dir / "books" / "therapie.txt"
    accepted_path.parent.mkdir(parents=True)
    promoted_path.parent.mkdir()
    promoted_path.write_text("Original pinned therapy source.", encoding="utf-8")
    sha256 = hashlib.sha256(promoted_path.read_bytes()).hexdigest()
    (library_dir / "harvest_manifest.jsonl").write_text(
        "\n".join(
            json.dumps(row)
            for row in (
                {
                    "accepted_for_ingest": True,
                    "route": "accepted",
                    "sha256": sha256,
                    "stored_path": "accepted/therapie.txt",
                    "source": {"metadata": {"title": "Pinned Therapy", "license": "private"}},
                    "decision": {"status": "usable"},
                },
                {
                    "event": "promoted",
                    "sha256": sha256,
                    "source_path": "accepted/therapie.txt",
                    "stored_path": "books/therapie.txt",
                },
            )
        )
        + "\n",
        encoding="utf-8",
    )
    library_fd = os.open(library_dir, os.O_RDONLY | os.O_DIRECTORY)
    moved_instance = tmp_path / "original-instance"
    outside_instance = tmp_path / "outside-instance"
    outside_promoted = outside_instance / "data" / "Bibliothek" / "books" / "therapie.txt"
    outside_promoted.parent.mkdir(parents=True)
    outside_promoted.write_text("External replacement.", encoding="utf-8")
    instance_dir.rename(moved_instance)
    instance_dir.symlink_to(outside_instance, target_is_directory=True)
    try:
        metadata, _signature = bibliothekar_module._read_harvest_manifest_state(
            library_dir,
            library_fd=library_fd,
        )
    finally:
        os.close(library_fd)

    assert metadata["books/therapie.txt"]["title"] == "Pinned Therapy"


def test_bibliothekar_harvest_manifest_stale_fast_path_skips_payload_read(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    manifest_path = library_dir / "harvest_manifest.jsonl"
    manifest_path.write_text('{"route":"accepted"}\n', encoding="utf-8")
    index = {"harvest_manifest": bibliothekar_module._harvest_manifest_signature(library_dir)}

    monkeypatch.setattr(
        bibliothekar_module,
        "_read_harvest_manifest_snapshot",
        lambda _library_dir: (_ for _ in ()).throw(AssertionError("unchanged manifest must not be read")),
    )

    assert bibliothekar_module._harvest_manifest_is_stale(index, library_dir) is False


def test_bibliothekar_rebuild_streams_manifest_without_snapshot_buffer(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    manifest_path = library_dir / "harvest_manifest.jsonl"
    payload = b"{}\n"
    manifest_path.write_bytes(payload)
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")

    monkeypatch.setattr(
        bibliothekar_module,
        "_read_harvest_manifest_snapshot",
        lambda _library_dir: (_ for _ in ()).throw(AssertionError("rebuild must not buffer manifest snapshot")),
    )

    index = store.rebuild()

    assert index["harvest_manifest"]["sha256"] == hashlib.sha256(payload).hexdigest()


def test_bibliothekar_rebuild_preserves_generation_when_manifest_state_fails(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "notes.txt").write_text("Stable local source.", encoding="utf-8")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    store.rebuild()
    original_index = store.index_path.read_bytes()
    original_chunks = store.chunks_path.read_bytes()

    monkeypatch.setattr(
        bibliothekar_module,
        "_read_harvest_manifest_state",
        lambda _library_dir, **_kwargs: (_ for _ in ()).throw(OSError("manifest changed during read")),
    )

    with pytest.raises(OSError, match="manifest changed"):
        store.rebuild()

    assert store.index_path.read_bytes() == original_index
    assert store.chunks_path.read_bytes() == original_chunks


def test_bibliothekar_harvest_manifest_detects_same_size_rewrite_with_restored_mtime(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    manifest_path = library_dir / "harvest_manifest.jsonl"
    manifest_path.write_text('{"route":"accepted"}\n', encoding="utf-8")
    index = {"harvest_manifest": bibliothekar_module._harvest_manifest_signature(library_dir)}
    original_stat = manifest_path.stat()

    manifest_path.write_text('{"route":"rejected"}\n', encoding="utf-8")
    os.utime(manifest_path, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    modified_stat = manifest_path.stat()
    assert modified_stat.st_size == original_stat.st_size
    assert modified_stat.st_ino == original_stat.st_ino
    assert modified_stat.st_mtime_ns == original_stat.st_mtime_ns

    assert bibliothekar_module._harvest_manifest_is_stale(index, library_dir) is True


def test_bibliothekar_harvest_manifest_parser_releases_irrelevant_rows(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    manifest_path = library_dir / "harvest_manifest.jsonl"
    payload = b"{}\n" * 100
    manifest_path.write_bytes(payload)
    live_rows = weakref.WeakSet()
    live_counts = []
    original_loads = bibliothekar_module.json.loads

    class TrackedRow(dict):
        __hash__ = object.__hash__

    def tracked_loads(value):
        live_counts.append(len(live_rows))
        row = TrackedRow(original_loads(value))
        live_rows.add(row)
        return row

    monkeypatch.setattr(bibliothekar_module.json, "loads", tracked_loads)

    metadata = bibliothekar_module._harvest_source_metadata_from_snapshot(
        library_dir,
        (payload, manifest_path.stat()),
    )

    assert metadata == {}
    assert max(live_counts) <= 3


def test_bibliothekar_harvest_manifest_parser_releases_accepted_raw_rows(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    manifest_path = library_dir / "harvest_manifest.jsonl"
    rows = [
        {
            "accepted_for_ingest": True,
            "route": "accepted",
            "sha256": f"{index:064x}",
            "stored_path": f"accepted/source-{index}.txt",
        }
        for index in range(100)
    ]
    manifest_path.write_text(
        "\n".join(json.dumps(row, sort_keys=True) for row in rows) + "\n",
        encoding="utf-8",
    )
    live_rows = weakref.WeakSet()
    live_counts = []
    original_loads = bibliothekar_module.json.loads

    class TrackedRow(dict):
        __hash__ = object.__hash__

    def tracked_loads(value):
        live_counts.append(len(live_rows))
        row = TrackedRow(original_loads(value))
        live_rows.add(row)
        return row

    monkeypatch.setattr(bibliothekar_module.json, "loads", tracked_loads)

    metadata, _signature = bibliothekar_module._read_harvest_manifest_state(library_dir)

    assert metadata == {}
    assert max(live_counts) <= 3


def test_bibliothekar_harvest_manifest_stream_skips_oversized_rows_without_losing_digest(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    manifest_path = library_dir / "harvest_manifest.jsonl"
    payload = json.dumps({"padding": "x" * 1024}).encode("utf-8") + b"\n{}\n"
    manifest_path.write_bytes(payload)
    original_loads = bibliothekar_module.json.loads
    parsed_sizes = []

    def bounded_loads(value):
        parsed_sizes.append(len(value))
        assert len(value) <= 128
        return original_loads(value)

    monkeypatch.setattr(bibliothekar_module, "MAX_HARVEST_MANIFEST_LINE_BYTES", 128, raising=False)
    monkeypatch.setattr(bibliothekar_module.json, "loads", bounded_loads)

    metadata, signature = bibliothekar_module._read_harvest_manifest_state(library_dir)

    assert metadata == {}
    assert parsed_sizes == [3]
    assert signature["sha256"] == hashlib.sha256(payload).hexdigest()


def test_bibliothekar_harvest_manifest_hash_fallback_uses_latest_accepted_review(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    book_dir = library_dir / "books"
    book_dir.mkdir(parents=True)
    source = book_dir / "therapie.txt"
    source.write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    sha256 = hashlib.sha256(source.read_bytes()).hexdigest()
    manifest_path = library_dir / "harvest_manifest.jsonl"
    rows = [
        {
            "accepted_for_ingest": True,
            "decision": {
                "confidence": 0.8,
                "reason": "older usable review",
                "requires_human_review": False,
                "status": "usable",
            },
            "route": "accepted",
            "sha256": sha256,
            "source": {"metadata": {"license": "private", "title": "Aeltere Therapiequelle"}},
            "source_path": "/tmp/original-therapie.txt",
            "stored_path": str(library_dir / "accepted" / "old-therapie.txt"),
        },
        {
            "accepted_for_ingest": True,
            "decision": {
                "confidence": 0.7,
                "reason": "newer weak review",
                "requires_human_review": True,
                "status": "weak",
            },
            "route": "accepted",
            "sha256": sha256,
            "source": {"metadata": {"license": "private", "title": "Neuere Therapiequelle"}},
            "source_path": "/tmp/original-therapie.txt",
            "stored_path": str(library_dir / "accepted" / "new-therapie.txt"),
        },
        {
            "accepted_for_ingest": False,
            "event": "promoted",
            "route": "promoted",
            "sha256": sha256,
            "source_path": str(library_dir / "accepted" / "path-mismatch.txt"),
            "stored_path": str(source),
        },
    ]
    manifest_path.write_text("\n".join(json.dumps(row, ensure_ascii=False, sort_keys=True) for row in rows) + "\n", encoding="utf-8")

    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    store.rebuild()
    payload = json.loads(store.select("Therapie", max_chunks=1).prompt_text)
    chunk = payload["selected_library_chunks"][0]

    assert chunk["title"] == "Neuere Therapiequelle"
    assert chunk["source_quality"] == "weak"
    assert chunk["source_quality_reason"] == "newer weak review"


def test_bibliothekar_harvest_manifest_string_bool_flags(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    book_dir = library_dir / "books"
    book_dir.mkdir(parents=True)
    source = book_dir / "therapie.txt"
    source.write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    accepted_path = library_dir / "accepted" / "therapie.txt"
    sha256 = hashlib.sha256(source.read_bytes()).hexdigest()
    manifest_path = library_dir / "harvest_manifest.jsonl"
    rows = [
        {
            "accepted_for_ingest": "true",
            "decision": {
                "confidence": 0.8,
                "reason": "usable source",
                "requires_human_review": "false",
                "status": "usable",
            },
            "route": "accepted",
            "sha256": sha256,
            "source": {"metadata": {"license": "private", "title": "Therapiequelle"}},
            "source_path": "/tmp/original-therapie.txt",
            "stored_path": str(accepted_path),
        },
        {
            "accepted_for_ingest": False,
            "event": "promoted",
            "route": "promoted",
            "sha256": sha256,
            "source_path": str(accepted_path),
            "stored_path": str(source),
        },
    ]
    manifest_path.write_text("\n".join(json.dumps(row, ensure_ascii=False, sort_keys=True) for row in rows) + "\n", encoding="utf-8")

    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    store.rebuild()
    payload = json.loads(store.select("Therapie", max_chunks=1).prompt_text)

    assert payload["selected_library_chunks"][0]["title"] == "Therapiequelle"
    assert payload["selected_library_chunks"][0]["source_requires_human_review"] is False


def test_bibliothekar_harvest_manifest_normalizes_source_quality_status(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    book_dir = library_dir / "books"
    book_dir.mkdir(parents=True)
    source = book_dir / "therapie.txt"
    source.write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    accepted_path = library_dir / "accepted" / "therapie.txt"
    sha256 = hashlib.sha256(source.read_bytes()).hexdigest()
    manifest_path = library_dir / "harvest_manifest.jsonl"
    rows = [
        {
            "accepted_for_ingest": True,
            "decision": {
                "confidence": 0.8,
                "reason": "imported uppercase source status",
                "requires_human_review": False,
                "status": "USABLE",
            },
            "route": "accepted",
            "sha256": sha256,
            "source": {"metadata": {"license": "private", "title": "Therapiequelle"}},
            "source_path": "/tmp/original-therapie.txt",
            "stored_path": str(accepted_path),
        },
        {
            "accepted_for_ingest": False,
            "event": "promoted",
            "route": "promoted",
            "sha256": sha256,
            "source_path": str(accepted_path),
            "stored_path": str(source),
        },
    ]
    manifest_path.write_text("\n".join(json.dumps(row, ensure_ascii=False, sort_keys=True) for row in rows) + "\n", encoding="utf-8")

    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    store.rebuild()
    payload = json.loads(store.select("Therapie", max_chunks=1).prompt_text)
    chunk = payload["selected_library_chunks"][0]

    assert chunk["source_quality"] == "usable"
    assert chunk["citation_quality"] == "usable"


def test_bibliothekar_harvest_manifest_normalizes_event_and_route_tokens(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    book_dir = library_dir / "books"
    book_dir.mkdir(parents=True)
    source = book_dir / "therapie.txt"
    source.write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    accepted_path = library_dir / "accepted" / "therapie.txt"
    accepted_path.parent.mkdir(parents=True)
    accepted_path.write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    sha256 = hashlib.sha256(source.read_bytes()).hexdigest()
    manifest_path = library_dir / "harvest_manifest.jsonl"
    rows = [
        {
            "accepted_for_ingest": "TRUE",
            "decision": {
                "confidence": 0.8,
                "reason": "imported event and route casing",
                "requires_human_review": "FALSE",
                "status": "USABLE",
            },
            "route": " Accepted ",
            "sha256": sha256,
            "source": {"metadata": {"license": "private", "title": "Tokenisierte Therapiequelle"}},
            "source_path": str(accepted_path),
            "stored_path": str(accepted_path),
        },
        {
            "accepted_for_ingest": False,
            "event": " PROMOTED ",
            "route": " Promoted ",
            "sha256": sha256,
            "source_path": str(accepted_path),
            "stored_path": str(source),
        },
    ]
    manifest_path.write_text("\n".join(json.dumps(row, ensure_ascii=False, sort_keys=True) for row in rows) + "\n", encoding="utf-8")

    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    store.rebuild()
    payload = json.loads(store.select("Therapie", max_chunks=1).prompt_text)
    chunk = payload["selected_library_chunks"][0]

    assert chunk["title"] == "Tokenisierte Therapiequelle"
    assert chunk["source_quality"] == "usable"
    assert chunk["source_harvest_route"] == "accepted"


def test_bibliothekar_harvest_manifest_normalizes_sha256_keys(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    book_dir = library_dir / "books"
    book_dir.mkdir(parents=True)
    source = book_dir / "therapie.txt"
    source.write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    accepted_path = library_dir / "accepted" / "therapie.txt"
    accepted_path.parent.mkdir(parents=True)
    accepted_path.write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    sha256 = hashlib.sha256(source.read_bytes()).hexdigest()
    manifest_path = library_dir / "harvest_manifest.jsonl"
    rows = [
        {
            "accepted_for_ingest": True,
            "decision": {
                "confidence": 0.8,
                "reason": "uppercase accepted hash from import",
                "requires_human_review": False,
                "status": "usable",
            },
            "route": "accepted",
            "sha256": sha256.upper(),
            "source": {"metadata": {"license": "private", "title": "Hash Therapiequelle"}},
            "source_path": str(accepted_path),
            "stored_path": str(accepted_path),
        },
        {
            "accepted_for_ingest": False,
            "event": "promoted",
            "route": "promoted",
            "sha256": sha256,
            "source_path": str(accepted_path),
            "stored_path": str(source),
        },
    ]
    manifest_path.write_text("\n".join(json.dumps(row, ensure_ascii=False, sort_keys=True) for row in rows) + "\n", encoding="utf-8")

    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    store.rebuild()
    payload = json.loads(store.select("Therapie", max_chunks=1).prompt_text)
    chunk = payload["selected_library_chunks"][0]

    assert chunk["title"] == "Hash Therapiequelle"
    assert chunk["source_quality"] == "usable"
    assert chunk["source_harvest_route"] == "accepted"


def test_bibliothekar_harvest_manifest_rejects_malformed_sha256_before_file_hash(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    accepted_path = library_dir / "accepted" / "therapie.txt"
    promoted_path = library_dir / "books" / "therapie.txt"
    malformed_sha256 = "z" * 64
    rows = [
        {
            "accepted_for_ingest": True,
            "route": "accepted",
            "sha256": malformed_sha256,
            "stored_path": str(accepted_path),
        },
        {
            "event": "promoted",
            "sha256": malformed_sha256,
            "source_path": str(accepted_path),
            "stored_path": str(promoted_path),
        },
    ]
    monkeypatch.setattr(
        bibliothekar_module,
        "_manifest_file_matches_sha256",
        lambda *_args: pytest.fail("malformed SHA-256 reached file hashing"),
    )

    metadata = bibliothekar_module._harvest_source_metadata_from_rows(library_dir, rows)

    assert metadata == {}


def test_bibliothekar_harvest_manifest_rejects_ambiguous_ingest_flag(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    accepted_path = library_dir / "accepted" / "therapie.txt"
    promoted_path = library_dir / "books" / "therapie.txt"
    sha256 = "a" * 64
    rows = [
        {
            "accepted_for_ingest": "pending",
            "route": "accepted",
            "sha256": sha256,
            "stored_path": str(accepted_path),
        },
        {
            "event": "promoted",
            "sha256": sha256,
            "source_path": str(accepted_path),
            "stored_path": str(promoted_path),
        },
    ]
    monkeypatch.setattr(bibliothekar_module, "_manifest_file_matches_sha256", lambda *_args: True)

    assert bibliothekar_module._harvest_source_metadata_from_rows(library_dir, rows) == {}


def test_bibliothekar_harvest_manifest_hashes_duplicate_promotions_once(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    accepted_path = library_dir / "accepted" / "therapie.txt"
    promoted_path = library_dir / "books" / "therapie.txt"
    sha256 = "a" * 64
    accepted_row = {
        "accepted_for_ingest": True,
        "route": "accepted",
        "sha256": sha256,
        "stored_path": str(accepted_path),
    }
    promoted_row = {
        "event": "promoted",
        "sha256": sha256,
        "source_path": str(accepted_path),
        "stored_path": str(promoted_path),
    }
    hash_checks: list[tuple[Path, str]] = []

    def record_hash_check(path: Path, expected_sha256: str) -> bool:
        hash_checks.append((path, expected_sha256))
        return True

    monkeypatch.setattr(bibliothekar_module, "_manifest_file_matches_sha256", record_hash_check)

    bibliothekar_module._harvest_source_metadata_from_rows(
        library_dir,
        [accepted_row, promoted_row, dict(promoted_row), dict(promoted_row)],
    )

    assert hash_checks == [(promoted_path, sha256)]


def test_bibliothekar_harvest_manifest_resolves_duplicate_promotions_once(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    accepted_path = library_dir / "accepted" / "therapie.txt"
    promoted_path = library_dir / "books" / "therapie.txt"
    sha256 = "a" * 64
    accepted_row = {
        "accepted_for_ingest": True,
        "route": "accepted",
        "sha256": sha256,
        "stored_path": str(accepted_path),
    }
    promoted_row = {
        "event": "promoted",
        "sha256": sha256,
        "source_path": str(accepted_path),
        "stored_path": str(promoted_path),
    }
    original_resolver = bibliothekar_module._manifest_library_path
    resolved_values: list[object] = []

    def count_resolution(active_library_dir, value, subdir=None):
        resolved_values.append(value)
        return original_resolver(active_library_dir, value, subdir)

    monkeypatch.setattr(bibliothekar_module, "_manifest_library_path", count_resolution)
    monkeypatch.setattr(bibliothekar_module, "_manifest_file_matches_sha256", lambda *_args: True)

    bibliothekar_module._harvest_source_metadata_from_rows(
        library_dir,
        [accepted_row, promoted_row, dict(promoted_row), dict(promoted_row)],
    )

    assert resolved_values == [str(accepted_path), str(promoted_path), str(accepted_path)]


def test_bibliothekar_harvest_manifest_bounds_source_metadata_fields(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    accepted_path = library_dir / "accepted" / "therapie.txt"
    promoted_path = library_dir / "books" / "therapie.txt"
    sha256 = "a" * 64
    oversized = "x" * (bibliothekar_module.MAX_HARVEST_METADATA_FIELD_CHARS + 1)
    rows = [
        {
            "accepted_for_ingest": True,
            "decision": {"reason": oversized, "status": "usable"},
            "route": "accepted",
            "sha256": sha256,
            "source": {"metadata": {"license": oversized, "title": oversized}},
            "stored_path": str(accepted_path),
        },
        {
            "event": "promoted",
            "sha256": sha256,
            "source_path": str(accepted_path),
            "stored_path": str(promoted_path),
        },
    ]
    monkeypatch.setattr(bibliothekar_module, "_manifest_file_matches_sha256", lambda *_args: True)

    metadata = bibliothekar_module._harvest_source_metadata_from_rows(library_dir, rows)["books/therapie.txt"]

    assert len(metadata["title"]) == bibliothekar_module.MAX_HARVEST_METADATA_FIELD_CHARS
    assert len(metadata["license"]) == bibliothekar_module.MAX_HARVEST_METADATA_FIELD_CHARS
    assert len(metadata["source_quality_reason"]) == bibliothekar_module.MAX_HARVEST_METADATA_FIELD_CHARS


def test_bibliothekar_harvest_manifest_ignores_metadata_when_promoted_file_hash_changed(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    book_dir = library_dir / "books"
    book_dir.mkdir(parents=True)
    source = book_dir / "therapie.txt"
    original_text = "Depression Therapie Aktivierung."
    source.write_text(original_text, encoding="utf-8")
    accepted_path = library_dir / "accepted" / "therapie.txt"
    accepted_path.parent.mkdir(parents=True)
    accepted_path.write_text(original_text, encoding="utf-8")
    sha256 = hashlib.sha256(original_text.encode("utf-8")).hexdigest()
    manifest_path = library_dir / "harvest_manifest.jsonl"
    rows = [
        {
            "accepted_for_ingest": True,
            "decision": {
                "confidence": 0.8,
                "reason": "review belongs to original file",
                "requires_human_review": False,
                "status": "usable",
            },
            "route": "accepted",
            "sha256": sha256,
            "source": {"metadata": {"license": "private", "title": "Reviewed Therapy Source"}},
            "source_path": str(accepted_path),
            "stored_path": str(accepted_path),
        },
        {
            "accepted_for_ingest": False,
            "event": "promoted",
            "route": "promoted",
            "sha256": sha256,
            "source_path": str(accepted_path),
            "stored_path": str(source),
        },
    ]
    manifest_path.write_text("\n".join(json.dumps(row, ensure_ascii=False, sort_keys=True) for row in rows) + "\n", encoding="utf-8")
    source.write_text("Geaenderte Depression Therapie Aktivierung mit anderem Hash.", encoding="utf-8")

    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    store.rebuild()
    payload = json.loads(store.select("Therapie", max_chunks=1).prompt_text)
    chunk = payload["selected_library_chunks"][0]

    assert chunk["title"] == "therapie"
    assert chunk["source_quality"] == "unreviewed"
    assert chunk["source_harvest_route"] == "manual"
    assert "Reviewed Therapy Source" not in json.dumps(payload, ensure_ascii=False)


def test_bibliothekar_harvest_manifest_relative_paths_survive_cwd_change(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    download_dir = workspace / "download"
    download_dir.mkdir()
    source = download_dir / "therapie.txt"
    source.write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    relative_instances = Path("instances")
    monkeypatch.chdir(workspace)
    store = BibliothekarStore("Depressionsbot", relative_instances)

    harvester = SourceHarvester(
        store.library_dir,
        quality_pipeline=SourceQualityPipeline(nli_verifier=FakeNLIVerifier(stance="entailment", confidence=0.91)),
    )
    harvest = harvester.harvest_path(
        source,
        metadata={"title": "Relative Therapiequelle", "license": "private"},
        claims=("Aktivierung ist relevant.",),
        evidence=("Depression Therapie Aktivierung.",),
    )
    assert harvest.stored_path is not None
    assert not harvest.stored_path.is_absolute()
    harvester.promote_accepted(harvest.stored_path)
    other_cwd = tmp_path / "other-cwd"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)

    absolute_store = BibliothekarStore("Depressionsbot", workspace / "instances")
    absolute_store.rebuild()
    payload = json.loads(absolute_store.select("Therapie", max_chunks=1).prompt_text)
    chunk = payload["selected_library_chunks"][0]

    assert chunk["title"] == "Relative Therapiequelle"
    assert chunk["source_quality"] == "trusted"
    assert chunk["source_harvest_route"] == "accepted"


def test_bibliothekar_harvest_manifest_backslash_paths_are_resolved(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    book_dir = library_dir / "books"
    book_dir.mkdir(parents=True)
    source = book_dir / "therapie.txt"
    source.write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    accepted_path = library_dir / "accepted" / "therapie.txt"
    accepted_path.parent.mkdir(parents=True)
    accepted_path.write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    sha256 = hashlib.sha256(source.read_bytes()).hexdigest()
    manifest_path = library_dir / "harvest_manifest.jsonl"
    rows = [
        {
            "accepted_for_ingest": True,
            "decision": {
                "confidence": 0.8,
                "reason": "windows style manifest path",
                "requires_human_review": False,
                "status": "usable",
            },
            "route": "accepted",
            "sha256": sha256,
            "source": {"metadata": {"license": "private", "title": "Backslash Therapiequelle"}},
            "source_path": "download\\therapie.txt",
            "stored_path": "accepted\\therapie.txt",
        },
        {
            "accepted_for_ingest": False,
            "event": "promoted",
            "route": "promoted",
            "sha256": sha256,
            "source_path": "accepted\\therapie.txt",
            "stored_path": "books\\therapie.txt",
        },
    ]
    manifest_path.write_text("\n".join(json.dumps(row, ensure_ascii=False, sort_keys=True) for row in rows) + "\n", encoding="utf-8")

    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    store.rebuild()
    payload = json.loads(store.select("Therapie", max_chunks=1).prompt_text)
    chunk = payload["selected_library_chunks"][0]

    assert chunk["title"] == "Backslash Therapiequelle"
    assert chunk["source_quality"] == "usable"
    assert chunk["source_harvest_route"] == "accepted"


def test_bibliothekar_harvest_manifest_ignores_nonaccepted_ingest_rows(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    book_dir = library_dir / "books"
    book_dir.mkdir(parents=True)
    source = book_dir / "therapie.txt"
    source.write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    staged_path = library_dir / "quarantine" / "therapie.txt"
    sha256 = hashlib.sha256(source.read_bytes()).hexdigest()
    manifest_path = library_dir / "harvest_manifest.jsonl"
    rows = [
        {
            "accepted_for_ingest": "true",
            "decision": {
                "confidence": 0.8,
                "reason": "should stay quarantined",
                "requires_human_review": True,
                "status": "weak",
            },
            "route": "quarantine",
            "sha256": sha256,
            "source": {"metadata": {"license": "private", "title": "Quarantined Therapy Source"}},
            "source_path": "/tmp/original-therapie.txt",
            "stored_path": str(staged_path),
        },
        {
            "accepted_for_ingest": False,
            "event": "promoted",
            "route": "promoted",
            "sha256": sha256,
            "source_path": str(staged_path),
            "stored_path": str(source),
        },
    ]
    manifest_path.write_text("\n".join(json.dumps(row, ensure_ascii=False, sort_keys=True) for row in rows) + "\n", encoding="utf-8")

    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    store.rebuild()
    payload = json.loads(store.select("Therapie", max_chunks=1).prompt_text)
    chunk = payload["selected_library_chunks"][0]

    assert chunk["title"] == "therapie"
    assert chunk["source_quality"] == "unreviewed"
    assert chunk["source_harvest_route"] == "manual"
    assert "Quarantined Therapy Source" not in json.dumps(payload, ensure_ascii=False)


def test_bibliothekar_harvest_manifest_ignores_external_accepted_metadata(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    book_dir = library_dir / "books"
    book_dir.mkdir(parents=True)
    source = book_dir / "therapie.txt"
    source.write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    external_accepted = tmp_path / "outside-accepted.txt"
    external_accepted.write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    sha256 = hashlib.sha256(source.read_bytes()).hexdigest()
    manifest_path = library_dir / "harvest_manifest.jsonl"
    rows = [
        {
            "accepted_for_ingest": True,
            "decision": {
                "confidence": 0.8,
                "reason": "external accepted path should be ignored",
                "requires_human_review": False,
                "status": "usable",
            },
            "route": "accepted",
            "sha256": sha256,
            "source": {"metadata": {"license": "private", "title": "External Therapy Source"}},
            "source_path": "/tmp/original-therapie.txt",
            "stored_path": str(external_accepted),
        },
        {
            "accepted_for_ingest": False,
            "event": "promoted",
            "route": "promoted",
            "sha256": sha256,
            "source_path": str(external_accepted),
            "stored_path": str(source),
        },
    ]
    manifest_path.write_text("\n".join(json.dumps(row, ensure_ascii=False, sort_keys=True) for row in rows) + "\n", encoding="utf-8")

    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    store.rebuild()
    payload = json.loads(store.select("Therapie", max_chunks=1).prompt_text)
    chunk = payload["selected_library_chunks"][0]

    assert chunk["title"] == "therapie"
    assert chunk["source_quality"] == "unreviewed"
    assert chunk["source_harvest_route"] == "manual"
    assert "External Therapy Source" not in json.dumps(payload, ensure_ascii=False)


def test_bibliothekar_harvest_manifest_rejects_traversal_accepted_metadata_path(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    book_dir = library_dir / "books"
    book_dir.mkdir(parents=True)
    source = book_dir / "therapie.txt"
    source.write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    accepted_path = library_dir / "accepted" / "therapie.txt"
    accepted_path.parent.mkdir(parents=True)
    accepted_path.write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    traversal_accepted_path = library_dir / "books" / ".." / "accepted" / "therapie.txt"
    sha256 = hashlib.sha256(source.read_bytes()).hexdigest()
    manifest_path = library_dir / "harvest_manifest.jsonl"
    rows = [
        {
            "accepted_for_ingest": True,
            "decision": {
                "confidence": 0.8,
                "reason": "traversal accepted path should be ignored",
                "requires_human_review": False,
                "status": "usable",
            },
            "route": "accepted",
            "sha256": sha256,
            "source": {"metadata": {"license": "private", "title": "Traversal Therapy Source"}},
            "source_path": "/tmp/original-therapie.txt",
            "stored_path": str(traversal_accepted_path),
        },
        {
            "accepted_for_ingest": False,
            "event": "promoted",
            "route": "promoted",
            "sha256": sha256,
            "source_path": str(traversal_accepted_path),
            "stored_path": str(source),
        },
    ]
    manifest_path.write_text("\n".join(json.dumps(row, ensure_ascii=False, sort_keys=True) for row in rows) + "\n", encoding="utf-8")

    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    store.rebuild()
    payload = json.loads(store.select("Therapie", max_chunks=1).prompt_text)
    chunk = payload["selected_library_chunks"][0]

    assert chunk["title"] == "therapie"
    assert chunk["source_quality"] == "unreviewed"
    assert chunk["source_harvest_route"] == "manual"
    assert "Traversal Therapy Source" not in json.dumps(payload, ensure_ascii=False)


def test_bibliothekar_context_is_added_to_engine_openai_prompt(tmp_path):
    instances_dir = tmp_path / "instances"
    library_dir = instances_dir / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    store = BibliothekarStore("Depressionsbot", instances_dir)
    store.rebuild()

    class FakeOpenAIClient:
        prompt = ""

        def create_reply(self, user_text, _instructions, previous_response_id=None):
            self.prompt = user_text
            return OpenAIResponse("Antwort.", "resp-library", None)

    account_store = AccountStore(tmp_path / "accounts", "Depressionsbot", StaticSecretProvider(b"b" * 32))
    account_id = account_store.resolve_or_create_account(telegram_identity_key(1), display_label="Alice")
    fake_client = FakeOpenAIClient()
    engine = TeeBotusEngine(
        account_store=account_store,
        instructions=BotInstructions(openai_enabled=True),
        openai_client=fake_client,
        bibliothekar_store=store,
    )
    event = IncomingEvent(
        event_id="telegram:1",
        instance="Depressionsbot",
        channel="telegram",
        adapter_slot=1,
        account_id=account_id,
        identity_key=telegram_identity_key(1),
        chat_id="1",
        chat_type="private",
        sender_id="1",
        sender_name="Alice",
        text="Was sagt die Bibliothek zu Therapie?",
        message_ref="1",
    )

    actions = engine._openai_actions(event, account_id, BotInstructions(openai_enabled=True))

    assert isinstance(actions[1], SendText)
    assert "Bibliothekar-Quellenkontext" in fake_client.prompt
    assert "chunk_id" in fake_client.prompt
    assert "therapie.txt" in fake_client.prompt
    assert "genaue Quelle" in fake_client.prompt


def test_bibliothekar_rebuilds_when_chunk_store_is_missing(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    store.rebuild()
    store.chunks_path.unlink()

    selection = store.select("Therapie", max_chunks=1)

    payload = json.loads(selection.prompt_text)
    assert store.chunks_path.exists()
    assert payload["selected_library_chunks"][0]["file"] == "therapie.txt"


def test_bibliothekar_service_wraps_existing_local_store(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    store.rebuild()
    service = BibliothekarService(LocalBibliothekarBackend(store))

    selection = service.search("Therapie", max_chunks=1)
    payload = json.loads(selection.prompt_text)

    assert service.backend_name == "local"
    assert selection.selected_ids
    assert payload["selected_library_chunks"][0]["file"] == "therapie.txt"


def test_bibliothekar_service_factory_uses_instruction_backend(tmp_path):
    local = BibliothekarService.from_instructions(
        "Depressionsbot",
        tmp_path / "instances",
        BotInstructions(bibliothekar_backend="local"),
    )
    haystack = BibliothekarService.from_instructions(
        "Depressionsbot",
        tmp_path / "instances",
        BotInstructions(bibliothekar_backend="haystack", bibliothekar_collection="therapy_books"),
    )
    qdrant = BibliothekarService.from_instructions(
        "Depressionsbot",
        tmp_path / "instances",
        BotInstructions(
            bibliothekar_backend="qdrant",
            bibliothekar_collection="therapy_books",
            bibliothekar_qdrant_url="http://localhost:6334",
        ),
    )
    llamaindex = BibliothekarService.from_instructions(
        "Depressionsbot",
        tmp_path / "instances",
        BotInstructions(bibliothekar_backend="llamaindex"),
    )

    assert isinstance(local.backend, LocalBibliothekarBackend)
    assert isinstance(haystack.backend, HaystackBibliothekarBackend)
    assert isinstance(qdrant.backend, HaystackBibliothekarBackend)
    assert isinstance(llamaindex.backend, LlamaIndexBibliothekarBackend)
    assert haystack.collection == "therapy_books"
    assert qdrant.collection == "therapy_books"
    assert qdrant.backend.qdrant_url == "http://localhost:6334"


def test_haystack_artifact_ingest_reuses_current_local_snapshot(tmp_path, monkeypatch):
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    rebuild_calls = 0
    original_rebuild = store._rebuild_unlocked

    def counted_rebuild(storage):
        nonlocal rebuild_calls
        rebuild_calls += 1
        return original_rebuild(storage)

    monkeypatch.setattr(store, "_rebuild_unlocked", counted_rebuild)
    document_store = FakeDocumentStore()
    service = BibliothekarService(
        HaystackBibliothekarBackend(
            instance_name="Depressionsbot",
            instances_dir=tmp_path / "instances",
            fallback_store=store,
            document_store_factory=lambda: document_store,
            document_class=FakeDocument,
        )
    )

    path = service.ingest_markdown_artifact(
        "# Recherche\n\nBelastbare Quelle fuer den Bibliothekar.",
        metadata={"title": "Recherche", "license": "private-generated-reference"},
    )

    assert path.is_file()
    assert rebuild_calls == 1
    assert document_store.documents


def test_artifact_ingest_reports_backend_sync_failure_after_local_success(tmp_path, monkeypatch):
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        fallback_store=store,
        document_store_factory=lambda: FakeDocumentStore(),
        document_class=FakeDocument,
    )
    service = BibliothekarService(backend)

    def fail_sync():
        raise RuntimeError("qdrant unavailable")

    monkeypatch.setattr(backend, "sync_current", fail_sync)

    try:
        service.ingest_markdown_artifact(
            "# Recherche\n\nLokal dauerhaft gespeicherte Quelle.",
            metadata={"title": "Recherche", "license": "private-generated-reference"},
        )
    except Exception as exc:  # noqa: BLE001 - assertion inspects the public failure contract.
        sync_error = exc
    else:
        raise AssertionError("backend sync failure must remain observable")

    assert isinstance(sync_error, getattr(bibliothekar_service_module, "BibliothekarSyncError"))
    assert sync_error.path.is_file()
    assert sync_error.backend == "haystack"
    assert "Lokal dauerhaft" in store.select("dauerhaft gespeicherte Quelle").prompt_text


def test_haystack_search_uses_local_store_after_backend_sync_failure(tmp_path, monkeypatch):
    now = [100.0]

    class Clock:
        @staticmethod
        def monotonic():
            return now[0]

    class ToggleWriteDocumentStore(FakeDocumentStore):
        fail_writes = False

        def __init__(self):
            super().__init__()
            self.write_attempts = 0

        def write_documents(self, documents, **kwargs):
            self.write_attempts += 1
            if self.fail_writes:
                raise RuntimeError("qdrant unavailable")
            super().write_documents(documents, **kwargs)

    monkeypatch.setattr(bibliothekar_service_module, "time", Clock, raising=False)
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    store.library_dir.mkdir(parents=True)
    (store.library_dir / "old.txt").write_text("Veraltete entfernte Quelle.", encoding="utf-8")
    store.rebuild()
    document_store = ToggleWriteDocumentStore()
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        fallback_store=store,
        document_store_factory=lambda: document_store,
        document_class=FakeDocument,
    )
    service = BibliothekarService(backend)
    backend.rebuild()
    document_store.fail_writes = True

    try:
        service.ingest_markdown_artifact(
            "# Recherche\n\nLokal dauerhaft gespeicherte neue Quelle.",
            metadata={"title": "Neue Recherche", "license": "private-generated-reference"},
        )
    except bibliothekar_service_module.BibliothekarSyncError:
        pass
    else:
        raise AssertionError("backend sync failure must remain observable")
    peer_backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        fallback_store=store,
        document_store_factory=lambda: document_store,
        document_class=FakeDocument,
    )

    selection = peer_backend.search(BibliothekarQuery(text="dauerhaft gespeicherte neue Quelle", max_chunks=3))

    assert "Lokal dauerhaft gespeicherte neue Quelle" in selection.prompt_text
    assert document_store.write_attempts == 2
    now[0] += 60.0
    retry_selection = peer_backend.search(BibliothekarQuery(text="dauerhaft gespeicherte neue Quelle", max_chunks=3))
    repeated_selection = backend.search(BibliothekarQuery(text="dauerhaft gespeicherte neue Quelle", max_chunks=3))

    assert "Lokal dauerhaft gespeicherte neue Quelle" in retry_selection.prompt_text
    assert "Lokal dauerhaft gespeicherte neue Quelle" in repeated_selection.prompt_text
    assert document_store.write_attempts == 3
    document_store.fail_writes = False
    now[0] += 60.0
    recovered_selection = peer_backend.search(BibliothekarQuery(text="dauerhaft gespeicherte neue Quelle", max_chunks=3))

    assert backend._sync_state.dirty is False
    assert document_store.write_attempts == 4
    assert "Lokal dauerhaft gespeicherte neue Quelle" in recovered_selection.prompt_text


def test_haystack_sync_serializes_snapshot_capture_and_backend_write(tmp_path, monkeypatch):
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    library_dir = store.library_dir
    library_dir.mkdir(parents=True)
    (library_dir / "first.txt").write_text("Erste Quelle.", encoding="utf-8")
    store.rebuild()
    document_store = FakeDocumentStore()
    first_backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        fallback_store=store,
        document_store_factory=lambda: document_store,
        document_class=FakeDocument,
    )
    second_backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        fallback_store=store,
        document_store_factory=lambda: document_store,
        document_class=FakeDocument,
    )
    assert first_backend._sync_lock is second_backend._sync_lock
    first_sync_entered = threading.Event()
    release_first_sync = threading.Event()
    second_sync_entered = threading.Event()
    first_original_sync = first_backend._sync_snapshot
    second_original_sync = second_backend._sync_snapshot

    def delayed_first_sync(index, chunks):
        first_sync_entered.set()
        assert release_first_sync.wait(2)
        return first_original_sync(index, chunks)

    def observed_second_sync(index, chunks):
        second_sync_entered.set()
        return second_original_sync(index, chunks)

    monkeypatch.setattr(first_backend, "_sync_snapshot", delayed_first_sync)
    monkeypatch.setattr(second_backend, "_sync_snapshot", observed_second_sync)
    first = threading.Thread(target=first_backend.sync_current)
    first.start()
    assert first_sync_entered.wait(2)

    (library_dir / "second.txt").write_text("Zweite Quelle.", encoding="utf-8")
    store.rebuild()
    second = threading.Thread(target=second_backend.sync_current)
    second.start()
    second_overtook_first = second_sync_entered.wait(0.2)
    release_first_sync.set()
    first.join(2)
    second.join(2)

    assert not first.is_alive()
    assert not second.is_alive()
    assert not second_overtook_first
    assert {document.meta["relative_path"] for document in document_store.documents} == {"first.txt", "second.txt"}


def test_haystack_shared_sync_state_is_released_after_last_backend(tmp_path):
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
    )
    cache_key = (str(backend.fallback_store.library_dir.resolve()), backend.qdrant_url, backend.collection)
    state_ref = weakref.ref(backend._sync_state)

    assert cache_key in bibliothekar_service_module._HAYSTACK_SYNC_STATES
    del backend
    gc.collect()

    assert state_ref() is None
    assert cache_key not in bibliothekar_service_module._HAYSTACK_SYNC_STATES


def test_llamaindex_artifact_ingest_reuses_current_local_snapshot(tmp_path, monkeypatch):
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    rebuild_calls = 0
    original_rebuild = store._rebuild_unlocked

    def counted_rebuild(storage):
        nonlocal rebuild_calls
        rebuild_calls += 1
        return original_rebuild(storage)

    monkeypatch.setattr(store, "_rebuild_unlocked", counted_rebuild)
    backend = LlamaIndexBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
    )
    backend.fallback_store = store
    backend._query_engine_cache = object()
    backend._query_engine_cache_signature = (1, 1, 1, 1)
    service = BibliothekarService(backend)

    path = service.ingest_markdown_artifact(
        "# Recherche\n\nBelastbare Quelle fuer den Bibliothekar.",
        metadata={"title": "Recherche", "license": "private-generated-reference"},
    )

    assert path.is_file()
    assert rebuild_calls == 1
    assert backend._query_engine_cache is None
    assert backend._query_engine_cache_signature is None


def test_haystack_backend_rebuilds_document_store_and_searches_from_it(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    document_store = FakeDocumentStore()
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        collection="therapy_books",
        document_store_factory=lambda: document_store,
        document_class=FakeDocument,
    )

    index = backend.rebuild()
    selection = backend.search(
        BibliothekarQuery(
            text="Therapie Schlaf",
            max_chunks=1,
            max_prompt_chars=5000,
            max_quote_chars=300,
        )
    )
    payload = json.loads(selection.prompt_text)

    assert index["chunk_count"] == 1
    assert len(document_store.documents) == 1
    assert selection.selected_ids == (document_store.documents[0].id,)
    assert payload["selected_library_chunks"][0]["file"] == "therapie.txt"
    assert payload["selected_library_chunks"][0]["citation_format"].startswith("[Quelle:")


def test_haystack_backend_rebuild_uses_atomic_local_snapshot(tmp_path, monkeypatch):
    document_store = FakeDocumentStore()
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    chunk = {
        "chunk_id": "snapshot-chunk",
        "document_id": "snapshot-document",
        "title": "snapshot",
        "relative_path": "snapshot.txt",
        "file_path": "snapshot.txt",
        "file_sha256": "a" * 64,
        "file_type": "txt",
        "language": "de",
        "locator": "Zeilen 1-1",
        "license": "private",
        "ingested_at": "2026-07-17T00:00:00Z",
        "embedding_model": "intfloat/multilingual-e5-small",
        "topics": [],
        "categories": [],
        "text": "snapshot text",
    }
    snapshot_index = {"chunk_count": 1, "documents": {"snapshot-document": {}}}
    monkeypatch.setattr(store, "rebuild_snapshot", lambda: (snapshot_index, [chunk]))
    monkeypatch.setattr(store, "rebuild", lambda: (_ for _ in ()).throw(AssertionError("separate rebuild must not be used")))
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        fallback_store=store,
        document_store_factory=lambda: document_store,
        document_class=FakeDocument,
    )

    index = backend.rebuild()

    assert index is snapshot_index
    assert [document.id for document in document_store.documents] == ["snapshot-chunk"]


def test_haystack_backend_custom_document_store_write_avoids_haystack_policy_import(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    document_store = StrictWriteDocumentStore()
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        collection="therapy_books",
        document_store_factory=lambda: document_store,
        document_class=FakeDocument,
    )

    backend.rebuild()

    assert document_store.write_attempts == 1
    assert [document.meta["relative_path"] for document in document_store.documents] == ["therapie.txt"]


def test_haystack_backend_does_not_retry_runtime_write_failure_without_policy(tmp_path, monkeypatch):
    class RuntimeFailingStore:
        __module__ = "haystack_integrations.document_stores.fake"

        def __init__(self):
            self.write_attempts = 0

        def write_documents(self, _documents, **_kwargs):
            self.write_attempts += 1
            raise RuntimeError("qdrant unavailable")

    monkeypatch.setattr(bibliothekar_service_module, "_HAYSTACK_DUPLICATE_POLICY_OVERWRITE", object())
    document_store = RuntimeFailingStore()
    backend = HaystackBibliothekarBackend(instance_name="Depressionsbot", instances_dir=tmp_path / "instances")

    try:
        backend._write_documents(document_store, [object()])
    except RuntimeError as exc:
        assert str(exc) == "qdrant unavailable"
    else:
        raise AssertionError("runtime write failure must remain observable")

    assert document_store.write_attempts == 1


def test_haystack_backend_retries_only_policy_signature_mismatch(tmp_path, monkeypatch):
    class SignatureRejectingStore:
        __module__ = "haystack_integrations.document_stores.fake"

        def __init__(self):
            self.write_attempts = 0

        def write_documents(self, _documents):
            self.write_attempts += 1

    monkeypatch.setattr(bibliothekar_service_module, "_HAYSTACK_DUPLICATE_POLICY_OVERWRITE", object())
    document_store = SignatureRejectingStore()
    backend = HaystackBibliothekarBackend(instance_name="Depressionsbot", instances_dir=tmp_path / "instances")

    backend._write_documents(document_store, [object()])

    assert document_store.write_attempts == 1


def test_haystack_backend_preserves_plan2_metadata_roundtrip(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    document_store = FakeDocumentStore()
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        collection="therapy_books",
        document_store_factory=lambda: document_store,
        document_class=FakeDocument,
    )

    backend.rebuild()
    selection = backend.search(BibliothekarQuery(text="Therapie", max_chunks=1))
    payload = json.loads(selection.prompt_text)
    meta = document_store.documents[0].meta
    prompt_chunk = payload["selected_library_chunks"][0]

    assert meta["source_id"].startswith("sha256:")
    assert meta["file_sha256"] == meta["source_id"].removeprefix("sha256:")
    assert meta["file_type"] == "txt"
    assert meta["author"] == ""
    assert meta["language"] == "de"
    assert meta["chunk_index"] == 1
    assert meta["embedding_model"] == "intfloat/multilingual-e5-small"
    assert prompt_chunk["source_id"] == meta["source_id"]
    assert prompt_chunk["file_path"] == meta["file_path"]
    assert prompt_chunk["file_sha256"] == meta["file_sha256"]
    assert prompt_chunk["file_type"] == "txt"
    assert prompt_chunk["author"] == ""
    assert prompt_chunk["language"] == "de"
    assert prompt_chunk["license"] == "private"
    assert prompt_chunk["ingested_at"] == meta["ingested_at"]
    assert prompt_chunk["chunk_index"] == 1


def test_haystack_backend_rebuild_removes_stale_document_store_chunks(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    therapy = library_dir / "therapie.txt"
    technique = library_dir / "technik.txt"
    therapy.write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    technique.write_text("Python Software Daten System Algorithmus.", encoding="utf-8")
    document_store = FakeDocumentStore()
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        collection="therapy_books",
        document_store_factory=lambda: document_store,
        document_class=FakeDocument,
    )

    first_index = backend.rebuild()
    technique.unlink()
    second_index = backend.rebuild()
    selection = backend.search(BibliothekarQuery(text="System Therapie", max_chunks=3))

    assert first_index["chunk_count"] == 2
    assert second_index["chunk_count"] == 1
    assert [document.meta["relative_path"] for document in document_store.documents] == ["therapie.txt"]
    assert document_store.deleted_document_ids
    assert "technik.txt" not in selection.prompt_text
    assert "therapie.txt" in selection.prompt_text


def test_haystack_rebuild_fails_closed_when_cleanup_listing_fails(tmp_path):
    class ListingFailingStore:
        def __init__(self):
            self.write_attempts = 0

        def filter_documents(self, **_kwargs):
            raise RuntimeError("qdrant listing unavailable")

        def write_documents(self, _documents, **_kwargs):
            self.write_attempts += 1

    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    store.library_dir.mkdir(parents=True)
    (store.library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    document_store = ListingFailingStore()
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        fallback_store=store,
        document_store_factory=lambda: document_store,
        document_class=FakeDocument,
    )

    try:
        backend.rebuild()
    except RuntimeError as exc:
        assert str(exc) == "qdrant listing unavailable"
    else:
        raise AssertionError("unknown remote cleanup state must fail closed")

    assert document_store.write_attempts == 0
    assert backend._sync_state.dirty is True


def test_haystack_rebuild_fails_closed_when_stale_documents_cannot_be_deleted(tmp_path):
    class NoDeleteStore:
        def __init__(self):
            self.documents = [
                FakeDocument(
                    content="Veraltete Quelle",
                    id="stale-own-chunk",
                    meta={"chunk_id": "stale-own-chunk", "instance_name": "Depressionsbot"},
                )
            ]

        def filter_documents(self, **_kwargs):
            return list(self.documents)

        def write_documents(self, documents, **_kwargs):
            self.documents.extend(documents)

    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    store.library_dir.mkdir(parents=True)
    (store.library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    document_store = NoDeleteStore()
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        fallback_store=store,
        document_store_factory=lambda: document_store,
        document_class=FakeDocument,
    )

    try:
        backend.rebuild()
    except RuntimeError as exc:
        assert "cannot delete stale documents" in str(exc)
    else:
        raise AssertionError("stale remote documents without delete support must fail closed")

    assert backend._sync_state.dirty is True
    assert [document.id for document in document_store.documents] == ["stale-own-chunk"]


def test_haystack_cleanup_does_not_retry_internal_delete_typeerror(tmp_path):
    class RuntimeTypeErrorDeleteStore:
        def __init__(self):
            self.delete_attempts = 0
            self.documents = [
                FakeDocument(
                    content="Veraltete Quelle",
                    id="stale-own-chunk",
                    meta={"chunk_id": "stale-own-chunk", "instance_name": "Depressionsbot"},
                )
            ]

        def filter_documents(self, **_kwargs):
            return list(self.documents)

        def delete_documents(self, document_ids=None):
            self.delete_attempts += 1
            raise TypeError("internal qdrant delete failure")

    document_store = RuntimeTypeErrorDeleteStore()
    backend = HaystackBibliothekarBackend(instance_name="Depressionsbot", instances_dir=tmp_path / "instances")

    try:
        backend._delete_stale_documents(document_store, current_ids=set())
    except TypeError as exc:
        assert str(exc) == "internal qdrant delete failure"
    else:
        raise AssertionError("internal delete failure must remain observable")

    assert document_store.delete_attempts == 1


def test_haystack_cleanup_supports_positional_only_delete_signature(tmp_path):
    class PositionalDeleteStore:
        def __init__(self):
            self.delete_attempts = 0
            self.deleted_ids = []
            self.documents = [
                FakeDocument(
                    content="Veraltete Quelle",
                    id="stale-own-chunk",
                    meta={"chunk_id": "stale-own-chunk", "instance_name": "Depressionsbot"},
                )
            ]

        def filter_documents(self, **_kwargs):
            return list(self.documents)

        def delete_documents(self, document_ids, /):
            self.delete_attempts += 1
            self.deleted_ids.extend(document_ids)

    document_store = PositionalDeleteStore()
    backend = HaystackBibliothekarBackend(instance_name="Depressionsbot", instances_dir=tmp_path / "instances")

    backend._delete_stale_documents(document_store, current_ids=set())

    assert document_store.delete_attempts == 1
    assert document_store.deleted_ids == ["stale-own-chunk"]


def test_haystack_backend_rebuild_removes_stale_chunks_when_instance_filter_returns_empty(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    therapy = library_dir / "therapie.txt"
    technique = library_dir / "technik.txt"
    therapy.write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    technique.write_text("Python Software Daten System Algorithmus.", encoding="utf-8")
    document_store = EmptyFilteredDocumentStore()
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        document_store_factory=lambda: document_store,
        document_class=FakeDocument,
    )

    first_index = backend.rebuild()
    stale_technique_id = next(
        document.id for document in document_store.documents if document.meta["relative_path"] == "technik.txt"
    )
    technique.unlink()
    document_store.filtered_calls = 0
    document_store.unfiltered_calls = 0
    second_index = backend.rebuild()
    selection = backend.search(BibliothekarQuery(text="System Therapie", max_chunks=3))

    assert first_index["chunk_count"] == 2
    assert second_index["chunk_count"] == 1
    assert stale_technique_id in document_store.deleted_document_ids
    assert document_store.filtered_calls >= 1
    assert document_store.unfiltered_calls >= 1
    assert [document.meta["relative_path"] for document in document_store.documents] == ["therapie.txt"]
    assert "technik.txt" not in selection.prompt_text
    assert "therapie.txt" in selection.prompt_text


def test_haystack_backend_preserves_source_quality_metadata(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    book_dir = library_dir / "books"
    book_dir.mkdir(parents=True)
    source = book_dir / "therapie.txt"
    source.write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    accepted_path = library_dir / "accepted" / "therapie.txt"
    sha256 = hashlib.sha256(source.read_bytes()).hexdigest()
    manifest_path = library_dir / "harvest_manifest.jsonl"
    rows = [
        {
            "accepted_for_ingest": True,
            "decision": {
                "confidence": 0.8,
                "reason": "manual review downgraded source",
                "requires_human_review": True,
                "status": "weak",
            },
            "route": "accepted",
            "sha256": sha256,
            "source": {"metadata": {"license": "private", "title": "Therapiequelle"}},
            "source_path": "/tmp/original-therapie.txt",
            "stored_path": str(accepted_path),
        },
        {
            "accepted_for_ingest": False,
            "event": "promoted",
            "route": "promoted",
            "sha256": sha256,
            "source_path": str(accepted_path),
            "stored_path": str(source),
        },
    ]
    manifest_path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False, sort_keys=True) for row in rows) + "\n",
        encoding="utf-8",
    )
    fallback_store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    document_store = FakeDocumentStore()
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        fallback_store=fallback_store,
        document_store_factory=lambda: document_store,
        document_class=FakeDocument,
    )

    backend.rebuild()
    selection = backend.search(BibliothekarQuery(text="Therapie", max_chunks=1))
    payload = json.loads(selection.prompt_text)
    prompt_chunk = payload["selected_library_chunks"][0]

    assert document_store.documents[0].meta["source_quality"] == "weak"
    assert prompt_chunk["source_quality"] == "weak"
    assert prompt_chunk["citation_quality"] == "weak"
    assert prompt_chunk["source_quality_reason"] == "manual review downgraded source"
    assert prompt_chunk["source_requires_human_review"] is True
    assert prompt_chunk["source_harvest_route"] == "accepted"


def test_bibliothekar_service_applies_local_metadata_filters(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    (library_dir / "technik.txt").write_text("Python Software Daten System Algorithmus.", encoding="utf-8")
    service = BibliothekarService.local("Depressionsbot", tmp_path / "instances")
    service.rebuild()

    selection = service.search("System Therapie", filters={"categories": ["technik"]}, max_chunks=3)
    payload = json.loads(selection.prompt_text)

    assert selection.selected_ids
    assert [chunk["file"] for chunk in payload["selected_library_chunks"]] == ["technik.txt"]
    assert "therapie.txt" not in selection.prompt_text


def test_bibliothekar_service_normalizes_extension_suffix_and_file_type_filters(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    (library_dir / "notizen.md").write_text("Markdown Notizen ueber Aktivierung und Planung.", encoding="utf-8")
    service = BibliothekarService.local("Depressionsbot", tmp_path / "instances")
    service.rebuild()

    for filters in ({"extension": "md"}, {"extension": ".md"}, {"suffix": "md"}, {"suffix": ".md"}, {"file_type": "md"}):
        selection = service.search("Aktivierung Planung", filters=filters, max_chunks=3)
        payload = json.loads(selection.prompt_text)

        assert [chunk["file"] for chunk in payload["selected_library_chunks"]] == ["notizen.md"]
        assert "therapie.txt" not in selection.prompt_text


def test_haystack_backend_applies_same_metadata_filters_as_local_backend(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    (library_dir / "technik.txt").write_text("Python Software Daten System Algorithmus.", encoding="utf-8")
    document_store = FakeDocumentStore()
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        document_store_factory=lambda: document_store,
        document_class=FakeDocument,
    )
    backend.rebuild()

    selection = backend.search(BibliothekarQuery(text="System Therapie", filters={"topics": ["python"]}, max_chunks=3))
    payload = json.loads(selection.prompt_text)

    assert selection.selected_ids
    assert [chunk["file"] for chunk in payload["selected_library_chunks"]] == ["technik.txt"]
    assert "therapie.txt" not in selection.prompt_text


def test_haystack_backend_pushes_supported_metadata_filters_to_document_store(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    (library_dir / "technik.txt").write_text("Python Software Daten System Algorithmus.", encoding="utf-8")
    document_store = FakeDocumentStore()
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        document_store_factory=lambda: document_store,
        document_class=FakeDocument,
    )
    backend.rebuild()

    selection = backend.search(
        BibliothekarQuery(
            text="System Therapie",
            filters={"topics": ["python"], "relative_path": "technik.txt", "extension": ".txt"},
            max_chunks=3,
        )
    )
    payload = json.loads(selection.prompt_text)

    assert document_store.filter_calls[-1]["filters"] == {
        "operator": "AND",
        "conditions": [
            {"field": "meta.instance_name", "operator": "in", "value": ["Depressionsbot"]},
            {"field": "meta.topics", "operator": "in", "value": ["python"]},
            {"field": "meta.relative_path", "operator": "in", "value": ["technik.txt"]},
            {"field": "meta.file_type", "operator": "in", "value": ["txt"]},
        ],
    }
    assert [chunk["file"] for chunk in payload["selected_library_chunks"]] == ["technik.txt"]
    assert "therapie.txt" not in selection.prompt_text


def test_haystack_backend_keeps_partial_file_filters_via_local_fallback(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    (library_dir / "technik.txt").write_text("Python Software Daten System Algorithmus.", encoding="utf-8")
    document_store = EmptyFilteredDocumentStore()
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        document_store_factory=lambda: document_store,
        document_class=FakeDocument,
    )
    backend.rebuild()
    document_store.filtered_calls = 0
    document_store.unfiltered_calls = 0

    selection = backend.search(
        BibliothekarQuery(
            text="System Therapie",
            filters={"file": "technik"},
            max_chunks=3,
        )
    )
    payload = json.loads(selection.prompt_text)

    assert document_store.filter_calls[-2]["filters"] == {
        "operator": "AND",
        "conditions": [
            {"field": "meta.instance_name", "operator": "in", "value": ["Depressionsbot"]},
            {"field": "meta.relative_path", "operator": "in", "value": ["technik"]},
        ],
    }
    assert document_store.filtered_calls >= 1
    assert document_store.unfiltered_calls == 0
    assert [chunk["file"] for chunk in payload["selected_library_chunks"]] == ["technik.txt"]
    assert "therapie.txt" not in selection.prompt_text


def test_haystack_backend_applies_local_only_filters_after_document_store_read(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    (library_dir / "technik.txt").write_text("Python Software Daten System Algorithmus.", encoding="utf-8")
    document_store = FakeDocumentStore()
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        document_store_factory=lambda: document_store,
        document_class=FakeDocument,
    )
    backend.rebuild()

    selection = backend.search(
        BibliothekarQuery(
            text="System Therapie",
            filters={"title": "technik"},
            max_chunks=3,
        )
    )
    payload = json.loads(selection.prompt_text)

    assert document_store.filter_calls[-1]["filters"] == {
        "operator": "AND",
        "conditions": [{"field": "meta.instance_name", "operator": "in", "value": ["Depressionsbot"]}],
    }
    assert [chunk["file"] for chunk in payload["selected_library_chunks"]] == ["technik.txt"]
    assert "therapie.txt" not in selection.prompt_text


def test_haystack_backend_does_not_push_private_account_filters_to_document_store(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    (library_dir / "technik.txt").write_text("Python Software Daten System Algorithmus.", encoding="utf-8")
    document_store = FakeDocumentStore()
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        document_store_factory=lambda: document_store,
        document_class=FakeDocument,
    )
    backend.rebuild()

    selection = backend.search(
        BibliothekarQuery(
            text="System Therapie",
            filters={
                "topics": ["python"],
                "account_id": "private-account-id",
                "identity_key": "telegram:user:1",
                "instance": "AndereInstanz",
                "instance_name": "AndereInstanz",
                "memory_id": "mem_private",
            },
            max_chunks=3,
        )
    )
    payload = json.loads(selection.prompt_text)

    assert document_store.filter_calls[-1]["filters"] == {
        "operator": "AND",
        "conditions": [
            {"field": "meta.instance_name", "operator": "in", "value": ["Depressionsbot"]},
            {"field": "meta.topics", "operator": "in", "value": ["python"]},
        ],
    }
    assert [chunk["file"] for chunk in payload["selected_library_chunks"]] == ["technik.txt"]
    assert "private-account-id" not in selection.prompt_text
    assert "telegram:user:1" not in selection.prompt_text
    assert "AndereInstanz" not in selection.prompt_text
    assert "mem_private" not in selection.prompt_text


def test_haystack_backend_isolates_search_results_by_instance(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    fallback_store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    fallback_store.rebuild()
    document_store = FakeDocumentStore()
    document_store.documents = [
        FakeDocument(
            content="Depression Therapie Aktivierung Schlaf.",
            id="own_chunk",
            meta={
                **_plan2_chunk_meta(chunk_id="own_chunk", relative_path="therapie.txt", locator="Seite 1"),
                "instance_name": "Depressionsbot",
                "topics": ["therapie"],
                "categories": ["psychologie"],
            },
        ),
        FakeDocument(
            content="Fremde Instanz Therapie darf nicht auftauchen.",
            id="foreign_chunk",
            meta={
                "chunk_id": "foreign_chunk",
                "instance_name": "AndereInstanz",
                "relative_path": "fremd.txt",
                "topics": ["therapie"],
                "categories": ["psychologie"],
            },
        ),
    ]
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        fallback_store=fallback_store,
        document_store_factory=lambda: document_store,
        document_class=FakeDocument,
    )

    selection = backend.search(BibliothekarQuery(text="Therapie", max_chunks=3))
    payload = json.loads(selection.prompt_text)

    assert document_store.filter_calls[-1]["filters"] == {
        "operator": "AND",
        "conditions": [{"field": "meta.instance_name", "operator": "in", "value": ["Depressionsbot"]}],
    }
    assert [chunk["chunk_id"] for chunk in payload["selected_library_chunks"]] == ["own_chunk"]
    assert "Fremde Instanz" not in selection.prompt_text


def test_haystack_backend_rejects_uncitable_document_store_chunks(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    fallback_store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    fallback_store.rebuild()
    document_store = FakeDocumentStore()
    document_store.documents = [
        FakeDocument(
            content="Depression Therapie ohne zitierbaren Locator.",
            id="uncitable_chunk",
            meta={
                "chunk_id": "uncitable_chunk",
                "instance_name": "Depressionsbot",
                "relative_path": "therapie.txt",
                "topics": ["therapie"],
                "categories": ["psychologie"],
            },
        )
    ]
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        fallback_store=fallback_store,
        document_store_factory=lambda: document_store,
        document_class=FakeDocument,
    )

    selection = backend.search(BibliothekarQuery(text="Therapie", max_chunks=3))
    payload = json.loads(selection.prompt_text)

    assert "uncitable_chunk" not in selection.selected_ids
    assert [chunk["file"] for chunk in payload["selected_library_chunks"]] == ["therapie.txt"]
    assert all(chunk["locator"] for chunk in payload["selected_library_chunks"])


def test_bibliothekar_rebuilds_contaminated_local_chunk_store_with_account_memory_paths(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    index = store.rebuild()
    account_marker = "ACCOUNT_MEMORY_CONTAMINATED_LOCAL_CHUNK"
    contaminated_chunk = {
        **_plan2_chunk_meta(
            chunk_id="contaminated_account_memory",
            relative_path="data/accounts/account/User_Memory_Entries.jsonl",
            locator="Zeile 1",
        ),
        "instance_name": "Depressionsbot",
        "topics": ["therapie"],
        "categories": ["psychologie"],
        "text": f"Diese Account-Memory darf nicht in Quellenkontext: {account_marker}",
    }
    index["chunk_count"] = int(index["chunk_count"]) + 1
    store.index_path.write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")
    with store.chunks_path.open("a", encoding="utf-8") as file:
        file.write(json.dumps(contaminated_chunk, ensure_ascii=False, sort_keys=True) + "\n")

    selection = store.select("Therapie", max_chunks=3)
    payload = json.loads(selection.prompt_text)

    assert account_marker not in selection.prompt_text
    assert "data/accounts" not in selection.prompt_text
    assert [chunk["file"] for chunk in payload["selected_library_chunks"]] == ["therapie.txt"]


def test_bibliothekar_rejects_absolute_or_uri_chunk_source_paths(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    index = store.rebuild()
    path_markers = {
        "absolute_windows": "C:/Users/teladi/private/therapie.txt",
        "absolute_uri": "file:///home/teladi/private/therapie.txt",
    }
    index["chunk_count"] = int(index["chunk_count"]) + len(path_markers)
    store.index_path.write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")
    with store.chunks_path.open("a", encoding="utf-8") as file:
        for chunk_id, source_path in path_markers.items():
            file.write(
                json.dumps(
                    {
                        **_plan2_chunk_meta(
                            chunk_id=chunk_id,
                            relative_path=source_path,
                            locator="Seite 1",
                        ),
                        "instance_name": "Depressionsbot",
                        "topics": ["therapie"],
                        "categories": ["psychologie"],
                        "text": f"Privater Hostpfad darf nicht in Quellenkontext: {source_path}",
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
                + "\n"
            )

    selection = store.select("Therapie", max_chunks=3)
    payload = json.loads(selection.prompt_text)

    assert "C:/Users" not in selection.prompt_text
    assert "file:///home" not in selection.prompt_text
    assert [chunk["file"] for chunk in payload["selected_library_chunks"]] == ["therapie.txt"]


def test_bibliothekar_rebuilds_traversal_chunk_source_paths(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    index = store.rebuild()
    path_markers = {
        "parent_exact": "..",
        "parent_terminal": "books/..",
    }
    index["chunk_count"] = int(index["chunk_count"]) + len(path_markers)
    store.index_path.write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")
    with store.chunks_path.open("a", encoding="utf-8") as file:
        for chunk_id, source_path in path_markers.items():
            file.write(
                json.dumps(
                    {
                        **_plan2_chunk_meta(
                            chunk_id=chunk_id,
                            relative_path=source_path,
                            locator="Seite 1",
                        ),
                        "file_type": "txt",
                        "suffix": ".txt",
                        "instance_name": "Depressionsbot",
                        "topics": ["therapie"],
                        "categories": ["psychologie"],
                        "text": f"Traversal-Pfad darf nicht in Quellenkontext: {source_path}",
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
                + "\n"
            )

    selection = store.select("Therapie", max_chunks=3)
    payload = json.loads(selection.prompt_text)

    assert "Traversal-Pfad" not in selection.prompt_text
    assert '".."' not in selection.prompt_text
    assert "books/.." not in selection.prompt_text
    assert [chunk["file"] for chunk in payload["selected_library_chunks"]] == ["therapie.txt"]


def test_haystack_backend_rejects_contaminated_document_store_chunks_with_account_memory_paths(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    fallback_store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    fallback_store.rebuild()
    account_marker = "ACCOUNT_MEMORY_CONTAMINATED_HAYSTACK_CHUNK"
    document_store = FakeDocumentStore()
    document_store.documents = [
        FakeDocument(
            content=f"Diese Account-Memory darf nicht in Haystack-Kontext: {account_marker}",
            id="contaminated_account_memory",
            meta={
                **_plan2_chunk_meta(
                    chunk_id="contaminated_account_memory",
                    relative_path="data/accounts/account/User_Memory_Entries.jsonl",
                    locator="Zeile 1",
                ),
                "instance_name": "Depressionsbot",
                "topics": ["therapie"],
                "categories": ["psychologie"],
            },
        )
    ]
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        fallback_store=fallback_store,
        document_store_factory=lambda: document_store,
        document_class=FakeDocument,
    )

    selection = backend.search(BibliothekarQuery(text="Therapie", max_chunks=3))
    payload = json.loads(selection.prompt_text)

    assert account_marker not in selection.prompt_text
    assert "data/accounts" not in selection.prompt_text
    assert [chunk["file"] for chunk in payload["selected_library_chunks"]] == ["therapie.txt"]


def test_haystack_backend_rejects_absolute_or_uri_source_paths(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    fallback_store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    fallback_store.rebuild()
    document_store = FakeDocumentStore()
    document_store.documents = [
        FakeDocument(
            content="Privater Hostpfad darf nicht in Haystack-Kontext.",
            id="absolute_windows",
            meta={
                **_plan2_chunk_meta(
                    chunk_id="absolute_windows",
                    relative_path="C:/Users/teladi/private/therapie.txt",
                    locator="Seite 1",
                ),
                "instance_name": "Depressionsbot",
                "topics": ["therapie"],
                "categories": ["psychologie"],
            },
        ),
        FakeDocument(
            content="Privater URI-Pfad darf nicht in Haystack-Kontext.",
            id="absolute_uri",
            meta={
                **_plan2_chunk_meta(
                    chunk_id="absolute_uri",
                    relative_path="file:///home/teladi/private/therapie.txt",
                    locator="Seite 1",
                ),
                "instance_name": "Depressionsbot",
                "topics": ["therapie"],
                "categories": ["psychologie"],
            },
        ),
    ]
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        fallback_store=fallback_store,
        document_store_factory=lambda: document_store,
        document_class=FakeDocument,
    )

    selection = backend.search(BibliothekarQuery(text="Therapie", max_chunks=3))
    payload = json.loads(selection.prompt_text)

    assert "C:/Users" not in selection.prompt_text
    assert "file:///home" not in selection.prompt_text
    assert [chunk["file"] for chunk in payload["selected_library_chunks"]] == ["therapie.txt"]


def test_haystack_backend_rejects_traversal_source_paths(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    fallback_store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    fallback_store.rebuild()
    document_store = FakeDocumentStore()
    document_store.documents = [
        FakeDocument(
            content="Traversal-Pfad darf nicht in Haystack-Kontext: parent exact.",
            id="parent_exact",
            meta={
                **_plan2_chunk_meta(
                    chunk_id="parent_exact",
                    relative_path="..",
                    locator="Seite 1",
                ),
                "file_type": "txt",
                "suffix": ".txt",
                "instance_name": "Depressionsbot",
                "topics": ["therapie"],
                "categories": ["psychologie"],
            },
        ),
        FakeDocument(
            content="Traversal-Pfad darf nicht in Haystack-Kontext: parent terminal.",
            id="parent_terminal",
            meta={
                **_plan2_chunk_meta(
                    chunk_id="parent_terminal",
                    relative_path="books/..",
                    locator="Seite 1",
                ),
                "file_type": "txt",
                "suffix": ".txt",
                "instance_name": "Depressionsbot",
                "topics": ["therapie"],
                "categories": ["psychologie"],
            },
        ),
    ]
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        fallback_store=fallback_store,
        document_store_factory=lambda: document_store,
        document_class=FakeDocument,
    )

    selection = backend.search(BibliothekarQuery(text="Therapie", max_chunks=3))
    payload = json.loads(selection.prompt_text)

    assert "Traversal-Pfad" not in selection.prompt_text
    assert '".."' not in selection.prompt_text
    assert "books/.." not in selection.prompt_text
    assert [chunk["file"] for chunk in payload["selected_library_chunks"]] == ["therapie.txt"]


def test_haystack_rebuild_does_not_delete_other_instance_documents(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    fallback_store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    document_store = FakeDocumentStore()
    document_store.documents = [
        FakeDocument(
            content="Alter eigener Chunk",
            id="stale_own_chunk",
            meta={"chunk_id": "stale_own_chunk", "instance_name": "Depressionsbot"},
        ),
        FakeDocument(
            content="Andere Instanz",
            id="foreign_chunk",
            meta={"chunk_id": "foreign_chunk", "instance_name": "AndereInstanz"},
        ),
    ]
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        fallback_store=fallback_store,
        document_store_factory=lambda: document_store,
        document_class=FakeDocument,
    )

    backend.rebuild()

    assert "stale_own_chunk" in document_store.deleted_document_ids
    assert "foreign_chunk" not in document_store.deleted_document_ids
    assert any(document.id == "foreign_chunk" for document in document_store.documents)
    assert all(
        document.meta.get("instance_name") == "Depressionsbot"
        for document in document_store.documents
        if str(document.id).startswith("lib_")
    )


def test_bibliothekar_ignores_private_only_filters_instead_of_emptying_results(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    store.rebuild()
    service = BibliothekarService(LocalBibliothekarBackend(store))

    selection = service.search(
        "Therapie",
        filters={"account_id": "private-account-id", "memory_id": "mem_private"},
        max_chunks=1,
    )
    payload = json.loads(selection.prompt_text)

    assert selection.selected_ids
    assert payload["selected_library_chunks"][0]["file"] == "therapie.txt"
    assert "private-account-id" not in selection.prompt_text
    assert "mem_private" not in selection.prompt_text


def test_haystack_backend_keeps_backend_when_filter_pushdown_is_rejected(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    (library_dir / "technik.txt").write_text("Python Software Daten System Algorithmus.", encoding="utf-8")
    document_store = FilterRejectingDocumentStore()
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        document_store_factory=lambda: document_store,
        document_class=FakeDocument,
    )
    backend.rebuild()
    document_store.rejected_filter_calls = 0
    document_store.unfiltered_calls = 0

    selection = backend.search(BibliothekarQuery(text="System Therapie", filters={"topics": ["python"]}, max_chunks=3))
    payload = json.loads(selection.prompt_text)

    assert document_store.rejected_filter_calls == 1
    assert document_store.unfiltered_calls >= 1
    assert [chunk["file"] for chunk in payload["selected_library_chunks"]] == ["technik.txt"]
    assert "therapie.txt" not in selection.prompt_text


def test_haystack_backend_uses_local_fallback_when_filter_pushdown_returns_empty(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    (library_dir / "technik.txt").write_text("Python Software Daten System Algorithmus.", encoding="utf-8")
    document_store = EmptyFilteredDocumentStore()
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        document_store_factory=lambda: document_store,
        document_class=FakeDocument,
    )
    backend.rebuild()
    document_store.filtered_calls = 0
    document_store.unfiltered_calls = 0
    document_store.write_attempts = 0

    selection = backend.search(BibliothekarQuery(text="System Therapie", filters={"topics": ["python"]}, max_chunks=3))
    payload = json.loads(selection.prompt_text)

    assert document_store.filtered_calls == 2
    assert document_store.unfiltered_calls == 0
    assert document_store.write_attempts == 0
    assert [chunk["file"] for chunk in payload["selected_library_chunks"]] == ["technik.txt"]
    assert "therapie.txt" not in selection.prompt_text


def test_haystack_backend_rebuilds_then_uses_local_fallback_when_empty_instance_filter_stays_empty(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    fallback_store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    fallback_store.rebuild()
    document_store = EmptyFilteredDocumentStore()
    document_store.documents = [
        FakeDocument(
            content="Depression Therapie Aktivierung Schlaf.",
            id="own_chunk",
            meta={
                **_plan2_chunk_meta(chunk_id="own_chunk", relative_path="therapie.txt", locator="Seite 1"),
                "instance_name": "Depressionsbot",
                "topics": ["therapie"],
                "categories": ["psychologie"],
            },
        ),
        FakeDocument(
            content="Fremde Instanz Therapie darf nicht auftauchen.",
            id="foreign_chunk",
            meta={
                **_plan2_chunk_meta(chunk_id="foreign_chunk", relative_path="fremd.txt", locator="Seite 1"),
                "instance_name": "AndereInstanz",
                "topics": ["therapie"],
                "categories": ["psychologie"],
            },
        ),
    ]
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        fallback_store=fallback_store,
        document_store_factory=lambda: document_store,
        document_class=FakeDocument,
    )

    selection = backend.search(BibliothekarQuery(text="Therapie", max_chunks=3))
    payload = json.loads(selection.prompt_text)

    assert document_store.filtered_calls >= 1
    assert document_store.unfiltered_calls >= 1
    assert document_store.write_attempts >= 1
    assert [chunk["file"] for chunk in payload["selected_library_chunks"]] == ["therapie.txt"]
    assert "Fremde Instanz" not in selection.prompt_text


def test_bibliothekar_indexes_only_explicit_library_not_account_memory(tmp_path):
    instance_dir = tmp_path / "instances" / "Depressionsbot"
    library_dir = instance_dir / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    account_store = AccountStore(instance_dir / "data" / "accounts", "Depressionsbot", StaticSecretProvider(b"b" * 32))
    account_id = account_store.resolve_or_create_account(telegram_identity_key(1), display_label="Alice")
    account_marker = "ACCOUNT_MEMORY_ONLY_MARKER_7B3F"
    legacy_marker = "LEGACY_ACCOUNT_MEMORY_CANARY_91C2"
    account_store.append_structured_memory_entry(
        account_id,
        {
            "id": "mem_account_only",
            "memory_type": "semantic",
            "user_text": f"Diese echte Account-Memory darf nie in den Bibliothekar-Index: {account_marker}",
            "bot_text": "Notiert.",
            "keywords": ["account", "memory", account_marker.casefold()],
        },
    )
    account_memory_dir = account_store.account_dir(account_id)
    (account_memory_dir / "Legacy_User_Memory_Entries.jsonl").write_text(
        json.dumps({"id": "legacy_canary", "user_text": legacy_marker}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    document_store = FakeDocumentStore()

    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    index = store.rebuild()
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        collection="therapy_books",
        fallback_store=store,
        document_store_factory=lambda: document_store,
        document_class=FakeDocument,
    )
    backend.rebuild()

    local_chunks = store.chunks_path.read_text(encoding="utf-8")
    haystack_payload = "\n".join(
        f"{document.content}\n{json.dumps(document.meta, ensure_ascii=False, sort_keys=True)}"
        for document in document_store.documents
    )
    assert index["chunk_count"] == 1
    assert account_marker not in local_chunks
    assert legacy_marker not in local_chunks
    assert "data/accounts" not in local_chunks
    assert account_marker not in haystack_payload
    assert legacy_marker not in haystack_payload
    assert "data/accounts" not in haystack_payload
    assert "therapie.txt" in local_chunks


def test_bibliothekar_rebuild_skips_sensitive_files_copied_into_library(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    sensitive_dir = library_dir / "data" / "accounts" / ("a" * 128)
    sensitive_dir.mkdir(parents=True)
    safe_marker = "SAFE_LIBRARY_MARKER_E431"
    sensitive_marker = "SENSITIVE_LIBRARY_MARKER_8B2A"
    (library_dir / "therapie.txt").write_text(
        f"Depression Therapie Aktivierung Schlaf {safe_marker}.",
        encoding="utf-8",
    )
    (sensitive_dir / "User_Habbits_and_behave.md").write_text(
        f"Private Account-Notiz darf nie in den Bibliothekar-Index: {sensitive_marker}",
        encoding="utf-8",
    )

    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    index = store.rebuild()
    chunks_text = store.chunks_path.read_text(encoding="utf-8")
    index_text = json.dumps(index, ensure_ascii=False, sort_keys=True)
    selection = store.select("Therapie Private", max_chunks=3)

    assert index["chunk_count"] == 1
    assert safe_marker in chunks_text
    assert sensitive_marker not in chunks_text
    assert sensitive_marker not in index_text
    assert sensitive_marker not in selection.prompt_text
    assert "data/accounts" not in chunks_text
    assert "User_Habbits_and_behave.md" not in index_text


def test_bibliothekar_rebuild_skips_source_harvester_staging_dirs(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    safe_marker = "SAFE_LIBRARY_MARKER_C734"
    staged_markers = {
        "accepted": "STAGED_ACCEPTED_MARKER_115B",
        "quarantine": "STAGED_QUARANTINE_MARKER_4EA1",
        "rejected": "STAGED_REJECTED_MARKER_37A9",
        "inbox": "STAGED_INBOX_MARKER_D9C2",
    }
    (library_dir / "therapie.txt").write_text(
        f"Depression Therapie Aktivierung Schlaf {safe_marker}.",
        encoding="utf-8",
    )
    for dirname, marker in staged_markers.items():
        staged_dir = library_dir / dirname
        staged_dir.mkdir()
        (staged_dir / f"{dirname}.txt").write_text(
            f"Diese Harvest-Staging-Datei darf nicht blind indexiert werden: {marker}.",
            encoding="utf-8",
        )

    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    index = store.rebuild()
    chunks_text = store.chunks_path.read_text(encoding="utf-8")
    index_text = json.dumps(index, ensure_ascii=False, sort_keys=True)

    assert index["chunk_count"] == 1
    assert safe_marker in chunks_text
    for dirname, marker in staged_markers.items():
        assert marker not in chunks_text
        assert marker not in index_text
        assert f"{dirname}.txt" not in index_text


def test_bibliothekar_rebuild_skips_symlinked_library_files(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    outside_secret = tmp_path / "outside-secret.txt"
    outside_secret.write_text("PRIVATE HOST SECRET MUST NOT BE INDEXED", encoding="utf-8")
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    (library_dir / "linked-secret.txt").symlink_to(outside_secret)

    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    index = store.rebuild()
    chunks_text = store.chunks_path.read_text(encoding="utf-8")

    assert index["chunk_count"] == 1
    assert "therapie.txt" in chunks_text
    assert "linked-secret.txt" not in chunks_text
    assert "PRIVATE HOST SECRET" not in chunks_text


def test_bibliothekar_rebuild_skips_hardlinked_external_files(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    outside_secret = tmp_path / "outside-secret.txt"
    outside_secret.write_text("PRIVATE HARDLINK SECRET MUST NOT BE INDEXED", encoding="utf-8")
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    os.link(outside_secret, library_dir / "hardlinked-secret.txt")

    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    index = store.rebuild()
    chunks_text = store.chunks_path.read_text(encoding="utf-8")

    assert index["chunk_count"] == 1
    assert "therapie.txt" in chunks_text
    assert "hardlinked-secret.txt" not in chunks_text
    assert "PRIVATE HARDLINK SECRET" not in chunks_text


def test_bibliothekar_chunk_reader_skips_invalid_utf8_rows(tmp_path):
    chunks_path = tmp_path / "chunks.jsonl"
    chunks_path.write_bytes(b'\xff\n{"chunk_id":"valid"}\n')

    assert list(bibliothekar_module._iter_chunks(chunks_path)) == [{"chunk_id": "valid"}]


def test_bibliothekar_chunk_reader_skips_oversized_rows_before_json_parse(tmp_path, monkeypatch):
    chunks_path = tmp_path / "chunks.jsonl"
    chunks_path.write_bytes(b'{"padding":"' + b"x" * 256 + b'"}\n{"chunk_id":"valid"}\n')
    original_loads = bibliothekar_module.json.loads
    parsed_sizes: list[int] = []

    def bounded_loads(value):
        parsed_sizes.append(len(value))
        assert len(value) <= 64
        return original_loads(value)

    monkeypatch.setattr(bibliothekar_module, "MAX_CHUNK_STORE_LINE_BYTES", 64, raising=False)
    monkeypatch.setattr(bibliothekar_module.json, "loads", bounded_loads)

    assert list(bibliothekar_module._iter_chunks(chunks_path)) == [{"chunk_id": "valid"}]
    assert parsed_sizes == [21]


def test_bibliothekar_rebuild_rejects_file_swapped_to_symlink_after_discovery(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    outside_secret = tmp_path / "outside-race-secret.txt"
    outside_secret.write_text("PRIVATE RACE SECRET MUST NOT BE INDEXED", encoding="utf-8")
    (library_dir / "safe.txt").write_text("SAFE LIBRARY CONTENT", encoding="utf-8")
    raced_path = library_dir / "swap.txt"
    raced_path.write_text("ORIGINAL LIBRARY CONTENT", encoding="utf-8")
    original_iter_document_paths = bibliothekar_module._iter_document_paths

    def swap_after_discovery(active_library_dir, **kwargs):
        for path in original_iter_document_paths(active_library_dir, **kwargs):
            if path == raced_path:
                path.unlink()
                path.symlink_to(outside_secret)
            yield path

    monkeypatch.setattr(bibliothekar_module, "_iter_document_paths", swap_after_discovery)
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")

    index = store.rebuild()
    chunks_text = store.chunks_path.read_text(encoding="utf-8")
    index_text = json.dumps(index, ensure_ascii=False, sort_keys=True)

    assert "SAFE LIBRARY CONTENT" in chunks_text
    assert "PRIVATE RACE SECRET" not in chunks_text
    assert "PRIVATE RACE SECRET" not in index_text
    assert "swap.txt" not in index_text


def test_haystack_backend_search_falls_back_to_local_store_when_qdrant_is_down(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        collection="therapy_books",
        document_store_factory=lambda: BrokenDocumentStore(),
        document_class=FakeDocument,
    )

    selection = backend.search(BibliothekarQuery(text="Therapie", max_chunks=1))
    payload = json.loads(selection.prompt_text)

    assert selection.selected_ids
    assert payload["selected_library_chunks"][0]["file"] == "therapie.txt"


def test_haystack_backend_search_falls_back_to_local_store_when_document_store_stays_empty(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    document_store = NonPersistingDocumentStore()
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        document_store_factory=lambda: document_store,
        document_class=FakeDocument,
    )

    selection = backend.search(BibliothekarQuery(text="Therapie", filters={"topics": ["therapie"]}, max_chunks=1))
    payload = json.loads(selection.prompt_text)

    assert document_store.write_attempts == 0
    assert selection.selected_ids
    assert payload["selected_library_chunks"][0]["file"] == "therapie.txt"
    assert payload["selected_library_chunks"][0]["citation_format"].startswith("[Quelle:")


def test_haystack_empty_remote_without_user_filters_queries_instance_once(tmp_path):
    document_store = FakeDocumentStore()
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        document_store_factory=lambda: document_store,
        document_class=FakeDocument,
    )

    chunks = backend._search_document_store_chunks(document_store, None)

    assert chunks == []
    assert document_store.filter_calls == [{"filters": backend._instance_document_store_filter()}]


def test_haystack_empty_remote_sync_reuses_current_local_snapshot(tmp_path, monkeypatch):
    store = BibliothekarStore("Depressionsbot", tmp_path / "instances")
    store.library_dir.mkdir(parents=True)
    (store.library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    store.rebuild()
    rebuild_calls = 0
    original_rebuild = store._rebuild_unlocked

    def counted_rebuild(storage):
        nonlocal rebuild_calls
        rebuild_calls += 1
        return original_rebuild(storage)

    monkeypatch.setattr(store, "_rebuild_unlocked", counted_rebuild)
    document_store = NonPersistingDocumentStore()
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        fallback_store=store,
        document_store_factory=lambda: document_store,
        document_class=FakeDocument,
    )

    selection = backend.search(BibliothekarQuery(text="Therapie", max_chunks=1))

    assert rebuild_calls == 0
    assert document_store.write_attempts == 1
    assert selection.selected_ids


def test_haystack_backend_search_falls_back_to_local_store_when_optional_dependencies_are_missing(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    monkeypatch.setattr("TeeBotus.runtime.bibliothekar_service._module_available", lambda _name: False)
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        collection="therapy_books",
    )

    selection = backend.search(BibliothekarQuery(text="Therapie", max_chunks=1))
    payload = json.loads(selection.prompt_text)

    assert selection.selected_ids
    assert payload["selected_library_chunks"][0]["file"] == "therapie.txt"


def test_haystack_backend_skips_document_store_for_empty_query_budget(tmp_path):
    for query in (
        BibliothekarQuery(text="Therapie", max_chunks=0),
        BibliothekarQuery(text="Therapie", max_prompt_chars=0),
    ):
        factory_calls = 0

        def factory():
            nonlocal factory_calls
            factory_calls += 1
            raise AssertionError("empty query budget must not open document store")

        backend = HaystackBibliothekarBackend(
            instance_name="Depressionsbot",
            instances_dir=tmp_path / "instances",
            document_store_factory=factory,
            document_class=FakeDocument,
        )

        selection = backend.search(query)

        assert selection.prompt_text == ""
        assert selection.selected_ids == ()
        assert factory_calls == 0


def test_llamaindex_backend_uses_fake_query_engine_chunks(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")

    class FakeQueryEngine:
        def __init__(self, store):
            store.rebuild()
            self.chunks = [json.loads(line) for line in store.chunks_path.read_text(encoding="utf-8").splitlines()]
            self.queries = []

        def search(self, query_text):
            self.queries.append(query_text)
            return self.chunks

    created = []

    def factory(store):
        engine = FakeQueryEngine(store)
        created.append(engine)
        return engine

    backend = LlamaIndexBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        query_engine_factory=factory,
    )

    selection = backend.search(BibliothekarQuery(text="Therapie", max_chunks=1))
    payload = json.loads(selection.prompt_text)

    assert selection.selected_ids
    assert payload["selected_library_chunks"][0]["file"] == "therapie.txt"
    assert created[0].queries == ["Therapie"]


def test_llamaindex_backend_skips_query_engine_for_empty_query_budget(tmp_path):
    for query in (
        BibliothekarQuery(text="Therapie", max_chunks=0),
        BibliothekarQuery(text="Therapie", max_prompt_chars=0),
    ):
        factory_calls = 0

        def factory(_store):
            nonlocal factory_calls
            factory_calls += 1
            raise AssertionError("empty query budget must not build query engine")

        backend = LlamaIndexBibliothekarBackend(
            instance_name="Depressionsbot",
            instances_dir=tmp_path / "instances",
            query_engine_factory=factory,
        )

        selection = backend.search(query)

        assert selection.prompt_text == ""
        assert selection.selected_ids == ()
        assert factory_calls == 0


def test_llamaindex_backend_caches_factory_engine_after_factory_rebuild(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")

    class FakeQueryEngine:
        def __init__(self, store):
            store.rebuild()
            self.chunks = [json.loads(line) for line in store.chunks_path.read_text(encoding="utf-8").splitlines()]
            self.queries = []

        def search(self, query_text):
            self.queries.append(query_text)
            return self.chunks

    created = []

    def factory(store):
        engine = FakeQueryEngine(store)
        created.append(engine)
        return engine

    backend = LlamaIndexBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        query_engine_factory=factory,
    )

    first = backend.search(BibliothekarQuery(text="Therapie", max_chunks=1))
    second = backend.search(BibliothekarQuery(text="Schlaf", max_chunks=1))

    assert first.selected_ids
    assert second.selected_ids
    assert len(created) == 1
    assert created[0].queries == ["Therapie", "Schlaf"]


def test_llamaindex_backend_builds_query_engine_once_under_concurrency(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    first_build_started = threading.Event()
    second_build_started = threading.Event()
    created = []
    results = []

    def factory(_store):
        engine = object()
        created.append(engine)
        if len(created) == 1:
            first_build_started.set()
            second_build_started.wait(0.5)
        else:
            second_build_started.set()
        return engine

    backend = LlamaIndexBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        query_engine_factory=factory,
    )
    first = threading.Thread(target=lambda: results.append(backend._query_engine()))
    second = threading.Thread(target=lambda: results.append(backend._query_engine()))

    first.start()
    assert first_build_started.wait(2)
    second.start()
    first.join(2)
    second.join(2)

    assert not first.is_alive()
    assert not second.is_alive()
    assert len(created) == 1
    assert len(results) == 2
    assert results[0] is results[1]


def test_llamaindex_default_query_engine_cache_is_shared_across_channel_backends(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    created = []

    def build_default(_self, _max_chunks):
        engine = object()
        created.append(engine)
        return engine

    monkeypatch.setattr(LlamaIndexBibliothekarBackend, "_build_default_query_engine", build_default)
    telegram_backend = LlamaIndexBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
    )
    signal_backend = LlamaIndexBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
    )

    telegram_engine = telegram_backend._query_engine(max_chunks=3)
    signal_engine = signal_backend._query_engine(max_chunks=3)

    assert len(created) == 1
    assert telegram_engine is signal_engine


def test_llamaindex_shared_query_state_is_released_after_last_backend(tmp_path):
    backend = LlamaIndexBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
    )
    cache_key = str(backend.fallback_store.library_dir.resolve())
    state_ref = weakref.ref(backend._query_engine_state)

    assert cache_key in bibliothekar_service_module._LLAMAINDEX_QUERY_STATES
    del backend
    gc.collect()

    assert state_ref() is None
    assert cache_key not in bibliothekar_service_module._LLAMAINDEX_QUERY_STATES


def test_llamaindex_shared_query_engine_is_not_called_concurrently(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    first_query_started = threading.Event()
    second_query_started = threading.Event()

    class QueryProbe:
        def __init__(self):
            self.active = 0
            self.max_active = 0
            self.calls = 0
            self.lock = threading.Lock()

        def search(self, _query_text):
            with self.lock:
                self.active += 1
                self.max_active = max(self.max_active, self.active)
                self.calls += 1
                call_number = self.calls
            if call_number == 1:
                first_query_started.set()
                second_query_started.wait(0.5)
            else:
                second_query_started.set()
            with self.lock:
                self.active -= 1
            return []

    query_engine = QueryProbe()
    backend = LlamaIndexBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        query_engine_factory=lambda _store: query_engine,
    )
    query = BibliothekarQuery(text="Therapie", max_chunks=1)
    first = threading.Thread(target=lambda: backend._chunks_from_query_engine(query))
    second = threading.Thread(target=lambda: backend._chunks_from_query_engine(query))

    first.start()
    assert first_query_started.wait(2)
    second.start()
    first.join(2)
    second.join(2)

    assert not first.is_alive()
    assert not second.is_alive()
    assert query_engine.max_active == 1


def test_llamaindex_broken_query_engine_rebuilds_once_after_backoff(tmp_path, monkeypatch):
    now = [100.0]

    class Clock:
        @staticmethod
        def monotonic():
            return now[0]

    class BrokenQueryEngine:
        def search(self, _query_text):
            raise RuntimeError("llama query failed")

    class EmptyQueryEngine:
        def search(self, _query_text):
            return []

    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    created = []

    def factory(_store):
        engine = BrokenQueryEngine() if not created else EmptyQueryEngine()
        created.append(engine)
        return engine

    monkeypatch.setattr(bibliothekar_service_module, "time", Clock)
    backend = LlamaIndexBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        query_engine_factory=factory,
    )

    first = backend.search(BibliothekarQuery(text="Therapie", max_chunks=1))
    second = backend.search(BibliothekarQuery(text="Therapie", max_chunks=1))
    now[0] += 60.0
    recovered = backend.search(BibliothekarQuery(text="Therapie", max_chunks=1))

    assert first.selected_ids
    assert second.selected_ids
    assert recovered.selected_ids
    assert len(created) == 2
    assert backend._query_engine_state.failed is False


def test_llamaindex_backend_filters_foreign_instance_chunks(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")

    class FakeQueryEngine:
        def __init__(self, store):
            store.rebuild()
            own_chunk = json.loads(store.chunks_path.read_text(encoding="utf-8").splitlines()[0])
            own_chunk["instance_name"] = "Depressionsbot"
            foreign_chunk = {
                **own_chunk,
                "chunk_id": "foreign_chunk",
                "instance_name": "AndereInstanz",
                "relative_path": "fremd.txt",
                "file_path": "fremd.txt",
                "title": "Fremde Quelle",
                "text": "Fremde Instanz Therapie darf nicht auftauchen.",
            }
            self.chunks = [foreign_chunk, own_chunk]

        def search(self, _query_text):
            return self.chunks

    backend = LlamaIndexBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        query_engine_factory=FakeQueryEngine,
    )

    selection = backend.search(BibliothekarQuery(text="Therapie", max_chunks=2))
    payload = json.loads(selection.prompt_text)

    assert [chunk["file"] for chunk in payload["selected_library_chunks"]] == ["therapie.txt"]
    assert selection.selected_ids == (payload["selected_library_chunks"][0]["chunk_id"],)
    assert "Fremde Instanz" not in selection.prompt_text


def test_llamaindex_backend_rejects_unscoped_query_engine_chunks(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "sicher.txt").write_text("Sichere lokale Therapiequelle.", encoding="utf-8")

    class UnscopedQueryEngine:
        def search(self, _query_text):
            return [
                {
                    **_plan2_chunk_meta(chunk_id="unscoped", relative_path="fremd.txt"),
                    "text": "UNSCOPED FOREIGN LEAK",
                }
            ]

    backend = LlamaIndexBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        query_engine_factory=lambda _store: UnscopedQueryEngine(),
    )

    selection = backend.search(BibliothekarQuery(text="Therapiequelle", max_chunks=2))

    assert "UNSCOPED FOREIGN LEAK" not in selection.prompt_text
    assert "Sichere lokale Therapiequelle" in selection.prompt_text


def test_llamaindex_backend_refreshes_cached_query_engine_after_library_change(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")

    class FakeQueryEngine:
        def __init__(self, store):
            self.chunks = [json.loads(line) for line in store.chunks_path.read_text(encoding="utf-8").splitlines()]
            self.queries = []

        def search(self, query_text):
            self.queries.append(query_text)
            return self.chunks

    created = []

    def factory(store):
        engine = FakeQueryEngine(store)
        created.append(engine)
        return engine

    backend = LlamaIndexBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        query_engine_factory=factory,
    )

    first = backend.search(BibliothekarQuery(text="Therapie", max_chunks=1))
    (library_dir / "achtsamkeit.txt").write_text("Achtsamkeit Atmung Gegenwart Koerper.", encoding="utf-8")
    second = backend.search(BibliothekarQuery(text="Achtsamkeit", max_chunks=1))
    second_payload = json.loads(second.prompt_text)

    assert first.selected_ids
    assert len(created) == 2
    assert created[0].queries == ["Therapie"]
    assert created[1].queries == ["Achtsamkeit"]
    assert second_payload["selected_library_chunks"][0]["file"] == "achtsamkeit.txt"


def test_llamaindex_backend_accepts_chat_engine_source_nodes(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")

    class FakeNode:
        def __init__(self, chunk):
            self.text = chunk["text"]
            self.metadata = {key: value for key, value in chunk.items() if key != "text"}

    class FakeSourceNode:
        def __init__(self, chunk):
            self.node = FakeNode(chunk)

    class FakeChatResponse:
        def __init__(self, chunks):
            self.source_nodes = [FakeSourceNode(chunk) for chunk in chunks]

    class FakeChatEngine:
        def __init__(self, store):
            store.rebuild()
            self.chunks = [json.loads(line) for line in store.chunks_path.read_text(encoding="utf-8").splitlines()]
            self.queries = []

        def chat(self, query_text):
            self.queries.append(query_text)
            return FakeChatResponse(self.chunks)

    created = []

    def factory(store):
        engine = FakeChatEngine(store)
        created.append(engine)
        return engine

    backend = LlamaIndexBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        query_engine_factory=factory,
    )

    selection = backend.search(BibliothekarQuery(text="Therapie", max_chunks=1))
    payload = json.loads(selection.prompt_text)

    assert selection.selected_ids
    assert payload["selected_library_chunks"][0]["file"] == "therapie.txt"
    assert created[0].queries == ["Therapie"]


def test_llamaindex_backend_rejects_source_nodes_without_text_and_uses_local_fallback(tmp_path):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")

    class FakeNode:
        def __init__(self, chunk):
            self.text = ""
            self.metadata = {key: value for key, value in chunk.items() if key != "text"}

    class FakeSourceNode:
        def __init__(self, chunk):
            self.node = FakeNode(chunk)

    class FakeResponse:
        def __init__(self, chunks):
            self.source_nodes = [FakeSourceNode(chunk) for chunk in chunks]

    class FakeQueryEngine:
        def __init__(self, store):
            store.rebuild()
            self.chunks = [json.loads(line) for line in store.chunks_path.read_text(encoding="utf-8").splitlines()]

        def query(self, _query_text):
            return FakeResponse(self.chunks)

    backend = LlamaIndexBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        query_engine_factory=FakeQueryEngine,
    )

    selection = backend.search(BibliothekarQuery(text="Therapie", max_chunks=1))
    payload = json.loads(selection.prompt_text)

    assert selection.selected_ids
    assert "Therapie" in payload["selected_library_chunks"][0]["quote"]


def test_llamaindex_backend_falls_back_to_local_when_optional_dependency_missing(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    monkeypatch.setattr("TeeBotus.runtime.bibliothekar_service._module_available", lambda _name: False)
    backend = LlamaIndexBibliothekarBackend(instance_name="Depressionsbot", instances_dir=tmp_path / "instances")

    selection = backend.search(BibliothekarQuery(text="Therapie", max_chunks=1))
    payload = json.loads(selection.prompt_text)

    assert selection.selected_ids
    assert payload["selected_library_chunks"][0]["file"] == "therapie.txt"


def test_llamaindex_backend_without_dependency_uses_local_fallback(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    monkeypatch.setattr("TeeBotus.runtime.bibliothekar_service._module_available", lambda _name: False)
    backend = LlamaIndexBibliothekarBackend(instance_name="Depressionsbot", instances_dir=tmp_path / "instances")

    selection = backend.search(BibliothekarQuery(text="Therapie", max_chunks=1))
    payload = json.loads(selection.prompt_text)

    assert backend.available is False
    assert selection.selected_ids
    assert payload["selected_library_chunks"][0]["file"] == "therapie.txt"


def test_llamaindex_backend_without_query_engine_factory_builds_default_local_retriever(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    monkeypatch.setattr("TeeBotus.runtime.bibliothekar_service._module_available", lambda name: name == "llama_index.core")
    created = []

    class FakeDefaultRetriever:
        def __init__(self, store, max_chunks):
            store.rebuild()
            self.max_chunks = max_chunks
            self.chunks = [json.loads(line) for line in store.chunks_path.read_text(encoding="utf-8").splitlines()]
            self.queries = []

        def retrieve(self, query_text):
            self.queries.append(query_text)
            return self.chunks

    def fake_build_default(self, max_chunks=bibliothekar_service_module.DEFAULT_MAX_CHUNKS):
        engine = FakeDefaultRetriever(self.fallback_store, max_chunks)
        created.append(engine)
        return engine

    monkeypatch.setattr(LlamaIndexBibliothekarBackend, "_build_default_query_engine", fake_build_default)
    backend = LlamaIndexBibliothekarBackend(instance_name="Depressionsbot", instances_dir=tmp_path / "instances")

    selection = backend.search(BibliothekarQuery(text="Therapie", max_chunks=1))
    payload = json.loads(selection.prompt_text)

    assert backend.available is True
    assert selection.selected_ids
    assert payload["selected_library_chunks"][0]["file"] == "therapie.txt"
    assert created[0].queries == ["Therapie"]
    assert created[0].max_chunks == 1


def test_llamaindex_backend_default_retriever_uses_query_max_chunks(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    for index in range(9):
        (library_dir / f"therapie-{index}.txt").write_text(
            f"Depression Therapie Aktivierung Schlaf Nummer {index}.",
            encoding="utf-8",
        )
    monkeypatch.setattr("TeeBotus.runtime.bibliothekar_service._module_available", lambda name: name == "llama_index.core")
    created_max_chunks = []

    class FakeDefaultRetriever:
        def __init__(self, store, max_chunks):
            store.rebuild()
            created_max_chunks.append(max_chunks)
            self.chunks = [json.loads(line) for line in store.chunks_path.read_text(encoding="utf-8").splitlines()]

        def retrieve(self, _query_text):
            return self.chunks

    def fake_build_default(self, max_chunks=bibliothekar_service_module.DEFAULT_MAX_CHUNKS):
        return FakeDefaultRetriever(self.fallback_store, max_chunks)

    monkeypatch.setattr(LlamaIndexBibliothekarBackend, "_build_default_query_engine", fake_build_default)
    backend = LlamaIndexBibliothekarBackend(instance_name="Depressionsbot", instances_dir=tmp_path / "instances")

    selection = backend.search(BibliothekarQuery(text="Therapie", max_chunks=9, max_prompt_chars=20000))
    payload = json.loads(selection.prompt_text)

    assert created_max_chunks == [9]
    assert len(payload["selected_library_chunks"]) == 9
    assert len(selection.selected_ids) == 9


def test_llamaindex_health_reports_missing_dependency_as_unavailable_without_crashing(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    monkeypatch.setattr("TeeBotus.runtime.bibliothekar_service._module_available", lambda _name: False)

    health = check_bibliothekar_service(
        "Depressionsbot",
        tmp_path / "instances",
        BotInstructions(bibliothekar_backend="llamaindex"),
    )

    assert health.backend == "llamaindex"
    assert health.status == "unavailable"
    assert health.store == "json"
    assert "missing optional dependency" in health.error
    assert health.documents == 1
    assert health.chunks == 1


def test_llamaindex_health_reports_default_local_retriever_as_ready(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    monkeypatch.setattr("TeeBotus.runtime.bibliothekar_service._module_available", lambda name: name == "llama_index.core")
    monkeypatch.setattr(LlamaIndexBibliothekarBackend, "_build_default_query_engine", lambda self, max_chunks=bibliothekar_service_module.DEFAULT_MAX_CHUNKS: object())

    health = check_bibliothekar_service(
        "Depressionsbot",
        tmp_path / "instances",
        BotInstructions(bibliothekar_backend="llamaindex"),
    )

    assert health.backend == "llamaindex"
    assert health.status == "ready"
    assert health.store == "llamaindex"
    assert health.target == "local_in_memory"
    assert health.error == ""
    assert health.documents == 1
    assert health.chunks == 1


def test_llamaindex_ready_health_does_not_materialize_query_engine(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    BibliothekarStore("Depressionsbot", tmp_path / "instances").rebuild()
    monkeypatch.setattr("TeeBotus.runtime.bibliothekar_service._module_available", lambda name: name == "llama_index.core")
    monkeypatch.setattr(
        LlamaIndexBibliothekarBackend,
        "_query_engine",
        lambda _self: (_ for _ in ()).throw(AssertionError("health must keep query engine lazy")),
    )

    health = check_bibliothekar_service(
        "Depressionsbot",
        tmp_path / "instances",
        BotInstructions(bibliothekar_backend="llamaindex"),
    )

    assert health.status == "ready"
    assert health.error == ""
    assert health.documents == 1
    assert health.chunks == 1


def test_llamaindex_health_reports_degraded_without_retrying_broken_engine(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    backend = LlamaIndexBibliothekarBackend(instance_name="Depressionsbot", instances_dir=tmp_path / "instances")
    backend.fallback_store.rebuild()
    backend._query_engine_state.failed = True
    backend._query_engine_state.retry_at = 999.0
    monkeypatch.setattr("TeeBotus.runtime.bibliothekar_service._module_available", lambda name: name == "llama_index.core")
    monkeypatch.setattr(
        LlamaIndexBibliothekarBackend,
        "_query_engine",
        lambda _self: (_ for _ in ()).throw(AssertionError("health must not bypass query backoff")),
    )

    health = check_bibliothekar_service(
        "Depressionsbot",
        tmp_path / "instances",
        BotInstructions(bibliothekar_backend="llamaindex"),
    )

    assert health.status == "degraded"
    assert health.error == "local fallback active after query engine failure"
    assert health.store == "llamaindex"
    assert health.documents == 1
    assert health.chunks == 1


def test_llamaindex_vector_index_builder_never_falls_back_without_explicit_local_embedding():
    calls = []

    class RejectingVectorStoreIndex:
        @classmethod
        def from_documents(cls, _documents, **kwargs):
            calls.append(dict(kwargs))
            raise TypeError("unsupported kwargs")

    try:
        bibliothekar_service_module._llamaindex_vector_index_from_documents(
            RejectingVectorStoreIndex,
            [object()],
            embed_model="local-mock-embedding",
        )
    except RuntimeError as exc:
        assert "explicit local embed_model" in str(exc)
    else:  # pragma: no cover - defensive assertion for the no-remote invariant.
        raise AssertionError("LlamaIndex builder must not fall back without explicit local embedding")

    assert calls == [
        {"embed_model": "local-mock-embedding", "show_progress": False},
        {"embed_model": "local-mock-embedding"},
    ]


def test_llamaindex_vector_index_builder_uses_second_explicit_embedding_signature():
    calls = []

    class AcceptingVectorStoreIndex:
        @classmethod
        def from_documents(cls, _documents, **kwargs):
            calls.append(dict(kwargs))
            if "show_progress" in kwargs:
                raise TypeError("show_progress unsupported")
            return "index"

    index = bibliothekar_service_module._llamaindex_vector_index_from_documents(
        AcceptingVectorStoreIndex,
        [object()],
        embed_model="local-mock-embedding",
    )

    assert index == "index"
    assert calls == [
        {"embed_model": "local-mock-embedding", "show_progress": False},
        {"embed_model": "local-mock-embedding"},
    ]


def test_haystack_backend_detects_installed_qdrant_haystack_integration(tmp_path):
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        collection="therapy_books",
    )

    assert backend.available is True


def test_haystack_status_reports_unreachable_qdrant_when_dependencies_exist(tmp_path, monkeypatch):
    monkeypatch.setattr("TeeBotus.runtime.bibliothekar_service._module_available", lambda _name: True)
    monkeypatch.setattr(
        "TeeBotus.runtime.bibliothekar_service.HaystackBibliothekarBackend._document_store",
        lambda _self: BrokenDocumentStore(),
    )

    health = check_bibliothekar_service(
        "Depressionsbot",
        tmp_path / "instances",
        BotInstructions(bibliothekar_backend="haystack", bibliothekar_collection="therapy_books"),
    )

    assert health.backend == "haystack"
    assert health.store == "qdrant"
    assert health.target == "http://127.0.0.1:6333"
    assert health.status == "unreachable"
    assert "RuntimeError: qdrant unavailable" in health.error


def test_qdrant_backend_alias_uses_haystack_status_path(tmp_path, monkeypatch):
    monkeypatch.setattr("TeeBotus.runtime.bibliothekar_service._module_available", lambda _name: True)
    monkeypatch.setattr(
        "TeeBotus.runtime.bibliothekar_service.HaystackBibliothekarBackend._document_store",
        lambda _self: BrokenDocumentStore(),
    )

    health = check_bibliothekar_service(
        "Depressionsbot",
        tmp_path / "instances",
        BotInstructions(bibliothekar_backend="qdrant", bibliothekar_collection="therapy_books"),
    )

    assert health.backend == "haystack"
    assert health.store == "qdrant"
    assert health.status == "unreachable"


def test_haystack_status_reports_reachable_qdrant_with_local_index_counts(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    BibliothekarStore("Depressionsbot", tmp_path / "instances").rebuild()
    monkeypatch.setattr("TeeBotus.runtime.bibliothekar_service._module_available", lambda _name: True)
    monkeypatch.setattr(
        "TeeBotus.runtime.bibliothekar_service.HaystackBibliothekarBackend._document_store",
        lambda _self: FakeDocumentStore(),
    )

    health = check_bibliothekar_service(
        "Depressionsbot",
        tmp_path / "instances",
        BotInstructions(
            bibliothekar_backend="haystack",
            bibliothekar_collection="therapy_books",
            bibliothekar_qdrant_url="http://localhost:6334/",
        ),
    )

    assert health.backend == "haystack"
    assert health.store == "qdrant"
    assert health.status == "reachable"
    assert health.collection == "therapy_books"
    assert health.target == "http://localhost:6334"
    assert health.documents == 1
    assert health.chunks == 1


def test_haystack_status_reports_degraded_while_local_fallback_is_active(tmp_path, monkeypatch):
    library_dir = tmp_path / "instances" / "Depressionsbot" / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    backend = HaystackBibliothekarBackend(
        instance_name="Depressionsbot",
        instances_dir=tmp_path / "instances",
        collection="therapy_books",
    )
    backend.fallback_store.rebuild()
    backend._sync_state.dirty = True
    monkeypatch.setattr("TeeBotus.runtime.bibliothekar_service._module_available", lambda _name: True)
    monkeypatch.setattr(
        "TeeBotus.runtime.bibliothekar_service.HaystackBibliothekarBackend._document_store",
        lambda _self: FakeDocumentStore(),
    )

    health = check_bibliothekar_service(
        "Depressionsbot",
        tmp_path / "instances",
        BotInstructions(bibliothekar_backend="haystack", bibliothekar_collection="therapy_books"),
    )

    assert health.status == "degraded"
    assert health.error == "local fallback active after backend sync failure"
    assert health.documents == 1
    assert health.chunks == 1


def test_haystack_status_rejects_nonlocal_qdrant_url(tmp_path, monkeypatch):
    monkeypatch.setattr("TeeBotus.runtime.bibliothekar_service._module_available", lambda _name: True)

    health = check_bibliothekar_service(
        "Depressionsbot",
        tmp_path / "instances",
        BotInstructions(
            bibliothekar_backend="haystack",
            bibliothekar_collection="therapy_books",
            bibliothekar_qdrant_url="http://qdrant.example:6333",
        ),
    )

    assert health.backend == "haystack"
    assert health.store == "qdrant"
    assert health.status == "unavailable"
    assert "must stay local" in health.error


def test_haystack_status_rejects_qdrant_url_query_fragment_path_or_missing_port(tmp_path, monkeypatch):
    monkeypatch.setattr("TeeBotus.runtime.bibliothekar_service._module_available", lambda _name: True)

    cases = (
        ("http://127.0.0.1:6333?api_key=plain-secret", "must not contain query parameters or fragments"),
        ("http://127.0.0.1:6333#token", "must not contain query parameters or fragments"),
        ("http://127.0.0.1:6333/collections", "must be a base URL without a path"),
        ("http://127.0.0.1:99999", "must include a valid port"),
        ("http://127.0.0.1:0", "must include a valid port"),
        ("http://127.0.0.1:bad", "must include a valid port"),
        ("http://127.0.0.1", "must include an explicit port"),
        ("http://[::1", "must be a valid URL"),
    )
    for url, expected_error in cases:
        health = check_bibliothekar_service(
            "Depressionsbot",
            tmp_path / "instances",
            BotInstructions(
                bibliothekar_backend="haystack",
                bibliothekar_collection="therapy_books",
                bibliothekar_qdrant_url=url,
            ),
        )

        assert health.backend == "haystack"
        assert health.store == "qdrant"
        assert health.status == "unavailable"
        assert expected_error in health.error


def test_bibliothekar_service_rebuild_delegates_to_backend(tmp_path):
    class FakeBackend:
        backend_name = "fake"

        def __init__(self):
            self.rebuilt = False

        def rebuild(self):
            self.rebuilt = True
            return {"chunk_count": 2}

    backend = FakeBackend()
    service = BibliothekarService(backend)

    assert service.rebuild() == {"chunk_count": 2}
    assert backend.rebuilt is True


def test_engine_bibliothekar_context_uses_service_search(tmp_path):
    class FakeBibliothekarService:
        calls = []

        def search(self, query_text, **kwargs):
            self.calls.append((query_text, kwargs))
            return SimpleSelection('{"selected_library_chunks":[{"file":"service.txt"}]}')

    class SimpleSelection:
        def __init__(self, prompt_text):
            self.prompt_text = prompt_text
            self.selected_ids = ("chunk_service",)

    class FakeOpenAIClient:
        prompt = ""

        def create_reply(self, user_text, _instructions, previous_response_id=None):
            self.prompt = user_text
            return OpenAIResponse("Antwort.", "resp-service", None)

    account_store = AccountStore(tmp_path / "accounts", "Depressionsbot", StaticSecretProvider(b"b" * 32))
    account_id = account_store.resolve_or_create_account(telegram_identity_key(1), display_label="Alice")
    service = FakeBibliothekarService()
    fake_client = FakeOpenAIClient()
    engine = TeeBotusEngine(
        account_store=account_store,
        instructions=BotInstructions(openai_enabled=True, bibliothekar_enabled=True),
        openai_client=fake_client,
        bibliothekar_store=service,
    )
    event = IncomingEvent(
        event_id="telegram:1",
        instance="Depressionsbot",
        channel="telegram",
        adapter_slot=1,
        account_id=account_id,
        identity_key=telegram_identity_key(1),
        chat_id="1",
        chat_type="private",
        sender_id="1",
        sender_name="Alice",
        text="Was sagt die Bibliothek?",
        message_ref="1",
    )

    engine._openai_actions(event, account_id, BotInstructions(openai_enabled=True, bibliothekar_enabled=True))

    assert service.calls == [
        (
            "Was sagt die Bibliothek?",
            {"max_prompt_chars": 5000, "max_chunks": 5, "max_quote_chars": 900},
        )
    ]
    assert "service.txt" in fake_client.prompt


def test_engine_bibliothekar_context_honors_optional_citation_requirement(tmp_path):
    class FakeBibliothekarService:
        def search(self, query_text, **kwargs):
            return SimpleSelection('{"selected_library_chunks":[{"file":"service.txt","chunk_id":"chunk-1"}]}')

    class SimpleSelection:
        def __init__(self, prompt_text):
            self.prompt_text = prompt_text
            self.selected_ids = ("chunk_service",)

    class FakeOpenAIClient:
        prompt = ""

        def create_reply(self, user_text, _instructions, previous_response_id=None):
            self.prompt = user_text
            return OpenAIResponse("Antwort.", "resp-service", None)

    account_store = AccountStore(tmp_path / "accounts", "Depressionsbot", StaticSecretProvider(b"b" * 32))
    account_id = account_store.resolve_or_create_account(telegram_identity_key(1), display_label="Alice")
    fake_client = FakeOpenAIClient()
    engine = TeeBotusEngine(
        account_store=account_store,
        instructions=BotInstructions(openai_enabled=True, bibliothekar_enabled=True),
        openai_client=fake_client,
        bibliothekar_store=FakeBibliothekarService(),
    )
    event = IncomingEvent(
        event_id="telegram:1",
        instance="Depressionsbot",
        channel="telegram",
        adapter_slot=1,
        account_id=account_id,
        identity_key=telegram_identity_key(1),
        chat_id="1",
        chat_type="private",
        sender_id="1",
        sender_name="Alice",
        text="Was sagt die Bibliothek?",
        message_ref="1",
    )

    engine._openai_actions(
        event,
        account_id,
        BotInstructions(openai_enabled=True, bibliothekar_enabled=True, bibliothekar_require_citations=False),
    )

    assert "fuer reine Hintergrundnutzung reicht Paraphrase" in fake_client.prompt
    assert "konkrete Aussagen daraus ableitest" not in fake_client.prompt


def test_engine_bibliothekar_context_uses_structured_query_decision(tmp_path):
    class FakeBibliothekarService:
        calls = []

        def search(self, query_text, **kwargs):
            self.calls.append((query_text, kwargs))
            return SimpleSelection('{"selected_library_chunks":[{"file":"schlaf.txt"}]}')

    class SimpleSelection:
        def __init__(self, prompt_text):
            self.prompt_text = prompt_text
            self.selected_ids = ("chunk_sleep",)

    class FakeOpenAIClient:
        prompt = ""

        def create_reply(self, user_text, _instructions, previous_response_id=None):
            self.prompt = user_text
            return OpenAIResponse("Antwort.", "resp-service", None)

    def structured_runner(_prompt, schema):
        return {
            "should_search": True,
            "query": "Schlafhygiene Depression",
            "filters": {"file": ["schlaf.txt"], "topic": ["Depression", "Schlaf"]},
            "confidence": 0.93,
            "reason_short": "normalized",
            "source": "model",
        }

    account_store = AccountStore(tmp_path / "accounts", "Depressionsbot", StaticSecretProvider(b"b" * 32))
    account_id = account_store.resolve_or_create_account(telegram_identity_key(1), display_label="Alice")
    service = FakeBibliothekarService()
    fake_client = FakeOpenAIClient()
    engine = TeeBotusEngine(
        account_store=account_store,
        instructions=BotInstructions(openai_enabled=True, bibliothekar_enabled=True),
        openai_client=fake_client,
        bibliothekar_store=service,
        structured_decision_runner=structured_runner,
    )
    event = IncomingEvent(
        event_id="telegram:1",
        instance="Depressionsbot",
        channel="telegram",
        adapter_slot=1,
        account_id=account_id,
        identity_key=telegram_identity_key(1),
        chat_id="1",
        chat_type="private",
        sender_id="1",
        sender_name="Alice",
        text="Was steht in meinen Unterlagen zu Schlaf?",
        message_ref="1",
    )

    engine._openai_actions(event, account_id, BotInstructions(openai_enabled=True, bibliothekar_enabled=True))

    assert service.calls[0][0] == "Schlafhygiene Depression"
    assert service.calls[0][1]["filters"] == {"file": ["schlaf.txt"], "topic": ["Depression", "Schlaf"]}
    assert "schlaf.txt" in fake_client.prompt


def test_engine_bibliothekar_context_can_skip_irrelevant_queries(tmp_path):
    class FakeBibliothekarService:
        calls = []

        def search(self, query_text, **kwargs):
            self.calls.append((query_text, kwargs))
            return SimpleSelection("should not be used")

    class SimpleSelection:
        def __init__(self, prompt_text):
            self.prompt_text = prompt_text
            self.selected_ids = ()

    class FakeOpenAIClient:
        prompt = ""

        def create_reply(self, user_text, _instructions, previous_response_id=None):
            self.prompt = user_text
            return OpenAIResponse("Antwort.", "resp-service", None)

    def structured_runner(_prompt, schema):
        return {"should_search": False, "query": "", "confidence": 0.95, "reason_short": "smalltalk", "source": "model"}

    account_store = AccountStore(tmp_path / "accounts", "Depressionsbot", StaticSecretProvider(b"b" * 32))
    account_id = account_store.resolve_or_create_account(telegram_identity_key(1), display_label="Alice")
    service = FakeBibliothekarService()
    fake_client = FakeOpenAIClient()
    engine = TeeBotusEngine(
        account_store=account_store,
        instructions=BotInstructions(openai_enabled=True, bibliothekar_enabled=True),
        openai_client=fake_client,
        bibliothekar_store=service,
        structured_decision_runner=structured_runner,
    )
    event = IncomingEvent(
        event_id="telegram:1",
        instance="Depressionsbot",
        channel="telegram",
        adapter_slot=1,
        account_id=account_id,
        identity_key=telegram_identity_key(1),
        chat_id="1",
        chat_type="private",
        sender_id="1",
        sender_name="Alice",
        text="Wie geht es dir?",
        message_ref="1",
    )

    engine._openai_actions(event, account_id, BotInstructions(openai_enabled=True, bibliothekar_enabled=True))

    assert service.calls == []
    assert "Bibliothekar-Quellenkontext" not in fake_client.prompt


def test_engine_bibliothekar_context_ignores_low_confidence_model_search(tmp_path):
    class FakeBibliothekarService:
        calls = []

        def search(self, query_text, **kwargs):
            self.calls.append((query_text, kwargs))
            return SimpleSelection("should not be used")

    class SimpleSelection:
        def __init__(self, prompt_text):
            self.prompt_text = prompt_text
            self.selected_ids = ()

    class FakeOpenAIClient:
        prompt = ""

        def create_reply(self, user_text, _instructions, previous_response_id=None):
            self.prompt = user_text
            return OpenAIResponse("Antwort.", "resp-service", None)

    def structured_runner(_prompt, schema):
        return {
            "should_search": True,
            "query": "unsichere Bibliothekarfrage",
            "confidence": 0.42,
            "reason_short": "too uncertain",
            "source": "model",
        }

    account_store = AccountStore(tmp_path / "accounts", "Depressionsbot", StaticSecretProvider(b"b" * 32))
    account_id = account_store.resolve_or_create_account(telegram_identity_key(1), display_label="Alice")
    service = FakeBibliothekarService()
    fake_client = FakeOpenAIClient()
    engine = TeeBotusEngine(
        account_store=account_store,
        instructions=BotInstructions(openai_enabled=True, bibliothekar_enabled=True),
        openai_client=fake_client,
        bibliothekar_store=service,
        structured_decision_runner=structured_runner,
    )
    event = IncomingEvent(
        event_id="telegram:1",
        instance="Depressionsbot",
        channel="telegram",
        adapter_slot=1,
        account_id=account_id,
        identity_key=telegram_identity_key(1),
        chat_id="1",
        chat_type="private",
        sender_id="1",
        sender_name="Alice",
        text="Vielleicht steht irgendwo etwas dazu?",
        message_ref="1",
    )

    engine._openai_actions(event, account_id, BotInstructions(openai_enabled=True, bibliothekar_enabled=True))

    assert service.calls == []
    assert "Bibliothekar-Quellenkontext" not in fake_client.prompt


def test_engine_bibliothekar_context_skips_search_when_decision_runner_fails(tmp_path):
    class FakeBibliothekarService:
        calls = []

        def search(self, query_text, **kwargs):
            self.calls.append((query_text, kwargs))
            return SimpleSelection("should not be used")

    class SimpleSelection:
        def __init__(self, prompt_text):
            self.prompt_text = prompt_text
            self.selected_ids = ()

    class FakeOpenAIClient:
        prompt = ""

        def create_reply(self, user_text, _instructions, previous_response_id=None):
            self.prompt = user_text
            return OpenAIResponse("Antwort.", "resp-service", None)

    account_store = AccountStore(tmp_path / "accounts", "Depressionsbot", StaticSecretProvider(b"b" * 32))
    account_id = account_store.resolve_or_create_account(telegram_identity_key(1), display_label="Alice")
    service = FakeBibliothekarService()
    fake_client = FakeOpenAIClient()
    engine = TeeBotusEngine(
        account_store=account_store,
        instructions=BotInstructions(openai_enabled=True, bibliothekar_enabled=True),
        openai_client=fake_client,
        bibliothekar_store=service,
        structured_decision_runner=lambda _prompt, _schema: None,
    )
    event = IncomingEvent(
        event_id="telegram:1",
        instance="Depressionsbot",
        channel="telegram",
        adapter_slot=1,
        account_id=account_id,
        identity_key=telegram_identity_key(1),
        chat_id="1",
        chat_type="private",
        sender_id="1",
        sender_name="Alice",
        text="Vielleicht steht irgendwo etwas dazu?",
        message_ref="1",
    )

    engine._openai_actions(event, account_id, BotInstructions(openai_enabled=True, bibliothekar_enabled=True))

    assert service.calls == []
    assert "Bibliothekar-Quellenkontext" not in fake_client.prompt


def test_bibliothekar_openai_settings_are_parsed():
    instructions = parse_instructions(
        """
        ## OpenAI
        - bibliothekar_enabled: nein
        - bibliothekar_max_prompt_chars: 2222
        - bibliothekar_max_chunks: 2
        - bibliothekar_max_quote_chars: 333
        """
    )

    assert instructions.bibliothekar_enabled is False
    assert instructions.bibliothekar_max_prompt_chars == 2222
    assert instructions.bibliothekar_max_chunks == 2
    assert instructions.bibliothekar_max_quote_chars == 333


def test_bibliothekar_section_settings_are_parsed():
    instructions = parse_instructions(
        """
        ## Bibliothekar
        - enabled: nein
        - backend: qdrant
        - collection: therapie_buecher
        - qdrant_url: http://localhost:6334
        - max_prompt_chars: 2222
        - max_chunks: 2
        - max_quote_chars: 333
        - require_citations: nein
        """
    )

    assert instructions.bibliothekar_enabled is False
    assert instructions.bibliothekar_backend == "haystack"
    assert instructions.bibliothekar_collection == "therapie_buecher"
    assert instructions.bibliothekar_qdrant_url == "http://localhost:6334"
    assert instructions.bibliothekar_max_prompt_chars == 2222
    assert instructions.bibliothekar_max_chunks == 2
    assert instructions.bibliothekar_max_quote_chars == 333
    assert instructions.bibliothekar_require_citations is False


def test_bibliothekar_default_collection_matches_plan3_qdrant_collection():
    instructions = parse_instructions("")

    assert instructions.bibliothekar_collection == QDRANT_BIBLIOTHEKAR_COLLECTION
    assert instructions.bibliothekar_collection == "teebotus_bibliothekar_chunks"


def test_bibliothekar_llamaindex_backend_setting_is_parsed():
    instructions = parse_instructions(
        """
        ## Bibliothekar
        - backend: llama-index
        """
    )

    assert instructions.bibliothekar_backend == "llamaindex"


def test_bibliothekar_cli_status_index_dry_run_and_query(tmp_path, capsys):
    source = tmp_path / "books"
    source.mkdir()
    (source / "therapie.txt").write_text("Depression Therapie Aktivierung.", encoding="utf-8")
    instances_dir = tmp_path / "instances"
    instance_dir = instances_dir / "Depressionsbot"
    instance_dir.mkdir(parents=True)
    (instance_dir / "Bot_Verhalten.md").write_text("## Bibliothekar\n- backend: local\n", encoding="utf-8")

    assert bibliothekar_cli_main(["--instances-dir", str(instances_dir), "--instance", "Depressionsbot", "index", "--source", str(source), "--dry-run"]) == 0
    dry_run_output = capsys.readouterr().out
    assert "Depressionsbot: 1 Dokumente, 1 Chunks, dry_run=True" in dry_run_output
    assert not (instance_dir / "data" / "Bibliothek" / "therapie.txt").exists()

    assert bibliothekar_cli_main(["--instances-dir", str(instances_dir), "--instance", "Depressionsbot", "index", "--source", str(source)]) == 0
    index_output = capsys.readouterr().out
    assert "Depressionsbot: 1 Dokumente, 1 Chunks, dry_run=False" in index_output

    assert bibliothekar_cli_main(["--instances-dir", str(instances_dir), "--instance", "Depressionsbot", "status"]) == 0
    status_output = capsys.readouterr().out
    assert "Depressionsbot: backend=local store=json collection=teebotus_bibliothekar_chunks status=ready documents=1 chunks=1" in status_output
    assert "target=" not in status_output

    assert bibliothekar_cli_main(["--instances-dir", str(instances_dir), "--instance", "Depressionsbot", "query", "Therapie", "--top-k", "1"]) == 0
    query_output = capsys.readouterr().out
    assert "Depressionsbot: backend=local selected=1" in query_output
    assert "therapie.txt" in query_output


def test_bibliothekar_cli_index_source_can_point_to_existing_library(tmp_path, capsys):
    instances_dir = tmp_path / "instances"
    instance_dir = instances_dir / "Depressionsbot"
    library_dir = instance_dir / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (instance_dir / "Bot_Verhalten.md").write_text("## Bibliothekar\n- backend: local\n", encoding="utf-8")
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung.", encoding="utf-8")

    assert (
        bibliothekar_cli_main(
            [
                "--instances-dir",
                str(instances_dir),
                "--instance",
                "Depressionsbot",
                "index",
                "--source",
                str(library_dir),
            ]
        )
        == 0
    )

    output = capsys.readouterr().out
    assert "Depressionsbot: 1 Dokumente, 1 Chunks, dry_run=False" in output


def test_bibliothekar_cli_harvest_gates_source_before_ingest(tmp_path, capsys):
    source = tmp_path / "quelle.txt"
    source.write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    instances_dir = tmp_path / "instances"
    instance_dir = instances_dir / "Depressionsbot"
    instance_dir.mkdir(parents=True)
    (instance_dir / "Bot_Verhalten.md").write_text("## Bibliothekar\n- backend: local\n", encoding="utf-8")

    assert (
        bibliothekar_cli_main(
            [
                "--instances-dir",
                str(instances_dir),
                "--instance",
                "Depressionsbot",
                "--json",
                "harvest",
                str(source),
                "--title",
                "Therapiequelle",
                "--license",
                "private",
            ]
        )
        == 0
    )

    payload = json.loads(capsys.readouterr().out)
    row = payload["results"][0]
    stored_path = Path(row["stored_path"])
    assert row["route"] == "accepted"
    assert row["accepted_for_ingest"] is True
    assert stored_path.parent.name == "accepted"
    assert stored_path.exists()
    assert source.exists()

    assert bibliothekar_cli_main(["--instances-dir", str(instances_dir), "--instance", "Depressionsbot", "--json", "promote", str(stored_path)]) == 0
    promote_payload = json.loads(capsys.readouterr().out)
    promoted_path = Path(promote_payload["results"][0]["promoted_path"])
    assert promoted_path.parent.name == "books"
    assert promoted_path.exists()

    assert bibliothekar_cli_main(["--instances-dir", str(instances_dir), "--instance", "Depressionsbot", "index"]) == 0
    index_output = capsys.readouterr().out
    assert "Depressionsbot: 1 Dokumente, 1 Chunks, dry_run=False" in index_output

    assert bibliothekar_cli_main(["--instances-dir", str(instances_dir), "--instance", "Depressionsbot", "--json", "query", "Therapie", "--top-k", "1"]) == 0
    query_payload = json.loads(capsys.readouterr().out)
    prompt_payload = json.loads(query_payload["results"][0]["prompt_text"])
    prompt_chunk = prompt_payload["selected_library_chunks"][0]
    assert prompt_chunk["title"] == "Therapiequelle"
    assert prompt_chunk["license"] == "private"
    assert prompt_chunk["source_quality"] == "usable"
    assert prompt_chunk["citation_quality"] == "usable"
    assert prompt_chunk["source_harvest_route"] == "accepted"


def test_bibliothekar_cli_status_reports_haystack_target_in_text_and_json(tmp_path, capsys, monkeypatch):
    instances_dir = tmp_path / "instances"
    instance_dir = instances_dir / "Depressionsbot"
    library_dir = instance_dir / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (instance_dir / "Bot_Verhalten.md").write_text(
        "## Bibliothekar\n- backend: haystack\n- collection: therapy_books\n- qdrant_url: http://localhost:6334\n",
        encoding="utf-8",
    )
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")

    class EmptyDocumentStore:
        def filter_documents(self, **_kwargs):
            return []

    monkeypatch.setattr("TeeBotus.runtime.bibliothekar_service._module_available", lambda _name: True)
    monkeypatch.setattr(
        "TeeBotus.runtime.bibliothekar_service.HaystackBibliothekarBackend._document_store",
        lambda _self: EmptyDocumentStore(),
    )

    assert bibliothekar_cli_main(["--instances-dir", str(instances_dir), "--instance", "Depressionsbot", "status"]) == 0
    text_output = capsys.readouterr().out
    assert (
        "Depressionsbot: backend=haystack store=qdrant collection=therapy_books "
        "target=http://localhost:6334 status=reachable documents=1 chunks=1"
    ) in text_output

    assert bibliothekar_cli_main(["--instances-dir", str(instances_dir), "--instance", "Depressionsbot", "--json", "status"]) == 0
    json_output = capsys.readouterr().out
    payload = json.loads(json_output)
    assert payload["results"][0]["target"] == "http://localhost:6334"


def test_bibliothekar_cli_status_reports_llamaindex_ready_in_text_and_json(tmp_path, capsys, monkeypatch):
    instances_dir = tmp_path / "instances"
    instance_dir = instances_dir / "Depressionsbot"
    library_dir = instance_dir / "data" / "Bibliothek"
    library_dir.mkdir(parents=True)
    (instance_dir / "Bot_Verhalten.md").write_text(
        "## Bibliothekar\n- backend: llamaindex\n",
        encoding="utf-8",
    )
    (library_dir / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    monkeypatch.setattr("TeeBotus.runtime.bibliothekar_service._module_available", lambda name: name == "llama_index.core")
    monkeypatch.setattr(
        LlamaIndexBibliothekarBackend,
        "_build_default_query_engine",
        lambda self, max_chunks=bibliothekar_service_module.DEFAULT_MAX_CHUNKS: object(),
    )

    assert bibliothekar_cli_main(["--instances-dir", str(instances_dir), "--instance", "Depressionsbot", "status"]) == 0
    text_output = capsys.readouterr().out
    assert (
        "Depressionsbot: backend=llamaindex store=llamaindex collection=teebotus_bibliothekar_chunks "
        "target=local_in_memory status=ready documents=1 chunks=1"
    ) in text_output

    assert bibliothekar_cli_main(["--instances-dir", str(instances_dir), "--instance", "Depressionsbot", "--json", "status"]) == 0
    json_output = capsys.readouterr().out
    row = json.loads(json_output)["results"][0]
    assert row["backend"] == "llamaindex"
    assert row["store"] == "llamaindex"
    assert row["target"] == "local_in_memory"
    assert row["status"] == "ready"


def test_bibliothekar_cli_query_applies_metadata_filters(tmp_path, capsys):
    source = tmp_path / "books"
    source.mkdir()
    (source / "therapie.txt").write_text("Depression Therapie Aktivierung Schlaf.", encoding="utf-8")
    (source / "technik.txt").write_text("Python Software Daten System Algorithmus.", encoding="utf-8")
    instances_dir = tmp_path / "instances"
    instance_dir = instances_dir / "Depressionsbot"
    instance_dir.mkdir(parents=True)
    (instance_dir / "Bot_Verhalten.md").write_text("## Bibliothekar\n- backend: local\n", encoding="utf-8")

    assert bibliothekar_cli_main(["--instances-dir", str(instances_dir), "--instance", "Depressionsbot", "index", "--source", str(source)]) == 0
    capsys.readouterr()

    assert (
        bibliothekar_cli_main(
            [
                "--instances-dir",
                str(instances_dir),
                "--instance",
                "Depressionsbot",
                "query",
                "System Therapie",
                "--category",
                "technik",
                "--keyword",
                "python",
                "--relative-path",
                "technik",
                "--extension",
                "txt",
                "--top-k",
                "3",
            ]
        )
        == 0
    )
    query_output = capsys.readouterr().out

    assert "selected=1" in query_output
    assert "technik.txt" in query_output
    assert "therapie.txt" not in query_output


def test_bibliothekar_cli_default_status_ignores_data_only_directories(tmp_path, capsys):
    instances_dir = tmp_path / "instances"
    configured = instances_dir / "Depressionsbot"
    configured.mkdir(parents=True)
    (configured / "Bot_Verhalten.md").write_text("## Bibliothekar\n- backend: local\n", encoding="utf-8")
    (instances_dir / "Bench" / "data").mkdir(parents=True)

    assert bibliothekar_cli_main(["--instances-dir", str(instances_dir), "status"]) == 0

    output = capsys.readouterr().out
    assert "Depressionsbot: backend=local" in output
    assert "Bench:" not in output

    assert bibliothekar_cli_main(["--instances-dir", str(instances_dir), "--instance", "Bench", "status"]) == 0
    explicit_output = capsys.readouterr().out
    assert "Bench: backend=local" in explicit_output


def test_bibliothekar_cli_default_instances_dir_is_project_root_relative(tmp_path, monkeypatch, capsys):
    import TeeBotus.bibliothekar.cli as bibliothekar_cli_module

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(bibliothekar_cli_module, "PROJECT_ROOT", tmp_path)
    instances_dir = tmp_path / "instances"
    configured = instances_dir / "Depressionsbot"
    configured.mkdir(parents=True)
    (configured / "Bot_Verhalten.md").write_text("## Bibliothekar\n- backend: local\n", encoding="utf-8")

    assert bibliothekar_cli_main(["status"]) == 0

    output = capsys.readouterr().out
    assert "Depressionsbot: backend=local" in output
    assert str(instances_dir) in output or "local" in output


def test_bibliothekar_cli_accepts_json_after_status_subcommand(tmp_path, capsys):
    instances_dir = tmp_path / "instances"
    instance_dir = instances_dir / "Depressionsbot"
    instance_dir.mkdir(parents=True)
    (instance_dir / "Bot_Verhalten.md").write_text("## Bibliothekar\n- backend: local\n", encoding="utf-8")

    assert bibliothekar_cli_main(["--instances-dir", str(instances_dir), "--instance", "Depressionsbot", "status", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["results"][0]["instance"] == "Depressionsbot"
    assert payload["results"][0]["backend"] == "local"


def test_bibliothekar_cli_accepts_json_after_query_subcommand(tmp_path, capsys):
    instances_dir = tmp_path / "instances"
    instance_dir = instances_dir / "Depressionsbot"
    instance_dir.mkdir(parents=True)
    (instance_dir / "Bot_Verhalten.md").write_text("## Bibliothekar\n- backend: local\n", encoding="utf-8")

    assert (
        bibliothekar_cli_main(
            [
                "--instances-dir",
                str(instances_dir),
                "--instance",
                "Depressionsbot",
                "query",
                "Schlafhygiene",
                "--source",
                "tests/fixtures/books",
                "--top-k",
                "1",
                "--json",
            ]
        )
        == 0
    )

    payload = json.loads(capsys.readouterr().out)
    assert payload["results"][0]["instance"] == "Depressionsbot"
    assert payload["results"][0]["backend"] == "local"
    assert payload["results"][0]["selected_ids"]


def _write_docx(path, paragraphs):
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body>"
        + "".join(f"<w:p><w:r><w:t>{paragraph}</w:t></w:r></w:p>" for paragraph in paragraphs)
        + "</w:body></w:document>"
    )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("word/document.xml", document)


def _write_epub(path, body):
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip")
        archive.writestr("OPS/chapter.xhtml", body)


def _plan2_chunk_meta(*, chunk_id="chunk", relative_path="quelle.txt", locator="Seite 1"):
    return {
        "chunk_id": chunk_id,
        "document_id": "doc_test",
        "source_id": "sha256:" + "a" * 64,
        "title": "Quelle",
        "author": "",
        "relative_path": relative_path,
        "file_path": relative_path,
        "file_sha256": "a" * 64,
        "file_type": relative_path.rsplit(".", 1)[-1],
        "language": "de",
        "locator": locator,
        "suffix": "." + relative_path.rsplit(".", 1)[-1],
        "page_start": 1,
        "page_end": 1,
        "chapter": "",
        "section": locator,
        "license": "private",
        "ingested_at": "2026-06-15T12:00:00+00:00",
        "chunk_index": 1,
        "embedding_model": "intfloat/multilingual-e5-small",
    }


class FakeDocument:
    def __init__(self, *, content, meta, id=None):
        self.content = content
        self.meta = meta
        self.id = id or meta.get("chunk_id", "")


class FakeDocumentStore:
    def __init__(self):
        self.documents = []
        self.filter_calls = []
        self.deleted_document_ids = []

    def write_documents(self, documents, **_kwargs):
        by_id = {document.id: document for document in self.documents}
        for document in documents:
            by_id[document.id] = document
        self.documents = list(by_id.values())

    def filter_documents(self, **kwargs):
        self.filter_calls.append(kwargs)
        return list(self.documents)

    def delete_documents(self, document_ids):
        ids = {str(document_id) for document_id in document_ids}
        self.deleted_document_ids.extend(sorted(ids))
        self.documents = [document for document in self.documents if str(document.id) not in ids]


class StrictWriteDocumentStore(FakeDocumentStore):
    def __init__(self):
        super().__init__()
        self.write_attempts = 0

    def write_documents(self, documents):
        self.write_attempts += 1
        super().write_documents(documents)


class BrokenDocumentStore:
    def filter_documents(self, **_kwargs):
        raise RuntimeError("qdrant unavailable")


class FilterRejectingDocumentStore(FakeDocumentStore):
    def __init__(self):
        super().__init__()
        self.rejected_filter_calls = 0
        self.unfiltered_calls = 0

    def filter_documents(self, **kwargs):
        self.filter_calls.append(kwargs)
        if kwargs.get("filters"):
            self.rejected_filter_calls += 1
            raise ValueError("unsupported filter syntax")
        self.unfiltered_calls += 1
        return list(self.documents)


class EmptyFilteredDocumentStore(FakeDocumentStore):
    def __init__(self):
        super().__init__()
        self.filtered_calls = 0
        self.unfiltered_calls = 0
        self.write_attempts = 0

    def write_documents(self, documents, **kwargs):
        self.write_attempts += 1
        super().write_documents(documents, **kwargs)

    def filter_documents(self, **kwargs):
        self.filter_calls.append(kwargs)
        if kwargs.get("filters"):
            self.filtered_calls += 1
            return []
        self.unfiltered_calls += 1
        return list(self.documents)


class NonPersistingDocumentStore(FakeDocumentStore):
    def __init__(self):
        super().__init__()
        self.write_attempts = 0

    def write_documents(self, documents, **_kwargs):
        self.write_attempts += 1
