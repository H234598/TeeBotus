from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import BinaryIO, Protocol, cast
from uuid import UUID, uuid5

from TeeBotus.features.wirtelprimpf.models import (
    CatalogIssue,
    CatalogOperation,
    CatalogRebuildResult,
    CatalogRecord,
    CatalogSource,
    GeneratorModelError,
    GeneratorPublication,
    StoryVolume,
)


_MAX_METADATA_BYTES = 1_048_576
_MAX_MARKDOWN_BYTES = 16 * 1_048_576
_MAX_ARTIFACT_BYTES = 80 * 1_048_576
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_LEGACY_STEM_RE = re.compile(
    r"wirtelprimpf_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}-\d{6}(?:_[a-z][a-z0-9_-]*-\d{2})?"
)
_STORY_DOCUMENT_RE = re.compile(r"Wirtelprimpf_Story_([IVXLCDM]+)\.md")
_H1_RE = re.compile(r"^#\s+(.+?)\s*$", re.MULTILINE)
_H2_RE = re.compile(r"^##\s+(.+?)\s*$", re.MULTILINE)
_EXCLUDED_DIRECTORIES = frozenset({"working", "secret-agents"})
_LEGACY_NAMESPACE = UUID("f1032c76-d0a2-5fb1-a0f7-950ac2e8b1c3")
_EXPECTED_COLUMNS = (
    "generation_id",
    "request_id",
    "created_at_utc",
    "operation",
    "cat_identity",
    "story_volume",
    "metadata_path",
    "image_path",
    "story_part_path",
    "full_story_path",
    "image_sha256",
    "image_bytes",
    "repo_tracked",
    "source",
    "valid",
    "invalid_reason",
    "story_sha256",
    "story_bytes",
)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS generations (
  generation_id TEXT PRIMARY KEY,
  request_id TEXT NOT NULL,
  created_at_utc TEXT NOT NULL,
  operation TEXT NOT NULL,
  cat_identity TEXT,
  story_volume INTEGER,
  metadata_path TEXT NOT NULL,
  image_path TEXT,
  story_part_path TEXT,
  full_story_path TEXT,
  image_sha256 TEXT,
  image_bytes INTEGER,
  repo_tracked INTEGER NOT NULL,
  source TEXT NOT NULL,
  valid INTEGER NOT NULL,
  invalid_reason TEXT NOT NULL DEFAULT '',
  story_sha256 TEXT,
  story_bytes INTEGER
);
CREATE INDEX IF NOT EXISTS generations_story_time
  ON generations(operation, story_volume, created_at_utc);
"""
_UPSERT = """
INSERT INTO generations (
  generation_id, request_id, created_at_utc, operation, cat_identity,
  story_volume, metadata_path, image_path, story_part_path, full_story_path,
  image_sha256, image_bytes, repo_tracked, source, valid, invalid_reason,
  story_sha256, story_bytes
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(generation_id) DO UPDATE SET
  request_id=excluded.request_id,
  created_at_utc=excluded.created_at_utc,
  operation=excluded.operation,
  cat_identity=excluded.cat_identity,
  story_volume=excluded.story_volume,
  metadata_path=excluded.metadata_path,
  image_path=excluded.image_path,
  story_part_path=excluded.story_part_path,
  full_story_path=excluded.full_story_path,
  image_sha256=excluded.image_sha256,
  image_bytes=excluded.image_bytes,
  repo_tracked=excluded.repo_tracked,
  source=excluded.source,
  valid=excluded.valid,
  invalid_reason=excluded.invalid_reason,
  story_sha256=excluded.story_sha256,
  story_bytes=excluded.story_bytes
"""


class CatalogError(RuntimeError):
    """Raised when catalog persistence or trusted metadata processing fails."""


class CatalogValidationError(CatalogError):
    """Raised when a sidecar or its referenced files fail closed."""


class RandomLike(Protocol):
    def choice(self, values: Sequence[CatalogRecord]) -> CatalogRecord: ...


@dataclass(frozen=True, slots=True)
class _Artifact:
    kind: str
    local_path: str
    repo_path: str | None
    sha256: str
    bytes: int


@dataclass(frozen=True, slots=True)
class _Metadata:
    generation_id: str
    request_id: str
    created_at_utc: datetime
    operation: CatalogOperation
    cat_identity: str | None
    story_volume: int | None
    artifacts: tuple[_Artifact, ...]
    publication: GeneratorPublication


class WirtelprimpfCatalog:
    """Rebuildable, PII-free SQLite index over Wirtelprimpf media."""

    def __init__(self, repository_root: Path, database_path: Path) -> None:
        self.repository_root = _checked_directory(Path(repository_root), "repository root")
        self.media_root = _checked_directory(
            self.repository_root / "Wirtelprimpf",
            "Wirtelprimpf media root",
        )
        self.database_path = _prepare_database_path(Path(database_path))
        self._lock = threading.RLock()
        self._tracked_paths: frozenset[str] = frozenset()
        self._initialize_database()

    def rebuild(self) -> CatalogRebuildResult:
        tracked = self._tracked_repository_paths()
        records: list[CatalogRecord] = []
        issues: list[CatalogIssue] = []
        skipped = 0
        sidecar_stems: set[str] = set()
        for relative in sorted(tracked):
            if not relative.endswith(".meta.json") or _excluded_relative(relative):
                continue
            sidecar_stems.add(relative.removesuffix(".meta.json"))
            metadata_path = self.repository_root / relative
            try:
                record = self._sidecar_record(
                    metadata_path,
                    allowed_root=metadata_path.parent,
                    tracked=tracked,
                )
            except CatalogValidationError as exc:
                skipped += 1
                issues.append(CatalogIssue(path=metadata_path, reason=str(exc)))
                continue
            records.append(record)
            if not record.valid:
                issues.append(CatalogIssue(path=metadata_path, reason=record.invalid_reason))

        legacy_records, legacy_issues = self._legacy_records(tracked, sidecar_stems)
        records.extend(legacy_records)
        skipped += len(legacy_issues)
        issues.extend(legacy_issues)

        with self._lock, self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute("DELETE FROM generations")
                connection.executemany(_UPSERT, (_record_values(record) for record in records))
            except BaseException:
                connection.rollback()
                raise
            connection.commit()
            self._tracked_paths = frozenset(tracked)
        return CatalogRebuildResult(
            indexed=sum(record.valid for record in records),
            invalid=sum(not record.valid for record in records),
            skipped=skipped,
            issues=tuple(issues),
        )

    def record_count(self) -> int:
        with self._lock, self._connection() as connection:
            row = connection.execute("SELECT COUNT(*) FROM generations").fetchone()
        return 0 if row is None else int(row[0])

    def snapshot_record_count(self) -> int:
        """Read count without creating WAL files or changing database permissions."""

        with self._lock:
            return snapshot_catalog_record_count(self.database_path)

    def upsert_metadata(self, metadata_path: Path) -> CatalogRecord:
        candidate = Path(metadata_path)
        trusted_parent = _checked_directory(candidate.parent, "metadata parent")
        record = self._sidecar_record(
            candidate,
            allowed_root=trusted_parent,
            tracked=self._tracked_paths,
        )
        if not record.valid:
            raise CatalogValidationError("metadata artifact validation failed")
        with self._lock, self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(_UPSERT, _record_values(record))
            except BaseException:
                connection.rollback()
                raise
            connection.commit()
        return record

    def random_normal_image(self, *, rng: RandomLike) -> CatalogRecord | None:
        records = self._records(
            "valid = 1 AND repo_tracked = 1 AND operation IN ('classic', 'story') "
            "AND image_path IS NOT NULL",
            (),
        )
        if not records:
            return None
        return rng.choice(records)

    def read_verified_image(self, record: CatalogRecord, *, max_bytes: int) -> bytes:
        if not isinstance(record, CatalogRecord) or not record.valid or record.image_path is None:
            raise CatalogValidationError("random image record is not valid")
        if record.image_sha256 is None or record.image_bytes is None:
            raise CatalogValidationError("random image record has no integrity metadata")
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1:
            raise CatalogValidationError("random image max_bytes must be positive")
        if record.image_bytes > max_bytes:
            raise CatalogValidationError("random image exceeds Telegram photo limit")
        data = _read_regular_file(
            record.image_path,
            _record_artifact_root(record, self.media_root),
            max_bytes,
            "random image",
        )
        if len(data) != record.image_bytes or hashlib.sha256(data).hexdigest() != record.image_sha256:
            raise CatalogValidationError("random image changed after catalog selection")
        return data

    def read_verified_story_part(self, record: CatalogRecord, *, max_bytes: int) -> str:
        if not isinstance(record, CatalogRecord) or not record.valid or record.story_part_path is None:
            raise CatalogValidationError("story record has no valid story part")
        if record.story_sha256 is None or record.story_bytes is None:
            raise CatalogValidationError("story record has no integrity metadata")
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1:
            raise CatalogValidationError("story part max_bytes must be positive")
        data = _read_regular_file(
            record.story_part_path,
            _record_artifact_root(record, self.media_root),
            max_bytes,
            "story part",
        )
        if (
            len(data) != record.story_bytes
            or hashlib.sha256(data).hexdigest() != record.story_sha256
        ):
            raise CatalogValidationError("story part changed after catalog selection")
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CatalogValidationError("story part is not UTF-8") from exc

    def invalidate(self, generation_id: str, reason: str) -> None:
        checked_id = _plain_string(generation_id, "generation_id")
        checked_reason = _plain_string(reason, "invalid reason")
        try:
            with self._lock, self._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                cursor = connection.execute(
                    "UPDATE generations SET valid = 0, invalid_reason = ? WHERE generation_id = ?",
                    (checked_reason, checked_id),
                )
                if cursor.rowcount != 1:
                    raise CatalogValidationError("catalog record does not exist")
                connection.commit()
        except sqlite3.DatabaseError as exc:
            raise CatalogError("could not invalidate Wirtelprimpf catalog record") from exc

    def story_volumes(self) -> tuple[StoryVolume, ...]:
        records = self._records(
            "valid = 1 AND operation = 'story' AND story_volume IS NOT NULL",
            (),
        )
        grouped: dict[int, list[CatalogRecord]] = {}
        for record in records:
            assert record.story_volume is not None
            grouped.setdefault(record.story_volume, []).append(record)
        volumes: list[StoryVolume] = []
        for volume, entries in sorted(grouped.items()):
            full_story = next(
                (entry.full_story_path for entry in entries if entry.full_story_path is not None),
                None,
            )
            title = _story_title(full_story, self.media_root) if full_story is not None else None
            volumes.append(
                StoryVolume(
                    volume=volume,
                    title=title
                    or (
                        f"Wirtelprimpf Story {_int_to_roman(volume)}"
                        if volume <= 3999
                        else f"Band {volume}"
                    ),
                    full_story_path=full_story,
                    artifact_count=len(entries),
                )
            )
        return tuple(volumes)

    def story_artifacts(self, volume: int) -> tuple[CatalogRecord, ...]:
        if isinstance(volume, bool) or not isinstance(volume, int) or volume < 1:
            raise ValueError("story volume must be a positive integer")
        return self._records(
            "valid = 1 AND operation = 'story' AND story_volume = ?",
            (volume,),
        )

    def story_artifacts_for_utc_interval(
        self,
        start_utc: datetime,
        end_utc: datetime,
    ) -> tuple[CatalogRecord, ...]:
        start = _aware_utc(start_utc, "catalog interval start")
        end = _aware_utc(end_utc, "catalog interval end")
        if start >= end:
            raise ValueError("catalog interval start must precede end")
        return self._records(
            "valid = 1 AND operation = 'story' AND created_at_utc >= ? AND created_at_utc < ?",
            (start.isoformat(), end.isoformat()),
        )

    def _sidecar_record(
        self,
        metadata_path: Path,
        *,
        allowed_root: Path,
        tracked: frozenset[str],
    ) -> CatalogRecord:
        encoded = _read_regular_file(metadata_path, allowed_root, _MAX_METADATA_BYTES, "metadata")
        try:
            payload = json.loads(encoded.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise CatalogValidationError("invalid sidecar JSON") from exc
        if not isinstance(payload, Mapping):
            raise CatalogValidationError("sidecar JSON must be an object")
        metadata = _parse_metadata(payload)
        images = [artifact for artifact in metadata.artifacts if artifact.kind == "image"]
        stories = [artifact for artifact in metadata.artifacts if artifact.kind == "story"]
        invalid_reason = ""
        if len(images) != 1:
            invalid_reason = "metadata requires exactly one image artifact"
        elif len(stories) > 1:
            invalid_reason = "metadata contains duplicate story artifacts"
        elif metadata.operation != "secret_agent" and any(
            _excluded_relative(artifact.local_path)
            or (
                artifact.repo_path is not None
                and _excluded_relative(artifact.repo_path)
            )
            for artifact in metadata.artifacts
        ):
            invalid_reason = "normal metadata references excluded artifact namespace"

        if not invalid_reason:
            try:
                for artifact in metadata.artifacts:
                    path = allowed_root / artifact.local_path
                    observed = _artifact_digest(path, allowed_root)
                    if observed != (artifact.sha256, artifact.bytes):
                        raise CatalogValidationError("artifact hash or size mismatch")
            except CatalogValidationError as exc:
                invalid_reason = str(exc)

        image = images[0] if len(images) == 1 else None
        image_path = None if image is None else allowed_root / image.local_path
        story = stories[0] if len(stories) == 1 else None
        story_path = None if story is None else allowed_root / story.local_path
        full_story = self._full_story_path(metadata.story_volume, tracked)
        metadata_relative = _repository_relative(metadata_path, self.repository_root)
        actual_image_relative = (
            None if image_path is None else _repository_relative(image_path, self.repository_root)
        )
        image_repo_path = None if image is None else image.repo_path
        if (
            not invalid_reason
            and metadata_relative is not None
            and image_repo_path != actual_image_relative
        ):
            invalid_reason = "image repo_path does not match actual repository path"
        repo_tracked = (
            not invalid_reason
            and metadata_relative is not None
            and metadata_relative in tracked
            and actual_image_relative is not None
            and actual_image_relative in tracked
            and image_repo_path == actual_image_relative
            and not _excluded_relative(actual_image_relative)
        )
        return CatalogRecord(
            generation_id=metadata.generation_id,
            request_id=metadata.request_id,
            created_at_utc=metadata.created_at_utc,
            operation=metadata.operation,
            cat_identity=metadata.cat_identity,
            story_volume=metadata.story_volume,
            metadata_path=metadata_path,
            image_path=image_path,
            story_part_path=story_path,
            full_story_path=full_story,
            image_sha256=None if image is None else image.sha256,
            image_bytes=None if image is None else image.bytes,
            repo_tracked=repo_tracked,
            source="sidecar",
            valid=not invalid_reason,
            invalid_reason=invalid_reason,
            story_sha256=None if story is None else story.sha256,
            story_bytes=None if story is None else story.bytes,
        )

    def _full_story_path(self, volume: int | None, tracked: frozenset[str]) -> Path | None:
        if volume is None or volume > 3999:
            return None
        name = f"Wirtelprimpf_Story_{_int_to_roman(volume)}.md"
        relative = f"Wirtelprimpf/{name}"
        if relative not in tracked or _excluded_relative(relative):
            return None
        candidate = self.repository_root / relative
        try:
            resolved_relative = candidate.resolve(strict=True).relative_to(
                self.repository_root
            ).as_posix()
            if resolved_relative not in tracked:
                return None
            _read_safe_story_document(candidate, self.media_root)
        except (CatalogValidationError, OSError, ValueError):
            return None
        return candidate

    def _legacy_records(
        self,
        tracked: frozenset[str],
        sidecar_stems: set[str],
    ) -> tuple[list[CatalogRecord], list[CatalogIssue]]:
        groups: dict[str, dict[str, str]] = {}
        for relative in tracked:
            if _excluded_relative(relative):
                continue
            path = PurePosixPath(relative)
            if path.suffix not in {".png", ".txt", ".md"}:
                continue
            key = str(path.with_suffix(""))
            groups.setdefault(key, {})[path.suffix] = relative
        story_documents = self._story_documents(tracked)
        records: list[CatalogRecord] = []
        issues: list[CatalogIssue] = []
        for key, artifacts in sorted(groups.items()):
            if key in sidecar_stems or ".png" not in artifacts:
                continue
            image = self.repository_root / artifacts[".png"]
            if _LEGACY_STEM_RE.fullmatch(image.stem) is None:
                continue
            prompt_relative = artifacts.get(".txt")
            if prompt_relative is None:
                issues.append(CatalogIssue(path=image, reason="legacy image has no prompt"))
                continue
            prompt = self.repository_root / prompt_relative
            story = self.repository_root / artifacts[".md"] if ".md" in artifacts else None
            source_paths = [image, prompt]
            if story is not None:
                source_paths.append(story)
            try:
                volume, full_story = self._legacy_story_volume(story, story_documents)
                digests = {
                    path: _artifact_digest(path, self.media_root)
                    for path in source_paths
                }
            except CatalogValidationError as exc:
                issues.append(CatalogIssue(path=image, reason=str(exc)))
                continue
            image_hash, image_bytes = digests[image]
            story_hash, story_bytes = digests[story] if story is not None else (None, None)
            seed = "\n".join(
                f"{path.relative_to(self.repository_root).as_posix()}:{digests[path][0]}"
                for path in source_paths
            )
            request_id = str(uuid5(_LEGACY_NAMESPACE, seed))
            created = datetime.fromtimestamp(
                max(path.stat(follow_symlinks=False).st_mtime for path in source_paths),
                timezone.utc,
            )
            records.append(
                CatalogRecord(
                    generation_id=f"legacy_{request_id.replace('-', '')}",
                    request_id=request_id,
                    created_at_utc=created,
                    operation="story" if story is not None else "classic",
                    cat_identity=None,
                    story_volume=volume,
                    metadata_path=image.with_name(f"{image.stem}.meta.json"),
                    image_path=image,
                    story_part_path=story,
                    full_story_path=full_story,
                    image_sha256=image_hash,
                    image_bytes=image_bytes,
                    repo_tracked=True,
                    source="legacy",
                    valid=True,
                    story_sha256=story_hash,
                    story_bytes=story_bytes,
                )
            )
        return records, issues

    def _story_documents(self, tracked: frozenset[str]) -> dict[int, tuple[Path, frozenset[str]]]:
        documents: dict[int, tuple[Path, frozenset[str]]] = {}
        for relative in tracked:
            if _excluded_relative(relative):
                continue
            path = PurePosixPath(relative)
            match = _STORY_DOCUMENT_RE.fullmatch(path.name)
            if match is None:
                continue
            volume = _roman_to_int(match.group(1))
            if volume is None or volume in documents:
                continue
            candidate = self.repository_root / relative
            try:
                resolved_relative = candidate.resolve(strict=True).relative_to(
                    self.repository_root
                ).as_posix()
                if resolved_relative not in tracked:
                    continue
                text = _read_safe_story_document(candidate, self.media_root)
            except (CatalogValidationError, OSError, ValueError):
                continue
            documents[volume] = (candidate, frozenset(_H2_RE.findall(text)))
        return documents

    def _legacy_story_volume(
        self,
        story: Path | None,
        documents: Mapping[int, tuple[Path, frozenset[str]]],
    ) -> tuple[int | None, Path | None]:
        if story is None:
            return None, None
        headings = _H2_RE.findall(_read_markdown(story, self.media_root))
        matches = [
            (volume, document)
            for volume, (document, document_headings) in documents.items()
            if len(headings) == 1 and headings[0] in document_headings
        ]
        if len(matches) != 1:
            raise CatalogValidationError("legacy story volume is ambiguous")
        return matches[0]

    def _records(self, where: str, parameters: tuple[object, ...]) -> tuple[CatalogRecord, ...]:
        query = (
            f"SELECT {', '.join(_EXPECTED_COLUMNS)} FROM generations WHERE {where} "
            "ORDER BY created_at_utc, generation_id"
        )
        try:
            with self._lock, self._connection() as connection:
                rows = connection.execute(query, parameters).fetchall()
        except sqlite3.DatabaseError as exc:
            raise CatalogError("could not query Wirtelprimpf catalog") from exc
        return tuple(_record_from_row(row) for row in rows)

    def _tracked_repository_paths(self) -> frozenset[str]:
        try:
            completed = subprocess.run(
                ["git", "ls-files", "-z", "--", "Wirtelprimpf"],
                cwd=self.repository_root,
                check=False,
                capture_output=True,
                text=False,
                shell=False,
            )
        except OSError as exc:
            raise CatalogError("could not read Wirtelprimpf Git index") from exc
        if completed.returncode != 0:
            raise CatalogError("could not read Wirtelprimpf Git index")
        try:
            values = completed.stdout.decode("utf-8").split("\0")
        except UnicodeDecodeError as exc:
            raise CatalogError("Wirtelprimpf Git index paths are not UTF-8") from exc
        tracked: set[str] = set()
        for value in values:
            if not value:
                continue
            portable = _portable_relative(value, "Git path")
            if not portable.startswith("Wirtelprimpf/"):
                raise CatalogError("Git returned a path outside Wirtelprimpf")
            tracked.add(portable)
        return frozenset(tracked)

    def _initialize_database(self) -> None:
        for attempt in range(2):
            try:
                with self._connection() as connection:
                    connection.executescript(_SCHEMA)
                    columns = tuple(
                        row[1] for row in connection.execute("PRAGMA table_info(generations)")
                    )
                    if columns != _EXPECTED_COLUMNS:
                        raise sqlite3.DatabaseError("catalog schema mismatch")
                    if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                        raise sqlite3.DatabaseError("catalog quick_check failed")
                return
            except sqlite3.DatabaseError as exc:
                if attempt or not os.path.lexists(self.database_path):
                    raise CatalogError("could not initialize Wirtelprimpf catalog") from exc
                _quarantine_database(self.database_path)
        raise AssertionError("unreachable")

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection: sqlite3.Connection | None = None
        try:
            _ensure_private_database_file(self.database_path)
            connection = sqlite3.connect(self.database_path)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA foreign_keys=ON")
            _secure_database_files(self.database_path)
            yield connection
        finally:
            if connection is not None:
                connection.close()
            _secure_database_files(self.database_path)


def snapshot_catalog_record_count(database_path: Path) -> int:
    """Count a stable DB+WAL copy without touching SQLite sidecars at source."""

    source_database = Path(database_path)
    if not os.path.lexists(source_database):
        return 0
    for _attempt in range(3):
        before = _catalog_snapshot_fingerprints(source_database)
        with TemporaryDirectory(prefix="teebotus-catalog-snapshot-") as directory:
            snapshot_database = Path(directory) / "catalog.sqlite3"
            try:
                for suffix in before:
                    source = (
                        source_database
                        if not suffix
                        else Path(f"{source_database}{suffix}")
                    )
                    destination = (
                        snapshot_database
                        if not suffix
                        else Path(f"{snapshot_database}{suffix}")
                    )
                    shutil.copyfile(source, destination)
            except FileNotFoundError:
                continue
            if before != _catalog_snapshot_fingerprints(source_database):
                continue
            try:
                connection = sqlite3.connect(
                    f"{snapshot_database.resolve().as_uri()}?mode=ro",
                    uri=True,
                )
                try:
                    row = connection.execute(
                        "SELECT COUNT(*) FROM generations"
                    ).fetchone()
                finally:
                    connection.close()
            except sqlite3.DatabaseError:
                continue
            return 0 if row is None else int(row[0])
    raise CatalogError("could not read stable Wirtelprimpf catalog snapshot")


def _catalog_snapshot_fingerprints(
    database_path: Path,
) -> dict[str, tuple[int, int, int, int, int]]:
    fingerprints: dict[str, tuple[int, int, int, int, int]] = {}
    for suffix in ("", "-wal"):
        path = database_path if not suffix else Path(f"{database_path}{suffix}")
        try:
            path_stat = path.stat(follow_symlinks=False)
        except FileNotFoundError:
            if not suffix:
                raise CatalogError("Wirtelprimpf catalog database disappeared")
            continue
        if not stat.S_ISREG(path_stat.st_mode):
            raise CatalogError("Wirtelprimpf catalog snapshot source is not a regular file")
        fingerprints[suffix] = (
            path_stat.st_dev,
            path_stat.st_ino,
            path_stat.st_size,
            path_stat.st_mtime_ns,
            path_stat.st_ctime_ns,
        )
    return fingerprints


def _parse_metadata(value: Mapping[str, object]) -> _Metadata:
    expected = {
        "schema_version",
        "generation_id",
        "request_id",
        "created_at_utc",
        "operation",
        "cat_identity",
        "story_volume",
        "artifacts",
        "publication",
    }
    if set(value) != expected:
        raise CatalogValidationError("sidecar fields violate schema 1")
    if value["schema_version"] != 1 or isinstance(value["schema_version"], bool):
        raise CatalogValidationError("unsupported sidecar schema")
    generation_id = _plain_string(value["generation_id"], "generation_id")
    request_id = _plain_string(value["request_id"], "request_id")
    try:
        if str(UUID(request_id)) != request_id:
            raise ValueError
    except ValueError as exc:
        raise CatalogValidationError("request_id must be a canonical UUID") from exc
    raw_created = _plain_string(value["created_at_utc"], "created_at_utc")
    try:
        created = datetime.fromisoformat(raw_created.replace("Z", "+00:00"))
    except ValueError as exc:
        raise CatalogValidationError("created_at_utc is invalid") from exc
    if created.tzinfo is None or created.utcoffset() is None:
        raise CatalogValidationError("created_at_utc must include an offset")
    operation_value = value["operation"]
    if not isinstance(operation_value, str) or operation_value not in {"classic", "story", "secret_agent"}:
        raise CatalogValidationError("sidecar operation is invalid")
    operation = cast(CatalogOperation, operation_value)
    cat_identity = value["cat_identity"]
    if operation == "secret_agent":
        if cat_identity not in {"morticia", "gomez"}:
            raise CatalogValidationError("secret-agent sidecar requires cat_identity")
    elif cat_identity is not None:
        raise CatalogValidationError("normal sidecar must not contain cat_identity")
    story_volume = value["story_volume"]
    if story_volume is not None and (
        isinstance(story_volume, bool) or not isinstance(story_volume, int) or story_volume < 1
    ):
        raise CatalogValidationError("story_volume is invalid")
    artifact_values = value["artifacts"]
    if not isinstance(artifact_values, list) or not artifact_values:
        raise CatalogValidationError("sidecar artifacts must be a non-empty array")
    publication_value = value["publication"]
    if not isinstance(publication_value, Mapping):
        raise CatalogValidationError("sidecar publication must be an object")
    try:
        publication = GeneratorPublication.from_mapping(publication_value)
    except GeneratorModelError as exc:
        raise CatalogValidationError("sidecar publication is invalid") from exc
    return _Metadata(
        generation_id=generation_id,
        request_id=request_id,
        created_at_utc=created.astimezone(timezone.utc),
        operation=operation,
        cat_identity=cast(str | None, cat_identity),
        story_volume=cast(int | None, story_volume),
        artifacts=tuple(_parse_artifact(item) for item in artifact_values),
        publication=publication,
    )


def _parse_artifact(value: object) -> _Artifact:
    if not isinstance(value, Mapping) or set(value) != {"kind", "local_path", "repo_path", "sha256", "bytes"}:
        raise CatalogValidationError("sidecar artifact fields are invalid")
    kind = value["kind"]
    if not isinstance(kind, str) or kind not in {"image", "prompt", "story"}:
        raise CatalogValidationError("sidecar artifact kind is invalid")
    local_path = _portable_relative(value["local_path"], "artifact local_path")
    repo_value = value["repo_path"]
    repo_path = None if repo_value is None else _portable_relative(repo_value, "artifact repo_path")
    sha256 = value["sha256"]
    if not isinstance(sha256, str) or _SHA256_RE.fullmatch(sha256) is None:
        raise CatalogValidationError("sidecar artifact hash is invalid")
    byte_count = value["bytes"]
    if isinstance(byte_count, bool) or not isinstance(byte_count, int) or byte_count < 0:
        raise CatalogValidationError("sidecar artifact size is invalid")
    return _Artifact(
        kind=kind,
        local_path=local_path,
        repo_path=repo_path,
        sha256=sha256,
        bytes=byte_count,
    )


def _record_values(record: CatalogRecord) -> tuple[object, ...]:
    return (
        record.generation_id,
        record.request_id,
        record.created_at_utc.astimezone(timezone.utc).isoformat(),
        record.operation,
        record.cat_identity,
        record.story_volume,
        str(record.metadata_path),
        None if record.image_path is None else str(record.image_path),
        None if record.story_part_path is None else str(record.story_part_path),
        None if record.full_story_path is None else str(record.full_story_path),
        record.image_sha256,
        record.image_bytes,
        int(record.repo_tracked),
        record.source,
        int(record.valid),
        record.invalid_reason,
        record.story_sha256,
        record.story_bytes,
    )


def _record_from_row(row: sqlite3.Row) -> CatalogRecord:
    created = datetime.fromisoformat(cast(str, row["created_at_utc"]).replace("Z", "+00:00"))
    return CatalogRecord(
        generation_id=row["generation_id"],
        request_id=row["request_id"],
        created_at_utc=created,
        operation=cast(CatalogOperation, row["operation"]),
        cat_identity=row["cat_identity"],
        story_volume=row["story_volume"],
        metadata_path=Path(row["metadata_path"]),
        image_path=None if row["image_path"] is None else Path(row["image_path"]),
        story_part_path=None if row["story_part_path"] is None else Path(row["story_part_path"]),
        full_story_path=None if row["full_story_path"] is None else Path(row["full_story_path"]),
        image_sha256=row["image_sha256"],
        image_bytes=row["image_bytes"],
        repo_tracked=bool(row["repo_tracked"]),
        source=cast(CatalogSource, row["source"]),
        valid=bool(row["valid"]),
        invalid_reason=row["invalid_reason"],
        story_sha256=row["story_sha256"],
        story_bytes=row["story_bytes"],
    )


def _record_artifact_root(record: CatalogRecord, media_root: Path) -> Path:
    return record.metadata_path.parent if record.source == "sidecar" else media_root


def _checked_directory(path: Path, label: str) -> Path:
    if not path.is_absolute() or ".." in path.parts:
        raise CatalogValidationError(f"{label} must be an absolute normalized path")
    _reject_symlink_chain(path)
    try:
        path_stat = path.stat(follow_symlinks=False)
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise CatalogValidationError(f"{label} must exist") from exc
    if not stat.S_ISDIR(path_stat.st_mode) or resolved != path:
        raise CatalogValidationError(f"{label} must be a real directory")
    return path


def _prepare_database_path(path: Path) -> Path:
    if not path.is_absolute() or ".." in path.parts:
        raise CatalogValidationError("catalog database path must be absolute and normalized")
    _reject_symlink_chain(path.parent)
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        parent_stat = path.parent.stat(follow_symlinks=False)
    except OSError as exc:
        raise CatalogError("could not prepare catalog database directory") from exc
    if not stat.S_ISDIR(parent_stat.st_mode):
        raise CatalogError("catalog database parent must be a directory")
    os.chmod(path.parent, 0o700)
    if os.path.lexists(path):
        path_stat = path.lstat()
        if not stat.S_ISREG(path_stat.st_mode):
            raise CatalogError("catalog database must be a regular non-symlink file")
    return path


def _read_regular_file(path: Path, root: Path, limit: int, label: str) -> bytes:
    with _open_regular_file(path, root, limit, label) as (handle, _size):
        encoded = handle.read(limit + 1)
    if len(encoded) > limit:
        raise CatalogValidationError(f"{label} exceeds size limit")
    return encoded


@contextmanager
def _open_regular_file(
    path: Path,
    root: Path,
    limit: int,
    label: str,
) -> Iterator[tuple[BinaryIO, int]]:
    root = _checked_directory(root, f"{label} root")
    try:
        relative = path.relative_to(root)
    except ValueError as exc:
        raise CatalogValidationError(f"{label} escapes allowed root") from exc
    if not relative.parts or any(part in {"", ".", ".."} for part in relative.parts):
        raise CatalogValidationError(f"{label} path is invalid")
    try:
        resolved = path.resolve(strict=True)
        resolved.relative_to(root)
    except (OSError, ValueError) as exc:
        raise CatalogValidationError(f"{label} escapes allowed root") from exc
    if resolved != path:
        raise CatalogValidationError(f"{label} must not contain a symlink")
    _reject_symlink_chain(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise CatalogValidationError(f"{label} must be a readable regular non-symlink file") from exc
    try:
        file_stat = os.fstat(descriptor)
        if not stat.S_ISREG(file_stat.st_mode):
            raise CatalogValidationError(f"{label} must be a regular file")
        if file_stat.st_size > limit:
            raise CatalogValidationError(f"{label} exceeds size limit")
        with os.fdopen(descriptor, "rb", closefd=True) as handle:
            descriptor = -1
            yield handle, file_stat.st_size
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _artifact_digest(path: Path, root: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    observed_bytes = 0
    with _open_regular_file(path, root, _MAX_ARTIFACT_BYTES, "artifact") as (handle, _size):
        while chunk := handle.read(1_048_576):
            observed_bytes += len(chunk)
            if observed_bytes > _MAX_ARTIFACT_BYTES:
                raise CatalogValidationError("artifact exceeds size limit")
            digest.update(chunk)
    return digest.hexdigest(), observed_bytes


def _read_markdown(path: Path, root: Path) -> str:
    encoded = _read_regular_file(path, root, _MAX_MARKDOWN_BYTES, "story document")
    try:
        return encoded.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CatalogValidationError("story document is not UTF-8") from exc


def _read_safe_story_document(path: Path, root: Path) -> str:
    checked_root = _checked_directory(root, "story document root")
    try:
        path.relative_to(checked_root)
        resolved = path.resolve(strict=True)
        relative = resolved.relative_to(checked_root)
    except (OSError, ValueError) as exc:
        raise CatalogValidationError("story document escapes allowed root") from exc
    if resolved.suffix.casefold() != ".md" or _excluded_relative(relative.as_posix()):
        raise CatalogValidationError("story document resolves to excluded media")
    encoded = _read_regular_file(
        resolved,
        checked_root,
        _MAX_MARKDOWN_BYTES,
        "story document",
    )
    try:
        return encoded.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CatalogValidationError("story document is not UTF-8") from exc


def _story_title(path: Path, root: Path) -> str | None:
    try:
        match = _H1_RE.search(_read_safe_story_document(path, root))
    except CatalogValidationError:
        return None
    return None if match is None else match.group(1).strip()


def _plain_string(value: object, field: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 512:
        raise CatalogValidationError(f"{field} must be a non-empty bounded string")
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in value):
        raise CatalogValidationError(f"{field} contains control characters")
    return value


def _portable_relative(value: object, field: str) -> str:
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
        raise CatalogValidationError(f"{field} must be a portable relative path")
    raw_parts = value.split("/")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in raw_parts):
        raise CatalogValidationError(f"{field} must be a portable relative path")
    return path.as_posix()


def _excluded_relative(value: str) -> bool:
    parts = tuple(part.casefold() for part in PurePosixPath(value).parts)
    return any(part in _EXCLUDED_DIRECTORIES for part in parts) or any(
        ".tmp" in part or ".corrupt" in part for part in parts
    )


def _repository_relative(path: Path, root: Path) -> str | None:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return None


def _reject_symlink_chain(path: Path) -> None:
    for candidate in (path, *path.parents):
        try:
            if candidate.is_symlink():
                raise CatalogValidationError(f"path contains symlink: {path}")
        except OSError as exc:
            raise CatalogValidationError(f"could not inspect path: {path}") from exc


def _aware_utc(value: datetime, label: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{label} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _int_to_roman(value: int) -> str:
    remaining = value
    parts: list[str] = []
    for number, token in (
        (1000, "M"),
        (900, "CM"),
        (500, "D"),
        (400, "CD"),
        (100, "C"),
        (90, "XC"),
        (50, "L"),
        (40, "XL"),
        (10, "X"),
        (9, "IX"),
        (5, "V"),
        (4, "IV"),
        (1, "I"),
    ):
        count, remaining = divmod(remaining, number)
        parts.append(token * count)
    return "".join(parts)


def _roman_to_int(value: str) -> int | None:
    if not value:
        return None
    values = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}
    total = 0
    previous = 0
    for character in reversed(value):
        current = values.get(character)
        if current is None:
            return None
        if current < previous:
            total -= current
        else:
            total += current
            previous = current
    return total if 0 < total <= 3999 and _int_to_roman(total) == value else None


def _secure_database_files(database_path: Path) -> None:
    for path in (
        database_path,
        database_path.with_name(f"{database_path.name}-wal"),
        database_path.with_name(f"{database_path.name}-shm"),
        database_path.with_name(f"{database_path.name}-journal"),
    ):
        if not os.path.lexists(path):
            continue
        path_stat = path.lstat()
        if not stat.S_ISREG(path_stat.st_mode):
            raise CatalogError(f"catalog database file is unsafe: {path.name}")
        os.chmod(path, 0o600)


def _ensure_private_database_file(database_path: Path) -> None:
    flags = (
        os.O_RDWR
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        descriptor = os.open(database_path, flags, 0o600)
    except FileExistsError:
        path_stat = database_path.lstat()
        if not stat.S_ISREG(path_stat.st_mode):
            raise CatalogError("catalog database must be a regular non-symlink file") from None
        os.chmod(database_path, 0o600)
        return
    except OSError as exc:
        raise CatalogError("could not create private catalog database") from exc
    try:
        os.fchmod(descriptor, 0o600)
    finally:
        os.close(descriptor)


def _quarantine_database(database_path: Path) -> None:
    if not os.path.lexists(database_path):
        return
    path_stat = database_path.lstat()
    if not stat.S_ISREG(path_stat.st_mode):
        raise CatalogError("cannot quarantine unsafe catalog database")
    for _attempt in range(16):
        quarantine = database_path.with_name(
            f"{database_path.name}.corrupt.{time.time_ns()}.{secrets.token_hex(4)}"
        )
        try:
            os.link(database_path, quarantine, follow_symlinks=False)
        except FileExistsError:
            continue
        except OSError as exc:
            raise CatalogError("could not quarantine corrupt catalog database") from exc
        database_path.unlink()
        os.chmod(quarantine, 0o600)
        for suffix in ("-wal", "-shm", "-journal"):
            auxiliary = database_path.with_name(f"{database_path.name}{suffix}")
            if os.path.lexists(auxiliary):
                auxiliary.unlink()
        return
    raise CatalogError("could not allocate unique catalog quarantine path")
