from __future__ import annotations

import argparse
import contextlib
import errno
import hashlib
import heapq
import html
import io
import itertools
import json
import logging
import os
import re
import secrets
import stat as stat_module
import threading
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Iterable, Iterator
from xml.etree import ElementTree

try:
    import fcntl
except ImportError:  # pragma: no cover - fcntl is unavailable on non-POSIX platforms.
    fcntl = None  # type: ignore[assignment]

LOGGER = logging.getLogger("TeeBotus")

LIBRARY_DIRNAME = "Bibliothek"
LIBRARY_META_DIRNAME = ".bibliothekar"
LIBRARY_INDEX_FILENAME = "index.json"
LIBRARY_CHUNKS_FILENAME = "chunks.jsonl"
LIBRARY_LOCK_FILENAME = "storage.lock"
LIBRARY_SCHEMA_VERSION = 6
LIBRARY_STAGING_DIRNAMES = frozenset({"inbox", "accepted", "quarantine", "rejected"})
HARVEST_MANIFEST_FILENAME = "harvest_manifest.jsonl"
DEFAULT_EMBEDDING_MODEL = "intfloat/multilingual-e5-small"
DEFAULT_MAX_PROMPT_CHARS = 5000
DEFAULT_MAX_CHUNKS = 5
DEFAULT_MAX_QUOTE_CHARS = 900
MAX_GENERATED_ARTIFACT_BYTES = 2 * 1024 * 1024
MAX_HARVEST_MANIFEST_LINE_BYTES = 8 * 1024 * 1024
MAX_HARVEST_METADATA_FIELD_CHARS = 4096
MAX_CHUNK_STORE_LINE_BYTES = 8 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 4096
MAX_ARCHIVE_MEMBER_BYTES = 32 * 1024 * 1024
MAX_ARCHIVE_TEXT_BYTES = 64 * 1024 * 1024
MAX_ARCHIVE_COMPRESSION_RATIO = 200.0
MIN_ARCHIVE_RATIO_CHECK_BYTES = 1024 * 1024
MAX_TEXT_SOURCE_BYTES = 64 * 1024 * 1024
MAX_PDF_PAGES = 5000
MAX_PDF_TEXT_BYTES = 64 * 1024 * 1024
SUPPORTED_SUFFIXES = {".pdf", ".epub", ".docx", ".txt", ".md", ".markdown"}
REQUIRED_CITATION_CHUNK_FIELDS = (
    "chunk_id",
    "source_id",
    "title",
    "relative_path",
    "file_path",
    "file_sha256",
    "file_type",
    "language",
    "locator",
    "license",
    "ingested_at",
    "embedding_model",
)
FORBIDDEN_LIBRARY_SOURCE_PATH_PARTS = {
    "account_identities.json",
    "account_index.json",
    "account_memory_entries.jsonl",
    "account_memory_index.json",
    "account_profile.json",
    "account_secrets.json",
    "account_tombstone.json",
    "agent_state.json",
    "legacy_user_memory_entries.jsonl",
    "llm_state.json",
    "openai_state.json",
    "proactive_audit.jsonl",
    "proactive_dispatch_results.jsonl",
    "proactive_outbox.jsonl",
    "secret_verifier.json",
    "user_habbits_and_behave.md",
    "user_memory_entries.jsonl",
    "user_memory_index.json",
}
FORBIDDEN_LIBRARY_SOURCE_PATH_SEGMENTS = {
    ("data", "accounts"),
    ("data", "users"),
}
STOPWORDS = {
    "aber",
    "alle",
    "alles",
    "als",
    "also",
    "auch",
    "auf",
    "aus",
    "bei",
    "bin",
    "bis",
    "das",
    "dass",
    "dem",
    "den",
    "der",
    "des",
    "die",
    "dies",
    "ein",
    "eine",
    "einem",
    "einen",
    "einer",
    "eines",
    "fuer",
    "hat",
    "ich",
    "ist",
    "mit",
    "nicht",
    "oder",
    "sich",
    "sie",
    "und",
    "von",
    "war",
    "was",
    "wenn",
    "wie",
    "wird",
    "zur",
}
CATEGORY_KEYWORDS = {
    "psychologie": {
        "depression",
        "depressiv",
        "angst",
        "therapie",
        "psychotherapie",
        "trauma",
        "kognition",
        "gefuehl",
        "emotion",
        "stress",
        "schlaf",
    },
    "medizin": {"medizin", "arzt", "symptom", "diagnose", "behandlung", "patient", "klinik", "krankheit"},
    "philosophie": {"philosophie", "ethik", "moral", "bewusstsein", "wahrheit", "sinn"},
    "technik": {"software", "computer", "python", "daten", "system", "modell", "algorithmus"},
    "recht": {"recht", "gesetz", "vertrag", "urteil", "pflicht", "datenschutz"},
    "alltag": {"arbeit", "lernen", "wohnung", "familie", "termin", "organisation"},
    "literatur": {"roman", "gedicht", "kapitel", "figur", "erzaehlung", "autor"},
}


@dataclass(frozen=True)
class BibliothekarSelection:
    prompt_text: str
    selected_ids: tuple[str, ...]


@dataclass(frozen=True)
class _BibliothekarStorage:
    library_fd: int
    meta_fd: int


def _open_or_create_storage_directory(parent_fd: int, name: str, flags: int) -> int:
    try:
        return os.open(name, flags, dir_fd=parent_fd)
    except FileNotFoundError:
        try:
            os.mkdir(name, mode=0o700, dir_fd=parent_fd)
        except FileExistsError:
            pass
        try:
            return os.open(name, flags, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                raise OSError(f"Bibliothekar refuses symlinked storage component: {name}") from exc
            raise
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise OSError(f"Bibliothekar refuses symlinked storage component: {name}") from exc
        raise


def _directory_path_matches_fd(path: Path, directory_fd: int) -> bool:
    try:
        path_stat = path.stat()
        descriptor_stat = os.fstat(directory_fd)
    except OSError:
        return False
    return (
        stat_module.S_ISDIR(path_stat.st_mode)
        and (path_stat.st_dev, path_stat.st_ino) == (descriptor_stat.st_dev, descriptor_stat.st_ino)
    )


class BibliothekarStore:
    def __init__(self, instance_name: str, instances_dir: str | Path = "instances") -> None:
        normalized_instance_name = str(instance_name or "default").strip() or "default"
        instance_path = Path(normalized_instance_name)
        if (
            normalized_instance_name in {".", ".."}
            or instance_path.is_absolute()
            or instance_path.name != normalized_instance_name
            or "/" in normalized_instance_name
            or "\\" in normalized_instance_name
            or "\0" in normalized_instance_name
        ):
            raise ValueError("Bibliothekar instance_name must be a single folder name")
        self.instance_name = normalized_instance_name
        self.instances_dir = Path(instances_dir)
        self._storage_thread_lock = threading.RLock()

    @property
    def library_dir(self) -> Path:
        return self.instances_dir / self.instance_name / "data" / LIBRARY_DIRNAME

    @property
    def meta_dir(self) -> Path:
        return self.library_dir / LIBRARY_META_DIRNAME

    @property
    def index_path(self) -> Path:
        return self.meta_dir / LIBRARY_INDEX_FILENAME

    @property
    def chunks_path(self) -> Path:
        return self.meta_dir / LIBRARY_CHUNKS_FILENAME

    @property
    def lock_path(self) -> Path:
        return self.meta_dir / LIBRARY_LOCK_FILENAME

    @contextlib.contextmanager
    def _storage_lock(self):
        if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
            raise OSError("secure no-follow Bibliothekar storage is unavailable")
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        with self._storage_thread_lock:
            self.instances_dir.mkdir(parents=True, exist_ok=True)
            with contextlib.ExitStack() as stack:
                instances_fd = os.open(self.instances_dir, directory_flags)
                stack.callback(os.close, instances_fd)
                instance_fd = _open_or_create_storage_directory(instances_fd, self.instance_name, directory_flags)
                stack.callback(os.close, instance_fd)
                data_fd = _open_or_create_storage_directory(instance_fd, "data", directory_flags)
                stack.callback(os.close, data_fd)
                library_fd = _open_or_create_storage_directory(data_fd, LIBRARY_DIRNAME, directory_flags)
                stack.callback(os.close, library_fd)
                meta_fd = _open_or_create_storage_directory(library_fd, LIBRARY_META_DIRNAME, directory_flags)
                stack.callback(os.close, meta_fd)
                if stat_module.S_IMODE(os.fstat(meta_fd).st_mode) != 0o700:
                    os.fchmod(meta_fd, 0o700)
                storage = _BibliothekarStorage(library_fd=library_fd, meta_fd=meta_fd)
                if fcntl is None:
                    yield storage
                    return
                lock_flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
                lock_fd = os.open(self.lock_path.name, lock_flags, 0o600, dir_fd=meta_fd)
                try:
                    lock_stat = os.fstat(lock_fd)
                    if not stat_module.S_ISREG(lock_stat.st_mode) or lock_stat.st_nlink != 1:
                        raise OSError("unsafe Bibliothekar storage lock")
                    if stat_module.S_IMODE(lock_stat.st_mode) != 0o600:
                        os.fchmod(lock_fd, 0o600)
                    with os.fdopen(lock_fd, "a+b") as handle:
                        lock_fd = -1
                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                        try:
                            yield storage
                        finally:
                            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                finally:
                    if lock_fd >= 0:
                        os.close(lock_fd)

    def ensure(self) -> Path:
        with self._storage_lock() as storage:
            self._ensure_current_unlocked(storage)
        return self.library_dir

    def ingest_markdown_artifact(
        self,
        text: str,
        *,
        metadata: dict[str, Any] | None = None,
    ) -> Path:
        from TeeBotus.bibliothekar.source_harvester import SourceHarvester

        data = str(text or "").encode("utf-8")
        if not data:
            raise ValueError("generated Bibliothekar artifact must not be empty")
        if len(data) > MAX_GENERATED_ARTIFACT_BYTES:
            raise ValueError("generated Bibliothekar artifact is too large")
        digest = hashlib.sha256(data).hexdigest()
        with self._storage_lock() as storage:
            harvester = SourceHarvester(self.library_dir, library_fd=storage.library_fd)
            harvester.prepare()
            temporary_path = self.library_dir / "inbox" / f"generated-{digest[:24]}.md"
            if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
                raise OSError("secure generated-artifact staging is unavailable")
            directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
            inbox_fd = os.open("inbox", directory_flags, dir_fd=storage.library_fd)
            try:
                existing_flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
                try:
                    existing_fd = os.open(temporary_path.name, existing_flags, dir_fd=inbox_fd)
                except FileNotFoundError:
                    create_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
                    fd = os.open(temporary_path.name, create_flags, 0o600, dir_fd=inbox_fd)
                    try:
                        os.fchmod(fd, 0o600)
                        with os.fdopen(fd, "wb") as handle:
                            fd = -1
                            handle.write(data)
                    finally:
                        if fd >= 0:
                            os.close(fd)
                else:
                    with os.fdopen(existing_fd, "rb") as existing:
                        existing_stat = os.fstat(existing.fileno())
                        if not stat_module.S_ISREG(existing_stat.st_mode) or _binary_stream_sha256(existing) != digest:
                            raise ValueError("generated Bibliothekar staging path is unsafe")
                try:
                    result = harvester.harvest_path(
                        temporary_path,
                        metadata={
                            "title": "Generated Bibliothekar artifact",
                            "license": "private-generated-reference",
                            **dict(metadata or {}),
                        },
                        copy=False,
                    )
                finally:
                    try:
                        os.unlink(temporary_path.name, dir_fd=inbox_fd)
                    except FileNotFoundError:
                        pass
            finally:
                os.close(inbox_fd)
            staged_path = result.stored_path or result.duplicate_of
            if result.route != "accepted" or staged_path is None:
                raise ValueError(f"generated Bibliothekar artifact was routed to {result.route}")
            promoted = harvester.promote_accepted(staged_path, copy=False)
            if not _directory_path_matches_fd(self.library_dir, storage.library_fd):
                raise OSError("Bibliothekar storage path changed during generated-artifact ingest")
            self._rebuild_unlocked(storage)
            if not _directory_path_matches_fd(self.library_dir, storage.library_fd):
                raise OSError("Bibliothekar storage path changed during generated-artifact ingest")
            return promoted.promoted_path

    def rebuild(self) -> dict[str, Any]:
        with self._storage_lock() as storage:
            return self._rebuild_unlocked(storage)

    def rebuild_snapshot(self) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        with self._storage_lock() as storage:
            index = self._rebuild_unlocked(storage)
            return index, _read_chunks(self.chunks_path, directory_fd=storage.meta_fd)

    def ensure_current(self) -> None:
        with self._storage_lock() as storage:
            self._ensure_current_unlocked(storage)

    def _ensure_current_unlocked(self, storage: _BibliothekarStorage) -> dict[str, Any]:
        index = _read_json(self.index_path, directory_fd=storage.meta_fd)
        if (
            not isinstance(index, dict)
            or _index_is_stale(index, self.library_dir, library_fd=storage.library_fd)
            or _chunk_store_is_stale(index, self.chunks_path, directory_fd=storage.meta_fd)
        ):
            return self._rebuild_unlocked(storage)
        return index

    def read_chunks(self) -> list[dict[str, Any]]:
        with self._storage_lock() as storage:
            self._ensure_current_unlocked(storage)
            return _read_chunks(self.chunks_path, directory_fd=storage.meta_fd)

    def read_index(self) -> dict[str, Any]:
        with self._storage_lock() as storage:
            return self._ensure_current_unlocked(storage)

    def read_snapshot(self) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        with self._storage_lock() as storage:
            index = self._ensure_current_unlocked(storage)
            chunks = _read_chunks(self.chunks_path, directory_fd=storage.meta_fd)
            return index, chunks

    def select(
        self,
        query_text: str,
        *,
        max_prompt_chars: int = DEFAULT_MAX_PROMPT_CHARS,
        max_chunks: int = DEFAULT_MAX_CHUNKS,
        max_quote_chars: int = DEFAULT_MAX_QUOTE_CHARS,
    ) -> BibliothekarSelection:
        if max_prompt_chars < 1 or max_chunks < 1:
            return BibliothekarSelection("", ())
        with self._storage_lock() as storage:
            index = self._ensure_current_unlocked(storage)
            chunk_count = _index_integer(index.get("chunk_count"))
            if chunk_count is None or chunk_count < 1:
                return BibliothekarSelection("", ())
            chunks = (
                chunk
                for chunk in _iter_chunks(self.chunks_path, directory_fd=storage.meta_fd)
                if _chunk_has_required_citation_metadata(chunk)
            )
            selected = _rank_chunks(chunks, query_text, limit=max_chunks)
            prompt_items: list[dict[str, Any]] = []
            selected_ids: list[str] = []
            for chunk in selected:
                item = _chunk_prompt_item(chunk, max_quote_chars=max_quote_chars)
                candidate = _prompt_payload(index, [*prompt_items, item])
                candidate_text = json.dumps(candidate, ensure_ascii=False, indent=2)
                if len(candidate_text) > max_prompt_chars:
                    if prompt_items:
                        break
                    item["quote"] = _clip(str(item.get("quote", "")), max(200, max_prompt_chars // 3))
                    candidate_text = json.dumps(_prompt_payload(index, [item]), ensure_ascii=False, indent=2)
                    if len(candidate_text) > max_prompt_chars:
                        break
                prompt_items.append(item)
                selected_ids.append(str(item["chunk_id"]))
            if not prompt_items:
                return BibliothekarSelection("", ())
            return BibliothekarSelection(
                prompt_text=json.dumps(_prompt_payload(index, prompt_items), ensure_ascii=False, indent=2),
                selected_ids=tuple(selected_ids),
            )

    def _rebuild_unlocked(self, storage: _BibliothekarStorage) -> dict[str, Any]:
        now = _utc_timestamp()
        source_metadata, harvest_manifest_signature = _read_harvest_manifest_state(
            self.library_dir,
            library_fd=storage.library_fd,
        )
        documents: dict[str, Any] = {}
        chunk_count = 0
        category_counts: dict[str, int] = {}
        topic_counts: dict[str, int] = {}
        topic_terms_seen = 0
        chunk_store_digest = hashlib.sha256()

        def document_chunk_lines(path: Path) -> Iterator[str]:
            nonlocal chunk_count, topic_terms_seen
            try:
                document, document_chunks = _index_document(
                    path,
                    self.library_dir,
                    now,
                    source_metadata,
                    library_fd=storage.library_fd,
                )
            except OSError as exc:
                LOGGER.warning("Skipped unsafe or unavailable Bibliothek document %s: %s", path, exc)
                return
            documents[str(document["document_id"])] = document
            for chunk in document_chunks:
                chunk["instance_name"] = self.instance_name
                chunk_count += 1
                categories = chunk.get("categories") if isinstance(chunk.get("categories"), list) else []
                for category in categories:
                    category_key = str(category)
                    category_counts[category_key] = category_counts.get(category_key, 0) + 1
                remaining_topic_terms = 100000 - topic_terms_seen
                if remaining_topic_terms > 0:
                    topic_text = " ".join(chunk.get("topics", []))
                    for keyword in _keywords(topic_text, limit=remaining_topic_terms):
                        topic_counts[keyword] = topic_counts.get(keyword, 0) + 1
                        topic_terms_seen += 1
                line = json.dumps(chunk, ensure_ascii=False, sort_keys=True) + "\n"
                chunk_store_digest.update(line.encode("utf-8"))
                yield line

        def chunk_lines() -> Iterator[str]:
            for path in _iter_document_paths(self.library_dir, library_fd=storage.library_fd):
                yield from document_chunk_lines(path)

        _write_text_atomically(self.chunks_path, chunk_lines(), directory_fd=storage.meta_fd)
        chunk_store_stat = os.stat(self.chunks_path.name, dir_fd=storage.meta_fd, follow_symlinks=False)
        index = {
            "schema_version": LIBRARY_SCHEMA_VERSION,
            "scope": "instance_library",
            "instance_name": self.instance_name,
            "library_dir": str(self.library_dir),
            "created_at": now,
            "updated_at": now,
            "harvest_manifest": harvest_manifest_signature,
            "documents": documents,
            "chunk_store": LIBRARY_CHUNKS_FILENAME,
            "chunk_store_sha256": chunk_store_digest.hexdigest(),
            "chunk_store_size_bytes": int(chunk_store_stat.st_size),
            "chunk_store_mtime_ns": int(chunk_store_stat.st_mtime_ns),
            "chunk_store_ctime_ns": int(chunk_store_stat.st_ctime_ns),
            "chunk_store_inode": int(chunk_store_stat.st_ino),
            "chunk_count": chunk_count,
            "categories": dict(sorted(category_counts.items(), key=lambda item: item[1], reverse=True)),
            "topics": _top_counted_keywords(topic_counts, limit=48),
        }
        _write_json(self.index_path, index, directory_fd=storage.meta_fd)
        return index


def select_bibliothekar_context(
    instance_name: str,
    instances_dir: str | Path,
    query_text: str,
    *,
    max_prompt_chars: int = DEFAULT_MAX_PROMPT_CHARS,
    max_chunks: int = DEFAULT_MAX_CHUNKS,
    max_quote_chars: int = DEFAULT_MAX_QUOTE_CHARS,
) -> str:
    try:
        return BibliothekarStore(instance_name, instances_dir).select(
            query_text,
            max_prompt_chars=max_prompt_chars,
            max_chunks=max_chunks,
            max_quote_chars=max_quote_chars,
        ).prompt_text
    except OSError:
        LOGGER.exception("Failed to prepare Bibliothekar context for instance=%s.", instance_name)
        return ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Index TeeBotus Bibliothek folders.")
    parser.add_argument("--instances-dir", default="instances")
    parser.add_argument("--instance", action="append", default=[])
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    instances_dir = Path(args.instances_dir)
    instance_names = tuple(args.instance) or tuple(_discover_instances(instances_dir))
    results = []
    for instance_name in instance_names:
        store = BibliothekarStore(instance_name, instances_dir)
        index = store.rebuild()
        results.append(
            {
                "instance": instance_name,
                "library_dir": str(store.library_dir),
                "documents": len(index.get("documents", {})),
                "chunks": int(index.get("chunk_count") or 0),
            }
        )
    if args.json:
        print(json.dumps({"results": results}, ensure_ascii=False, indent=2))
    else:
        for result in results:
            print(
                "{instance}: {documents} Dokumente, {chunks} Chunks, Ordner: {library_dir}".format(
                    **result
                )
            )
    return 0


def _discover_instances(instances_dir: Path) -> Iterable[str]:
    if not instances_dir.is_dir():
        return ()
    return (
        path.name
        for path in sorted(instances_dir.iterdir())
        if path.is_dir()
        and not path.is_symlink()
        and (path / "data").is_dir()
        and not (path / "data").is_symlink()
    )


def _iter_document_paths(library_dir: Path, *, library_fd: int | None = None) -> Iterable[Path]:
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
        raise OSError("secure no-follow directory traversal is unavailable")
    directory_flags = os.O_RDONLY | os.O_CLOEXEC | os.O_DIRECTORY | os.O_NOFOLLOW

    def walk(directory_fd: int, relative_dir: Path) -> Iterator[Path]:
        with os.scandir(directory_fd) as entries:
            sorted_entries = sorted(entries, key=lambda entry: entry.name)
        for entry in sorted_entries:
            relative_path = relative_dir / entry.name
            path = library_dir / relative_path
            if entry.is_symlink():
                continue
            if entry.is_dir(follow_symlinks=False):
                if not _is_allowed_library_source_path(path, library_dir):
                    continue
                child_fd = os.open(entry.name, directory_flags, dir_fd=directory_fd)
                try:
                    yield from walk(child_fd, relative_path)
                finally:
                    os.close(child_fd)
                continue
            if (
                entry.is_file(follow_symlinks=False)
                and _is_allowed_library_source_path(path, library_dir)
                and path.suffix.casefold() in SUPPORTED_SUFFIXES
            ):
                yield path

    def paths() -> Iterator[Path]:
        try:
            root_fd = os.dup(library_fd) if library_fd is not None else os.open(library_dir, directory_flags)
        except FileNotFoundError:
            return
        try:
            yield from walk(root_fd, Path())
        finally:
            os.close(root_fd)

    return paths()


@contextlib.contextmanager
def _open_library_document(
    path: Path,
    library_dir: Path,
    *,
    library_fd: int | None = None,
) -> Iterator[tuple[BinaryIO, os.stat_result]]:
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
        raise OSError("secure no-follow file access is unavailable")
    if not _is_allowed_library_source_path(path, library_dir):
        raise OSError("unsafe Bibliothekar source path")
    relative_path = path.relative_to(library_dir)
    directory_flags = os.O_RDONLY | os.O_CLOEXEC | os.O_DIRECTORY | os.O_NOFOLLOW
    file_flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
    with contextlib.ExitStack() as stack:
        directory_fd = os.dup(library_fd) if library_fd is not None else os.open(library_dir, directory_flags)
        stack.callback(os.close, directory_fd)
        for part in relative_path.parts[:-1]:
            directory_fd = os.open(part, directory_flags, dir_fd=directory_fd)
            stack.callback(os.close, directory_fd)
        file_fd = os.open(relative_path.name, file_flags, dir_fd=directory_fd)
        try:
            source = os.fdopen(file_fd, "rb")
        except Exception:
            os.close(file_fd)
            raise
        with source:
            source_stat = os.fstat(source.fileno())
            if not stat_module.S_ISREG(source_stat.st_mode) or source_stat.st_nlink != 1:
                raise OSError("Bibliothekar source is not an exclusive regular file")
            yield source, source_stat


@contextlib.contextmanager
def _open_regular_file_nofollow(
    path: Path,
    *,
    directory_fd: int | None = None,
) -> Iterator[tuple[BinaryIO, os.stat_result]]:
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
        raise OSError("secure no-follow file access is unavailable")
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    parent_fd = os.dup(directory_fd) if directory_fd is not None else os.open(path.parent, directory_flags)
    try:
        file_fd = os.open(path.name, file_flags, dir_fd=parent_fd)
        try:
            source = os.fdopen(file_fd, "rb")
        except Exception:
            os.close(file_fd)
            raise
        with source:
            source_stat = os.fstat(source.fileno())
            if not stat_module.S_ISREG(source_stat.st_mode) or source_stat.st_nlink != 1:
                raise OSError("path is not an exclusive regular file")
            yield source, source_stat
    finally:
        os.close(parent_fd)


def _is_allowed_library_source_path(path: Path, library_dir: Path) -> bool:
    try:
        relative_path = path.relative_to(library_dir)
    except ValueError:
        return False
    normalized = relative_path.as_posix().strip().casefold()
    if not normalized or normalized.startswith("/") or normalized.startswith("../") or "/../" in normalized:
        return False
    parts = tuple(part for part in normalized.split("/") if part and part != ".")
    if not parts:
        return False
    if any(part == ".." for part in parts):
        return False
    if parts[0] in LIBRARY_STAGING_DIRNAMES:
        return False
    if LIBRARY_META_DIRNAME.casefold() in parts:
        return False
    if any(part in FORBIDDEN_LIBRARY_SOURCE_PATH_PARTS for part in parts):
        return False
    if any(_path_contains_segments(parts, forbidden) for forbidden in FORBIDDEN_LIBRARY_SOURCE_PATH_SEGMENTS):
        return False
    return True


def _read_harvest_source_metadata(library_dir: Path) -> dict[str, dict[str, Any]]:
    try:
        metadata, _signature = _read_harvest_manifest_state(library_dir)
    except OSError:
        return {}
    return metadata


def _read_harvest_manifest_state(
    library_dir: Path,
    *,
    library_fd: int | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    manifest_path = library_dir / HARVEST_MANIFEST_FILENAME
    try:
        with _open_library_document(manifest_path, library_dir, library_fd=library_fd) as (source, source_stat):
            digest = hashlib.sha256()
            metadata = _harvest_source_metadata_from_rows(
                library_dir,
                _iter_harvest_manifest_stream_rows(source, digest),
                library_fd=library_fd,
            )
            final_stat = os.fstat(source.fileno())
            if _file_generation(source_stat) != _file_generation(final_stat):
                raise OSError("Bibliothekar harvest manifest changed while rebuilding")
            return metadata, _harvest_manifest_signature_from_stat(final_stat, digest.hexdigest())
    except FileNotFoundError:
        return {}, _harvest_manifest_signature_from_snapshot(None)


def _file_generation(source_stat: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        int(source_stat.st_dev),
        int(source_stat.st_ino),
        int(source_stat.st_size),
        int(source_stat.st_mtime_ns),
        int(source_stat.st_ctime_ns),
    )


def _read_harvest_manifest_snapshot(library_dir: Path) -> tuple[bytes, os.stat_result] | None:
    manifest_path = library_dir / HARVEST_MANIFEST_FILENAME
    try:
        with _open_library_document(manifest_path, library_dir) as (source, source_stat):
            return source.read(), source_stat
    except FileNotFoundError:
        return None


def _harvest_source_metadata_from_snapshot(
    library_dir: Path,
    snapshot: tuple[bytes, os.stat_result] | None,
) -> dict[str, dict[str, Any]]:
    if snapshot is None:
        return {}
    return _harvest_source_metadata_from_rows(library_dir, _iter_harvest_manifest_rows(snapshot[0]))


def _harvest_source_metadata_from_rows(
    library_dir: Path,
    rows: Iterable[dict[str, Any]],
    *,
    library_fd: int | None = None,
) -> dict[str, dict[str, Any]]:
    accepted_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    accepted_by_hash: dict[str, dict[str, Any]] = {}
    promoted_rows: dict[tuple[str, str, str], None] = {}
    for row in rows:
        if _manifest_token(row.get("event")) == "promoted":
            sha256 = _manifest_sha256(row.get("sha256"))
            promoted_text = str(row.get("stored_path") or "").strip()
            source_value = row.get("source_path")
            source_text = source_value.strip() if isinstance(source_value, str) else ""
            if sha256 and promoted_text:
                promoted_rows[(sha256, promoted_text, source_text)] = None
            continue
        if _manifest_token(row.get("route")) != "accepted":
            continue
        sha256 = _manifest_sha256(row.get("sha256"))
        stored_path = str(row.get("stored_path") or "").strip()
        if not sha256 or not stored_path or not _manifest_ingest_accepted(row.get("accepted_for_ingest")):
            continue
        accepted_path = _manifest_library_storage_path(
            library_dir,
            stored_path,
            "accepted",
            library_fd=library_fd,
        )
        if accepted_path is None:
            continue
        accepted_metadata = _source_metadata_from_harvest_row(row)
        accepted_by_key[(sha256, _manifest_path_key(accepted_path, library_dir=library_dir, library_fd=library_fd))] = accepted_metadata
        accepted_by_hash[sha256] = accepted_metadata
    metadata: dict[str, dict[str, Any]] = {}
    promoted_hash_matches: dict[tuple[str, str], bool] = {}
    for sha256, promoted_text, source_value in promoted_rows:
        promoted_path = _manifest_library_storage_path(
            library_dir,
            promoted_text,
            library_fd=library_fd,
        )
        if promoted_path is None:
            continue
        hash_match_key = (
            _manifest_path_key(promoted_path, library_dir=library_dir, library_fd=library_fd),
            sha256,
        )
        matches_hash = promoted_hash_matches.get(hash_match_key)
        if matches_hash is None:
            matches_hash = (
                _manifest_file_matches_sha256(promoted_path, sha256)
                if library_fd is None
                else _manifest_file_matches_sha256(
                    promoted_path,
                    sha256,
                    library_dir=library_dir,
                    library_fd=library_fd,
                )
            )
            promoted_hash_matches[hash_match_key] = matches_hash
        if not matches_hash:
            continue
        source_path = _manifest_library_storage_path(
            library_dir,
            source_value,
            "accepted",
            library_fd=library_fd,
        )
        accepted = (
            accepted_by_key.get(
                (sha256, _manifest_path_key(source_path, library_dir=library_dir, library_fd=library_fd))
            )
            if source_path is not None
            else None
        ) or accepted_by_hash.get(sha256)
        if not accepted:
            continue
        if library_fd is None:
            try:
                relative_path = promoted_path.resolve(strict=False).relative_to(library_dir.resolve(strict=False)).as_posix()
            except ValueError:
                continue
        else:
            relative_path = promoted_path.relative_to(library_dir).as_posix()
        metadata[relative_path] = dict(accepted)
    return metadata


def _iter_harvest_manifest_rows(payload: bytes) -> Iterator[dict[str, Any]]:
    for line in io.BytesIO(payload):
        row = _parse_harvest_manifest_row(line)
        if row is not None:
            yield row


def _iter_harvest_manifest_stream_rows(source: BinaryIO, digest: Any) -> Iterator[dict[str, Any]]:
    digest_buffer = bytearray()

    def update_digest(block: bytes) -> None:
        if len(block) >= 1024 * 1024:
            if digest_buffer:
                digest.update(digest_buffer)
                digest_buffer.clear()
            digest.update(block)
            return
        digest_buffer.extend(block)
        if len(digest_buffer) >= 1024 * 1024:
            digest.update(digest_buffer)
            digest_buffer.clear()

    try:
        while line := source.readline(MAX_HARVEST_MANIFEST_LINE_BYTES + 1):
            update_digest(line)
            if len(line) > MAX_HARVEST_MANIFEST_LINE_BYTES:
                while line and not line.endswith(b"\n"):
                    line = source.readline(MAX_HARVEST_MANIFEST_LINE_BYTES + 1)
                    if line:
                        update_digest(line)
                continue
            row = _parse_harvest_manifest_row(line)
            if row is not None:
                yield row
    finally:
        if digest_buffer:
            digest.update(digest_buffer)


def _parse_harvest_manifest_row(line: bytes) -> dict[str, Any] | None:
    try:
        row = json.loads(line.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return None
    return row if isinstance(row, dict) else None


def _source_metadata_from_harvest_row(row: dict[str, Any]) -> dict[str, Any]:
    source = row.get("source") if isinstance(row.get("source"), dict) else {}
    source_metadata = source.get("metadata") if isinstance(source.get("metadata"), dict) else {}
    decision = row.get("decision") if isinstance(row.get("decision"), dict) else {}
    status = _manifest_metadata_text(decision.get("status"))
    return {
        "title": _manifest_metadata_text(source_metadata.get("title")),
        "license": _manifest_metadata_text(source_metadata.get("license")),
        "source_quality": _source_quality_from_source_status(status),
        "citation_quality": _citation_quality_from_source_status(status),
        "source_quality_reason": _manifest_metadata_text(decision.get("reason")),
        "source_requires_human_review": _coerce_bool(decision.get("requires_human_review")),
        "source_harvest_route": _manifest_token(row.get("route")) or "accepted",
    }


def _manifest_metadata_text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:MAX_HARVEST_METADATA_FIELD_CHARS]


def _manifest_token(value: object) -> str:
    return str(value or "").strip().casefold()


def _manifest_sha256(value: object) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if len(text) != 64:
        return ""
    normalized = text.casefold()
    if any(character not in "0123456789abcdef" for character in normalized):
        return ""
    return normalized


def _manifest_ingest_accepted(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if not isinstance(value, str):
        return False
    return _manifest_token(value) in {"1", "true", "wahr", "yes", "ja", "j", "y", "on"}


def _source_quality_from_source_status(status: str) -> str:
    normalized = str(status or "").strip().casefold()
    if normalized in {"trusted", "usable", "weak", "unreviewed"}:
        return normalized
    if normalized in {"reject", "rejected"}:
        return "rejected"
    return "unreviewed"


def _citation_quality_from_source_status(status: str) -> str:
    normalized = str(status or "").strip().casefold()
    if normalized in {"trusted", "usable", "weak"}:
        return normalized
    if normalized in {"reject", "rejected"}:
        return "rejected"
    return "unreviewed"


def _coerce_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value).strip().casefold()
    if text in {"", "0", "false", "falsch", "no", "nein", "n", "off"}:
        return False
    if text in {"1", "true", "wahr", "yes", "ja", "j", "y", "on"}:
        return True
    return bool(value)


def _manifest_path_under(library_dir: Path, value: object, subdir: str) -> bool:
    return _manifest_library_path(library_dir, value, subdir) is not None


def _manifest_library_relative_path(library_dir: Path, value: object, subdir: str | None = None) -> Path | None:
    if not isinstance(value, str):
        return None
    text = value.strip().replace("\\", "/")
    if not text or "\0" in text or _looks_like_absolute_or_uri_source_path(text.casefold()):
        return None
    raw_path = Path(text)
    if any(part == ".." for part in raw_path.parts):
        return None
    root_absolute = library_dir.absolute()
    candidates: list[Path] = []
    if raw_path.is_absolute():
        try:
            candidates.append(raw_path.relative_to(root_absolute))
        except ValueError:
            return None
    else:
        try:
            candidates.append(raw_path.relative_to(library_dir))
        except ValueError:
            pass
        prefixed = _manifest_relative_from_library_prefix(raw_path, root_absolute)
        if prefixed is not None:
            candidates.append(prefixed)
        candidates.append(raw_path)
    for relative in dict.fromkeys(candidates):
        if not relative.parts or relative.is_absolute() or any(part in {"", ".."} for part in relative.parts):
            continue
        if subdir is not None and relative.parts[0] != subdir:
            continue
        return relative
    return None


def _manifest_library_storage_path(
    library_dir: Path,
    value: object,
    subdir: str | None = None,
    *,
    library_fd: int | None = None,
) -> Path | None:
    if library_fd is None:
        return _manifest_library_path(library_dir, value, subdir)
    relative = _manifest_library_relative_path(library_dir, value, subdir)
    return library_dir / relative if relative is not None else None


def _manifest_library_path(library_dir: Path, value: object, subdir: str | None = None) -> Path | None:
    root = (library_dir / subdir if subdir else library_dir).resolve(strict=False)
    for candidate in _manifest_path_candidates(library_dir, value):
        try:
            resolved = candidate.resolve(strict=False)
            resolved.relative_to(root)
        except (OSError, ValueError):
            continue
        return resolved
    return None


def _manifest_path_candidates(library_dir: Path, value: object) -> tuple[Path, ...]:
    text = str(value or "").strip()
    if not text:
        return ()
    normalized_path_text = text.replace("\\", "/")
    normalized_text = normalized_path_text.casefold()
    if _looks_like_absolute_or_uri_source_path(normalized_text):
        return ()
    raw_path = Path(normalized_path_text)
    if any(part == ".." for part in raw_path.parts):
        return ()
    if raw_path.is_absolute():
        return (raw_path,)
    candidates: list[Path] = []
    library_resolved = library_dir.resolve(strict=False)
    try:
        candidates.append(library_resolved / raw_path.relative_to(library_dir))
    except ValueError:
        pass
    relative_from_library_prefix = _manifest_relative_from_library_prefix(raw_path, library_resolved)
    if relative_from_library_prefix is not None:
        candidates.append(library_resolved / relative_from_library_prefix)
    candidates.append(library_resolved / raw_path)
    candidates.append(raw_path)
    return tuple(dict.fromkeys(candidates))


def _manifest_relative_from_library_prefix(raw_path: Path, library_dir: Path) -> Path | None:
    raw_parts = tuple(part for part in raw_path.parts if part)
    library_parts = tuple(part for part in library_dir.parts if part and part != library_dir.anchor)
    for length in range(min(len(raw_parts), len(library_parts)), 0, -1):
        if raw_parts[:length] == library_parts[-length:]:
            remainder = raw_parts[length:]
            return Path(*remainder) if remainder else Path(".")
    return None


def _manifest_path_key(
    path: Path,
    *,
    library_dir: Path | None = None,
    library_fd: int | None = None,
) -> str:
    if library_fd is not None and library_dir is not None:
        try:
            return path.relative_to(library_dir).as_posix()
        except ValueError:
            return ""
    return path.resolve(strict=False).as_posix()


def _manifest_file_matches_sha256(
    path: Path,
    sha256: str,
    *,
    library_dir: Path | None = None,
    library_fd: int | None = None,
) -> bool:
    expected = str(sha256 or "").strip().casefold()
    if not expected:
        return False
    if library_fd is not None:
        if library_dir is None:
            return False
        try:
            with _open_library_document(path, library_dir, library_fd=library_fd) as (source, _source_stat):
                return _binary_stream_sha256(source).casefold() == expected
        except OSError:
            return False
    try:
        return path.is_file() and not path.is_symlink() and _file_sha256(path).casefold() == expected
    except OSError:
        return False


def _index_document(
    path: Path,
    library_dir: Path,
    now: str,
    source_metadata: dict[str, dict[str, Any]] | None = None,
    *,
    library_fd: int | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    relative_path = path.relative_to(library_dir).as_posix()
    source_meta = dict((source_metadata or {}).get(relative_path) or {})
    document_id = _stable_id("doc", relative_path)
    error = ""
    sections: list[tuple[str, str]] = []
    with _open_library_document(path, library_dir, library_fd=library_fd) as (source, source_stat):
        file_sha256 = _binary_stream_sha256(source)
        try:
            sections = _extract_sections(path, source)
        except Exception as exc:  # noqa: BLE001 - document extractors must not break bot startup.
            error = f"{type(exc).__name__}: {exc}"[:300]
            LOGGER.warning("Failed to index Bibliothek document %s: %s", path, exc)
    source_id = f"sha256:{file_sha256}"
    file_type = path.suffix.casefold().lstrip(".")
    language = "de"
    title = str(source_meta.get("title") or _document_title(path)).strip() or _document_title(path)
    author = _document_author(path)
    license_value = str(source_meta.get("license") or "private").strip() or "private"
    source_quality = str(source_meta.get("source_quality") or "unreviewed").strip() or "unreviewed"
    citation_quality = str(source_meta.get("citation_quality") or _citation_quality_from_source_status(source_quality)).strip() or "unreviewed"
    source_quality_reason = str(source_meta.get("source_quality_reason") or "").strip()
    source_requires_human_review = _coerce_bool(source_meta.get("source_requires_human_review"))
    source_harvest_route = str(source_meta.get("source_harvest_route") or "manual").strip() or "manual"
    document_text = " ".join(section_text for _, section_text in sections)
    topics = _top_keywords(document_text, limit=24)
    categories = _categories_for_keywords(topics)
    document = {
        "document_id": document_id,
        "source_id": source_id,
        "title": title,
        "author": author,
        "relative_path": relative_path,
        "file_path": relative_path,
        "file_sha256": file_sha256,
        "file_type": file_type,
        "suffix": path.suffix.casefold(),
        "language": language,
        "size_bytes": source_stat.st_size,
        "mtime_ns": source_stat.st_mtime_ns,
        "indexed_at": now,
        "ingested_at": now,
        "embedding_model": DEFAULT_EMBEDDING_MODEL,
        "license": license_value,
        "source_quality": source_quality,
        "citation_quality": citation_quality,
        "source_quality_reason": source_quality_reason,
        "source_requires_human_review": source_requires_human_review,
        "source_harvest_route": source_harvest_route,
        "topics": topics,
        "categories": categories,
        "error": error,
    }
    chunks: list[dict[str, Any]] = []
    for locator, text in sections:
        for chunk_index, chunk_text in enumerate(_chunk_text(text), start=1):
            if not chunk_text.strip():
                continue
            chunk_id = _stable_id("lib", f"{relative_path}:{locator}:{chunk_index}:{hashlib.sha1(chunk_text.encode('utf-8')).hexdigest()[:12]}")
            chunk_topics = _top_keywords(chunk_text, limit=16)
            page_start, page_end = _locator_page_range(locator)
            chunks.append(
                {
                    "chunk_id": chunk_id,
                    "document_id": document_id,
                    "source_id": source_id,
                    "title": title,
                    "author": author,
                    "relative_path": relative_path,
                    "file_path": relative_path,
                    "file_sha256": file_sha256,
                    "file_type": file_type,
                    "language": language,
                    "locator": locator if chunk_index == 1 else f"{locator}, chunk {chunk_index}",
                    "suffix": path.suffix.casefold(),
                    "page_start": page_start,
                    "page_end": page_end,
                    "chapter": "",
                    "section": locator,
                    "license": license_value,
                    "source_quality": source_quality,
                    "citation_quality": citation_quality,
                    "source_quality_reason": source_quality_reason,
                    "source_requires_human_review": source_requires_human_review,
                    "source_harvest_route": source_harvest_route,
                    "ingested_at": now,
                    "chunk_index": chunk_index,
                    "embedding_model": DEFAULT_EMBEDDING_MODEL,
                    "topics": chunk_topics,
                    "categories": _categories_for_keywords([*topics, *chunk_topics]),
                    "text": chunk_text,
                }
            )
    return document, chunks


def _extract_sections(path: Path, source: BinaryIO) -> list[tuple[str, str]]:
    source.seek(0)
    suffix = path.suffix.casefold()
    if suffix == ".pdf":
        return _extract_pdf_sections(source)
    if suffix == ".docx":
        return _extract_docx_sections(source)
    if suffix == ".epub":
        return _extract_epub_sections(source)
    return _extract_text_sections(source)


def _extract_pdf_sections(source: BinaryIO) -> list[tuple[str, str]]:
    try:
        from pypdf import PdfReader  # type: ignore[import-not-found]
    except Exception:
        try:
            from PyPDF2 import PdfReader  # type: ignore[import-not-found]
        except Exception as exc:
            raise RuntimeError("Kein PDF-Textparser installiert (pypdf oder PyPDF2).") from exc
    reader = PdfReader(source)
    if len(reader.pages) > MAX_PDF_PAGES:
        raise ValueError("pdf page budget exceeded")
    sections = []
    extracted_bytes = 0
    for index, page in enumerate(reader.pages, start=1):
        text = page.extract_text() or ""
        extracted_bytes += len(text.encode("utf-8", errors="replace"))
        if extracted_bytes > MAX_PDF_TEXT_BYTES:
            raise ValueError("pdf text budget exceeded")
        if text.strip():
            sections.append((f"Seite {index}", _normalize_text(text)))
    return sections


def _extract_docx_sections(source: BinaryIO) -> list[tuple[str, str]]:
    with zipfile.ZipFile(source) as archive:
        infos = _bounded_archive_infos(archive)
        document_info = next((info for info in infos if info.filename == "word/document.xml"), None)
        if document_info is None:
            raise KeyError("word/document.xml")
        payload = _read_archive_member(archive, document_info, MAX_ARCHIVE_TEXT_BYTES)
    root = ElementTree.fromstring(payload)
    paragraphs: list[str] = []
    for paragraph in root.iter():
        if _local_name(paragraph.tag) != "p":
            continue
        texts = [node.text or "" for node in paragraph.iter() if _local_name(node.tag) == "t"]
        text = _normalize_text("".join(texts))
        if text:
            paragraphs.append(text)
    return [(f"Absatz {index}", paragraph) for index, paragraph in enumerate(paragraphs, start=1)]


def _extract_epub_sections(source: BinaryIO) -> list[tuple[str, str]]:
    sections: list[tuple[str, str]] = []
    with zipfile.ZipFile(source) as archive:
        infos = [
            info
            for info in _bounded_archive_infos(archive)
            if not info.is_dir()
            and info.filename.casefold().endswith((".xhtml", ".html", ".htm", ".xml"))
            and not info.filename.casefold().endswith(("container.xml", ".opf", ".ncx"))
        ]
        remaining_bytes = MAX_ARCHIVE_TEXT_BYTES
        for info in infos:
            payload = _read_archive_member(archive, info, remaining_bytes)
            remaining_bytes -= len(payload)
            raw = payload.decode("utf-8", errors="replace")
            text = _htmlish_to_text(raw)
            if text:
                sections.append((info.filename, text))
    return sections


def _bounded_archive_infos(archive: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    infos = archive.infolist()
    if len(infos) > MAX_ARCHIVE_ENTRIES:
        raise ValueError("archive entry budget exceeded")
    return infos


def _read_archive_member(archive: zipfile.ZipFile, info: zipfile.ZipInfo, remaining_bytes: int) -> bytes:
    if info.file_size > MAX_ARCHIVE_MEMBER_BYTES:
        raise ValueError("archive member budget exceeded")
    if remaining_bytes < 1 or info.file_size > remaining_bytes:
        raise ValueError("archive text budget exceeded")
    if info.file_size >= MIN_ARCHIVE_RATIO_CHECK_BYTES:
        compression_ratio = info.file_size / max(1, info.compress_size)
        if compression_ratio > MAX_ARCHIVE_COMPRESSION_RATIO:
            raise ValueError("archive compression ratio budget exceeded")
    with archive.open(info) as member:
        payload = member.read(remaining_bytes + 1)
    if len(payload) > remaining_bytes:
        raise ValueError("archive text budget exceeded")
    return payload


def _extract_text_sections(source: BinaryIO) -> list[tuple[str, str]]:
    payload = source.read(MAX_TEXT_SOURCE_BYTES + 1)
    if len(payload) > MAX_TEXT_SOURCE_BYTES:
        raise ValueError("text source budget exceeded")
    text = payload.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if not lines:
        return []
    sections: list[tuple[str, str]] = []
    for start in range(0, len(lines), 80):
        part = _normalize_text("\n".join(lines[start : start + 80]))
        if part:
            sections.append((f"Zeilen {start + 1}-{min(len(lines), start + 80)}", part))
    return sections


def _htmlish_to_text(raw: str) -> str:
    without_scripts = re.sub(r"<(script|style)\b.*?</\1>", " ", raw, flags=re.IGNORECASE | re.DOTALL)
    with_breaks = re.sub(r"</(p|div|h[1-6]|li|br|section|chapter)>", "\n", without_scripts, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", with_breaks)
    return _normalize_text(html.unescape(text))


def _chunk_text(text: str, *, target_chars: int = 1600, overlap_chars: int = 180) -> list[str]:
    normalized = _normalize_text(text)
    if len(normalized) <= target_chars:
        return [normalized] if normalized else []
    chunks: list[str] = []
    start = 0
    while start < len(normalized):
        end = min(len(normalized), start + target_chars)
        if end < len(normalized):
            boundary = max(normalized.rfind(". ", start, end), normalized.rfind("\n", start, end))
            if boundary > start + 400:
                end = boundary + 1
        chunk = normalized[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end >= len(normalized):
            break
        start = max(end - overlap_chars, start + 1)
    return chunks


def _rank_chunks(
    chunks: Iterable[dict[str, Any]],
    query_text: str,
    *,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    if limit is not None and limit < 1:
        return []
    query_keywords = set(_keywords(query_text, limit=32))
    if not query_keywords:
        return list(chunks) if limit is None else list(itertools.islice(chunks, limit))

    def score(chunk: dict[str, Any]) -> tuple[int, int]:
        topics = set(str(topic) for topic in chunk.get("topics", []) if isinstance(topic, str))
        text = str(chunk.get("text", "")).casefold()
        topic_hits = len(query_keywords.intersection(topics))
        text_hits = sum(1 for keyword in query_keywords if keyword in text)
        return topic_hits * 4 + text_hits, topic_hits

    scored = ((score(chunk), -position, chunk) for position, chunk in enumerate(chunks))

    def item_key(item: tuple[tuple[int, int], int, dict[str, Any]]) -> tuple[tuple[int, int], int]:
        return item[0], item[1]

    ranked_items = (
        sorted(scored, key=item_key, reverse=True)
        if limit is None
        else heapq.nlargest(limit, scored, key=item_key)
    )
    matching = [chunk for chunk_score, _position, chunk in ranked_items if chunk_score[0] > 0]
    return matching or [chunk for _chunk_score, _position, chunk in ranked_items]


def _chunk_prompt_item(chunk: dict[str, Any], *, max_quote_chars: int) -> dict[str, Any]:
    return {
        "chunk_id": str(chunk.get("chunk_id", "")),
        "source_id": str(chunk.get("source_id", "")),
        "title": str(chunk.get("title", "")),
        "author": str(chunk.get("author", "")),
        "file": str(chunk.get("relative_path", "")),
        "file_path": str(chunk.get("file_path", "") or chunk.get("relative_path", "")),
        "file_sha256": str(chunk.get("file_sha256", "")),
        "file_type": str(chunk.get("file_type", "") or str(chunk.get("suffix", "")).lstrip(".")),
        "language": str(chunk.get("language", "")),
        "locator": str(chunk.get("locator", "")),
        "page_start": chunk.get("page_start"),
        "page_end": chunk.get("page_end"),
        "chapter": str(chunk.get("chapter", "")),
        "section": str(chunk.get("section", "")),
        "license": str(chunk.get("license", "")),
        "source_quality": str(chunk.get("source_quality", "") or "unreviewed"),
        "citation_quality": str(chunk.get("citation_quality", "") or "unreviewed"),
        "source_quality_reason": str(chunk.get("source_quality_reason", "")),
        "source_requires_human_review": _coerce_bool(chunk.get("source_requires_human_review")),
        "source_harvest_route": str(chunk.get("source_harvest_route", "") or "manual"),
        "ingested_at": str(chunk.get("ingested_at", "")),
        "chunk_index": chunk.get("chunk_index"),
        "embedding_model": str(chunk.get("embedding_model", "")),
        "categories": chunk.get("categories", []) if isinstance(chunk.get("categories"), list) else [],
        "topics": chunk.get("topics", []) if isinstance(chunk.get("topics"), list) else [],
        "quote": _clip(str(chunk.get("text", "")), max_quote_chars),
        "citation_format": "[Quelle: {title}, {file}, {locator}, chunk_id={chunk_id}]",
    }


def _prompt_payload(index: dict[str, Any], chunks: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "scope": "instance_library",
        "instance_name": str(index.get("instance_name", "")),
        "library_dir": str(index.get("library_dir", "")),
        "citation_rules": [
            "Nutze diese Ausschnitte nur als Quellenkontext.",
            "Wenn du daraus zitierst oder eine konkrete Aussage daraus ableitest, nenne direkt die genaue Quelle mit Titel, Datei, Locator und chunk_id.",
            "Beachte source_quality/citation_quality: unreviewed oder weak Quellen nur vorsichtig verwenden und Unsicherheit benennen.",
            "Zitiere nur kurze Abschnitte; paraphrasiere laengere Inhalte.",
        ],
        "selected_library_chunks": chunks,
    }


def _index_integer(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if not isinstance(value, str):
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _index_is_stale(index: dict[str, Any], library_dir: Path, *, library_fd: int | None = None) -> bool:
    if _index_integer(index.get("schema_version") or 0) != LIBRARY_SCHEMA_VERSION:
        return True
    if _harvest_manifest_is_stale(index, library_dir, library_fd=library_fd):
        return True
    documents = index.get("documents")
    if not isinstance(documents, dict):
        return True
    current: dict[str, tuple[int, int]] = {}
    try:
        for path in _iter_document_paths(library_dir, library_fd=library_fd):
            relative = path.relative_to(library_dir).as_posix()
            if library_fd is None:
                source_stat = path.stat(follow_symlinks=False)
            else:
                with _open_library_document(path, library_dir, library_fd=library_fd) as (_source, source_stat):
                    pass
            if not stat_module.S_ISREG(source_stat.st_mode):
                return True
            current[relative] = (source_stat.st_size, source_stat.st_mtime_ns)
    except OSError:
        return True
    indexed: dict[str, tuple[int, int]] = {}
    for document in documents.values():
        if not isinstance(document, dict):
            return True
        relative = str(document.get("relative_path") or "")
        if not relative or relative in indexed:
            return True
        size_bytes = _index_integer(document.get("size_bytes", -1))
        mtime_ns = _index_integer(document.get("mtime_ns", -1))
        if size_bytes is None or mtime_ns is None:
            return True
        indexed[relative] = (size_bytes, mtime_ns)
    return current != indexed


def _harvest_manifest_signature(library_dir: Path) -> dict[str, Any]:
    try:
        with _open_library_document(library_dir / HARVEST_MANIFEST_FILENAME, library_dir) as (source, source_stat):
            digest = _binary_stream_sha256(source)
            final_stat = os.fstat(source.fileno())
            if _file_generation(source_stat) != _file_generation(final_stat):
                raise OSError("Bibliothekar harvest manifest changed while hashing")
            return _harvest_manifest_signature_from_stat(final_stat, digest)
    except OSError:
        return _harvest_manifest_signature_from_snapshot(None)


def _harvest_manifest_signature_from_snapshot(
    snapshot: tuple[bytes, os.stat_result] | None,
) -> dict[str, Any]:
    if snapshot is None:
        return {"exists": False, "size_bytes": 0, "mtime_ns": 0, "ctime_ns": 0, "inode": 0, "sha256": ""}
    payload, source_stat = snapshot
    return _harvest_manifest_signature_from_stat(source_stat, hashlib.sha256(payload).hexdigest())


def _harvest_manifest_signature_from_stat(source_stat: os.stat_result, sha256: str) -> dict[str, Any]:
    return {
        "exists": True,
        "size_bytes": int(source_stat.st_size),
        "mtime_ns": int(source_stat.st_mtime_ns),
        "ctime_ns": int(source_stat.st_ctime_ns),
        "inode": int(source_stat.st_ino),
        "sha256": sha256,
    }


def _harvest_manifest_is_stale(
    index: dict[str, Any],
    library_dir: Path,
    *,
    library_fd: int | None = None,
) -> bool:
    indexed = index.get("harvest_manifest")
    if not isinstance(indexed, dict):
        return True
    expected_exists = indexed.get("exists")
    expected_size = _index_integer(indexed.get("size_bytes"))
    expected_mtime = _index_integer(indexed.get("mtime_ns"))
    expected_ctime = _index_integer(indexed.get("ctime_ns"))
    expected_inode = _index_integer(indexed.get("inode"))
    expected_sha256 = indexed.get("sha256")
    if (
        not isinstance(expected_exists, bool)
        or expected_size is None
        or expected_mtime is None
        or expected_ctime is None
        or expected_inode is None
        or not isinstance(expected_sha256, str)
    ):
        return True
    try:
        with _open_library_document(
            library_dir / HARVEST_MANIFEST_FILENAME,
            library_dir,
            library_fd=library_fd,
        ) as (source, source_stat):
            if not expected_exists or re.fullmatch(r"[0-9a-f]{64}", expected_sha256.casefold()) is None:
                return True
            signature_matches = (
                expected_size == int(source_stat.st_size)
                and expected_mtime == int(source_stat.st_mtime_ns)
                and expected_ctime == int(source_stat.st_ctime_ns)
                and expected_inode == int(source_stat.st_ino)
            )
            if signature_matches:
                return False
            return _binary_stream_sha256(source).casefold() != expected_sha256.casefold()
    except FileNotFoundError:
        return expected_exists or any((expected_size, expected_mtime, expected_ctime, expected_inode, expected_sha256))
    except OSError:
        return True


def _chunk_store_is_stale(
    index: dict[str, Any],
    chunks_path: Path,
    *,
    directory_fd: int | None = None,
) -> bool:
    expected_count = _index_integer(index.get("chunk_count") or 0)
    if expected_count is None or expected_count < 0:
        return True
    expected_sha256 = str(index.get("chunk_store_sha256") or "").strip().casefold()
    if re.fullmatch(r"[0-9a-f]{64}", expected_sha256) is None:
        return True
    try:
        with _open_regular_file_nofollow(chunks_path, directory_fd=directory_fd) as (source, source_stat):
            if expected_count == 0 and source_stat.st_size > 0:
                return True
            if expected_count > 0 and source_stat.st_size == 0:
                return True
            signature_matches = (
                _index_integer(index.get("chunk_store_size_bytes", -1)) == int(source_stat.st_size)
                and _index_integer(index.get("chunk_store_mtime_ns", -1)) == int(source_stat.st_mtime_ns)
                and _index_integer(index.get("chunk_store_ctime_ns", -1)) == int(source_stat.st_ctime_ns)
                and _index_integer(index.get("chunk_store_inode", -1)) == int(source_stat.st_ino)
            )
            if signature_matches:
                return False
            return _binary_stream_sha256(source).casefold() != expected_sha256
    except OSError:
        return True


def _iter_chunks(path: Path, *, directory_fd: int | None = None) -> Iterator[dict[str, Any]]:
    try:
        with _open_regular_file_nofollow(path, directory_fd=directory_fd) as (source, _source_stat):
            while line := source.readline(MAX_CHUNK_STORE_LINE_BYTES + 1):
                if len(line) > MAX_CHUNK_STORE_LINE_BYTES:
                    while line and not line.endswith(b"\n"):
                        line = source.readline(MAX_CHUNK_STORE_LINE_BYTES + 1)
                    continue
                try:
                    payload = json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if isinstance(payload, dict):
                    yield payload
    except OSError:
        return


def _read_chunks(path: Path, *, directory_fd: int | None = None) -> list[dict[str, Any]]:
    return list(_iter_chunks(path, directory_fd=directory_fd))


def _chunk_has_required_citation_metadata(chunk: dict[str, Any]) -> bool:
    return (
        bool(str(chunk.get("text") or "").strip())
        and all(str(chunk.get(field) or "").strip() for field in REQUIRED_CITATION_CHUNK_FIELDS)
        and _chunk_has_library_source_path(chunk)
    )


def _chunk_has_library_source_path(chunk: dict[str, Any]) -> bool:
    paths = [str(chunk.get("relative_path") or ""), str(chunk.get("file_path") or "")]
    for raw_path in paths:
        normalized = raw_path.replace("\\", "/").strip().casefold()
        if not normalized:
            return False
        if _looks_like_absolute_or_uri_source_path(normalized):
            return False
        if normalized.startswith("/") or normalized.startswith("../") or "/../" in normalized:
            return False
        parts = tuple(part for part in normalized.split("/") if part and part != ".")
        if any(part == ".." for part in parts):
            return False
        if parts and parts[0] in LIBRARY_STAGING_DIRNAMES:
            return False
        if any(part in FORBIDDEN_LIBRARY_SOURCE_PATH_PARTS for part in parts):
            return False
        if any(_path_contains_segments(parts, forbidden) for forbidden in FORBIDDEN_LIBRARY_SOURCE_PATH_SEGMENTS):
            return False
    return True


def _looks_like_absolute_or_uri_source_path(value: str) -> bool:
    return bool(re.match(r"^[a-z][a-z0-9+.-]*:", value))


def _path_contains_segments(parts: tuple[str, ...], needle: tuple[str, ...]) -> bool:
    if not needle or len(parts) < len(needle):
        return False
    return any(parts[index : index + len(needle)] == needle for index in range(len(parts) - len(needle) + 1))


def _read_json(path: Path, *, directory_fd: int | None = None) -> Any:
    try:
        with _open_regular_file_nofollow(path, directory_fd=directory_fd) as (source, _source_stat):
            return json.load(source)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def _write_json(path: Path, data: dict[str, Any], *, directory_fd: int | None = None) -> None:
    _write_text_atomically(
        path,
        json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        directory_fd=directory_fd,
    )


def _write_text_atomically(path: Path, text: str | Iterable[str], *, directory_fd: int | None = None) -> None:
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
        raise OSError("secure no-follow atomic writes are unavailable")
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    if directory_fd is None:
        path.parent.mkdir(parents=True, exist_ok=True)
        parent_fd = os.open(path.parent, directory_flags)
    else:
        parent_fd = os.dup(directory_fd)
    temporary_name = ""
    descriptor = -1
    try:
        temporary_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        for _attempt in range(32):
            temporary_name = f".{path.name}.{secrets.token_hex(8)}"
            try:
                descriptor = os.open(temporary_name, temporary_flags, 0o600, dir_fd=parent_fd)
                break
            except FileExistsError:
                continue
        else:
            raise FileExistsError(f"could not allocate temporary file for {path.name}")
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as file:
            descriptor = -1
            if isinstance(text, str):
                file.write(text)
            else:
                file.writelines(text)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary_name, path.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        os.fsync(parent_fd)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if temporary_name:
            try:
                os.unlink(temporary_name, dir_fd=parent_fd)
            except FileNotFoundError:
                pass
        os.close(parent_fd)


def _summarize_categories(chunks: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for chunk in chunks:
        categories = chunk.get("categories") if isinstance(chunk.get("categories"), list) else []
        for category in categories:
            counts[str(category)] = counts.get(str(category), 0) + 1
    return dict(sorted(counts.items(), key=lambda item: item[1], reverse=True))


def _categories_for_keywords(keywords: Iterable[str]) -> list[str]:
    keyword_set = {str(keyword).casefold() for keyword in keywords}
    categories = [
        category
        for category, category_keywords in CATEGORY_KEYWORDS.items()
        if keyword_set.intersection(category_keywords)
    ]
    return categories or ["allgemein"]


def _top_keywords(text: str, *, limit: int) -> list[str]:
    counts: dict[str, int] = {}
    for keyword in _keywords(text, limit=100000):
        counts[keyword] = counts.get(keyword, 0) + 1
    return _top_counted_keywords(counts, limit=limit)


def _top_counted_keywords(counts: dict[str, int], *, limit: int) -> list[str]:
    return [keyword for keyword, _ in sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:limit]]


def _keywords(text: str, *, limit: int) -> list[str]:
    keywords: list[str] = []
    for match in re.finditer(r"\b[\w-]{3,}\b", str(text or "").casefold(), re.UNICODE):
        keyword = match.group(0).strip("_-")
        if not keyword or keyword in STOPWORDS or keyword.isdigit():
            continue
        keywords.append(keyword)
        if len(keywords) >= limit:
            break
    return keywords


def _document_title(path: Path) -> str:
    stem = path.stem.replace("_", " ").replace("-", " ").strip()
    return re.sub(r"\s+", " ", stem).strip() or path.name


def _document_author(_path: Path) -> str:
    return ""


def _stable_id(prefix: str, value: str) -> str:
    return f"{prefix}_{hashlib.sha1(value.encode('utf-8')).hexdigest()[:16]}"


def _file_sha256(path: Path) -> str:
    with _open_regular_file_nofollow(path) as (source, _source_stat):
        return _binary_stream_sha256(source)


def _binary_stream_sha256(source: BinaryIO) -> str:
    digest = hashlib.sha256()
    source.seek(0)
    try:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    finally:
        source.seek(0)
    return digest.hexdigest()


def _locator_page_range(locator: str) -> tuple[int | None, int | None]:
    match = re.search(r"\bSeite\s+(\d+)(?:\s*[-–]\s*(\d+))?", str(locator or ""), flags=re.IGNORECASE)
    if not match:
        return None, None
    start = int(match.group(1))
    end = int(match.group(2) or start)
    return start, end


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _clip(text: str, max_chars: int) -> str:
    stripped = str(text or "").strip()
    if len(stripped) <= max_chars:
        return stripped
    return stripped[: max(0, max_chars)].rstrip() + "\n[gekuerzt]"


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


if __name__ == "__main__":
    raise SystemExit(main())
