from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import threading
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from http.client import HTTPMessage
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import IO, Protocol, cast
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

from TeeBotus.features.wirtelprimpf.models import (
    CatalogIssue,
    CatalogOperation,
    CatalogRebuildResult,
    CatalogRecord,
    CatalogSource,
    GeneratorResult,
    StoryVolume,
)


_REMOTE_REF = "refs/remotes/origin/main"
_OWNER = "H234598"
_MEDIA_SCHEMA = "1.0.0"
_MAX_MANIFEST_BYTES = 32 * 1_048_576
_MAX_STORY_BYTES = 16 * 1_048_576
_MAX_ASSET_BYTES = 80 * 1_048_576
_COMMIT_RE = re.compile(r"[0-9a-f]{40}\Z")
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_SAFE_COMPONENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,255}\Z")
_ASSET_ID_RE = re.compile(r"archive-([0-9]{4})-[0-9a-f]{16}-[0-9a-f]{8}\Z")
_ARCHIVE_RE = re.compile(r"Wirtelprimpf-([0-9]{4})\Z")
_RELEASE_TAG_RE = re.compile(r"archive-([0-9]{4})-media-([0-9]{4})\Z")
_STORY_DOCUMENT_RE = re.compile(r"Wirtelprimpf_Story_([IVXLCDM]+)\.md\Z")
_H1_RE = re.compile(r"^#\s+(.+?)\s*$", re.MULTILINE)
_H2_RE = re.compile(r"^##\s+(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s*$", re.MULTILINE)
_SOURCE_TIMESTAMP_RE = re.compile(
    r"^wirtelprimpf_(\d{4}-\d{2}-\d{2})_(\d{2}-\d{2}-\d{2})(?:-\d{6})?"
)
_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".avif"})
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
    "full_story_sha256",
    "full_story_bytes",
    "image_sha256",
    "image_bytes",
    "manifest_confirmed",
    "source",
    "valid",
    "invalid_reason",
    "story_sha256",
    "story_bytes",
    "image_url",
    "image_mime_type",
    "release_tag",
    "archive_repository",
    "asset_name",
    "original_sha256",
    "original_bytes",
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
  full_story_sha256 TEXT,
  full_story_bytes INTEGER,
  image_sha256 TEXT,
  image_bytes INTEGER,
  manifest_confirmed INTEGER NOT NULL,
  source TEXT NOT NULL,
  valid INTEGER NOT NULL,
  invalid_reason TEXT NOT NULL DEFAULT '',
  story_sha256 TEXT,
  story_bytes INTEGER,
  image_url TEXT,
  image_mime_type TEXT,
  release_tag TEXT,
  archive_repository TEXT,
  asset_name TEXT,
  original_sha256 TEXT,
  original_bytes INTEGER
);
CREATE INDEX IF NOT EXISTS generations_story_time
  ON generations(operation, story_volume, created_at_utc);
CREATE INDEX IF NOT EXISTS generations_original_sha
  ON generations(original_sha256);
"""
_UPSERT = f"""
INSERT INTO generations ({', '.join(_EXPECTED_COLUMNS)})
VALUES ({', '.join('?' for _column in _EXPECTED_COLUMNS)})
ON CONFLICT(generation_id) DO UPDATE SET
{', '.join(f'{column}=excluded.{column}' for column in _EXPECTED_COLUMNS[1:])}
"""


class CatalogError(RuntimeError):
    """Catalog persistence or trusted release metadata failed."""


class CatalogValidationError(CatalogError):
    """Release metadata or asset bytes violated the manifest contract."""


class RandomLike(Protocol):
    def choice(self, values: Sequence[CatalogRecord]) -> CatalogRecord: ...


AssetLoader = Callable[[str, int], tuple[bytes, str]]


class WirtelprimpfCatalog:
    """Rebuildable PII-free index over one release-only archive."""

    def __init__(
        self,
        archive_root: Path,
        database_path: Path,
        *,
        asset_loader: AssetLoader | None = None,
    ) -> None:
        self.repository_root = _checked_directory(Path(archive_root), "archive root")
        match = _ARCHIVE_RE.fullmatch(self.repository_root.name)
        if match is None:
            raise CatalogValidationError("archive root name violates repository contract")
        self.archive_index = int(match.group(1))
        self.archive_repository = self.repository_root.name
        self.database_path = _prepare_database_path(Path(database_path))
        self.media_root = self.database_path.parent / "media-cache"
        _prepare_private_directory(self.media_root)
        self._asset_loader = asset_loader or _download_release_asset
        self._lock = threading.RLock()
        self._initialize_database()

    def rebuild(self, *, expected_revision: str | None = None) -> CatalogRebuildResult:
        revision = self._remote_revision()
        if expected_revision is not None and revision != expected_revision:
            raise CatalogValidationError("archive remote revision does not match generator result")
        paths = self._remote_paths(revision)
        image_paths = [path for path in paths if PurePosixPath(path).suffix.casefold() in _IMAGE_SUFFIXES]
        if image_paths:
            raise CatalogValidationError("release-only archive tracks image blobs")
        manifest_bytes = self._git_blob("media-manifest.json", _MAX_MANIFEST_BYTES, revision=revision)
        manifest = _json_object(manifest_bytes, "media manifest")
        shards = self._validate_manifest_header(manifest)
        story_index = self._story_index(paths, revision)
        raw_media = cast(list[object], manifest["media"])
        fixed_release_assets = {
            (tag, name)
            for tag, (_records, _assets, fixed_assets) in shards.items()
            if fixed_assets
            for name in (f"{tag}-originals.zip", f"{tag}-manifest.json")
        }
        raw_counts, raw_asset_counts = self._validate_raw_manifest_records(
            raw_media,
            fixed_release_assets,
        )
        records: list[CatalogRecord] = []
        issues: list[CatalogIssue] = []
        for raw in raw_media:
            try:
                records.append(self._manifest_record(raw, paths, story_index, revision))
            except CatalogValidationError as exc:
                issues.append(CatalogIssue(self.repository_root / "media-manifest.json", str(exc)))
        for tag, (expected_count, expected_assets, fixed_assets) in shards.items():
            if raw_counts.get(tag, 0) != expected_count:
                raise CatalogValidationError("media manifest shard record count mismatch")
            if raw_asset_counts.get(tag, 0) + fixed_assets != expected_assets:
                raise CatalogValidationError("media manifest shard asset count mismatch")
        if set(raw_counts) != set(shards):
            raise CatalogValidationError("media manifest references an unknown release shard")

        with self._lock, self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute("DELETE FROM generations")
                connection.executemany(_UPSERT, (_record_values(record) for record in records))
            except BaseException:
                connection.rollback()
                raise
            connection.commit()
        return CatalogRebuildResult(
            indexed=len(records),
            invalid=0,
            skipped=len(issues),
            issues=tuple(issues),
        )

    def confirm_result(self, result: GeneratorResult) -> CatalogRecord | None:
        if not isinstance(result, GeneratorResult):
            raise CatalogValidationError("generator result is invalid")
        if (
            result.status != "succeeded"
            or not result.publication.repository_updated
            or result.publication.push_status != "pushed"
        ):
            return None
        images = [artifact for artifact in result.artifacts if artifact.kind == "image"]
        if len(images) != 1:
            raise CatalogValidationError("generator result requires exactly one image")
        self.rebuild(expected_revision=result.publication.commit_sha)
        matches = self._records(
            "valid = 1 AND manifest_confirmed = 1 AND original_sha256 = ? AND original_bytes = ?",
            (images[0].sha256, images[0].bytes),
        )
        if len(matches) != 1:
            raise CatalogValidationError("published image is not uniquely manifest-confirmed")
        return matches[0]

    def upsert_metadata(self, _metadata_path: Path) -> CatalogRecord:
        raise CatalogValidationError("local sidecars are not release-manifest authority")

    def record_count(self) -> int:
        with self._lock, self._connection() as connection:
            row = connection.execute("SELECT COUNT(*) FROM generations").fetchone()
        return 0 if row is None else int(row[0])

    def snapshot_record_count(self) -> int:
        return snapshot_catalog_record_count(self.database_path)

    def inspect_source(self) -> CatalogRebuildResult:
        """Validate remote-tracking manifests without mutating live catalog state."""

        with TemporaryDirectory(prefix="teebotus-catalog-source-") as directory:
            return WirtelprimpfCatalog(
                self.repository_root,
                Path(directory) / "catalog.sqlite3",
                asset_loader=self._asset_loader,
            ).rebuild()

    def random_normal_image(self, *, rng: RandomLike) -> CatalogRecord | None:
        records = self._records(
            "valid = 1 AND manifest_confirmed = 1 AND operation IN ('classic', 'story') "
            "AND image_url IS NOT NULL",
            (),
        )
        return None if not records else rng.choice(records)

    def read_verified_image(self, record: CatalogRecord, *, max_bytes: int) -> bytes:
        if (
            not isinstance(record, CatalogRecord)
            or not record.valid
            or not record.manifest_confirmed
            or record.source != "manifest"
            or record.image_path is None
            or record.image_url is None
            or record.image_mime_type is None
            or record.image_sha256 is None
            or record.image_bytes is None
            or record.image_bytes < 1
        ):
            raise CatalogValidationError("image record is not manifest-confirmed")
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < record.image_bytes:
            raise CatalogValidationError("image exceeds configured delivery limit")
        expected_path = self.media_root / "assets" / f"{record.image_sha256}.webp"
        if record.image_path != expected_path:
            raise CatalogValidationError("image cache path violates manifest contract")
        _validate_release_url(
            record.image_url,
            owner=_OWNER,
            repository=self.archive_repository,
            tag=record.release_tag,
            asset_name=record.asset_name,
        )
        if os.path.lexists(expected_path):
            try:
                return _verified_file_bytes(
                    expected_path,
                    self.media_root,
                    record.image_bytes,
                    record.image_sha256,
                    "cached release asset",
                )
            except CatalogValidationError:
                if expected_path.is_symlink() or not expected_path.is_file():
                    raise
                expected_path.unlink()
        try:
            data, content_type = self._asset_loader(record.image_url, record.image_bytes)
        except CatalogValidationError:
            raise
        except Exception as exc:
            raise CatalogValidationError("release asset download failed") from exc
        if not isinstance(data, bytes) or not isinstance(content_type, str):
            raise CatalogValidationError("release asset loader returned invalid data")
        if content_type.split(";", 1)[0].strip().casefold() not in {
            record.image_mime_type,
            "application/octet-stream",
        }:
            raise CatalogValidationError("release asset MIME type mismatch")
        if len(data) != record.image_bytes or hashlib.sha256(data).hexdigest() != record.image_sha256:
            raise CatalogValidationError("release asset hash or size mismatch")
        if record.image_mime_type == "image/webp" and not _is_webp(data):
            raise CatalogValidationError("release asset bytes do not match WebP MIME type")
        _atomic_private_bytes(expected_path, data)
        return data

    def read_verified_story_part(self, record: CatalogRecord, *, max_bytes: int) -> str:
        if (
            not isinstance(record, CatalogRecord)
            or not record.valid
            or not record.manifest_confirmed
            or record.story_part_path is None
            or record.story_sha256 is None
            or record.story_bytes is None
        ):
            raise CatalogValidationError("story record is not manifest-confirmed")
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < record.story_bytes:
            raise CatalogValidationError("story part exceeds configured limit")
        data = _verified_file_bytes(
            record.story_part_path,
            self.media_root,
            record.story_bytes,
            record.story_sha256,
            "story part",
        )
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CatalogValidationError("story part is not UTF-8") from exc

    def invalidate(self, generation_id: str, reason: str) -> None:
        if not isinstance(generation_id, str) or not generation_id:
            raise CatalogValidationError("generation_id is invalid")
        if not isinstance(reason, str) or not reason:
            raise CatalogValidationError("invalid reason is empty")
        try:
            with self._lock, self._connection() as connection:
                cursor = connection.execute(
                    "UPDATE generations SET valid = 0, invalid_reason = ? WHERE generation_id = ?",
                    (reason, generation_id),
                )
                if cursor.rowcount != 1:
                    raise CatalogValidationError("catalog record does not exist")
                connection.commit()
        except sqlite3.DatabaseError as exc:
            raise CatalogError("could not invalidate Wirtelprimpf catalog record") from exc

    def story_volumes(self) -> tuple[StoryVolume, ...]:
        records = self._records(
            "valid = 1 AND manifest_confirmed = 1 AND operation = 'story' "
            "AND story_volume IS NOT NULL",
            (),
        )
        grouped: dict[int, list[CatalogRecord]] = {}
        for record in records:
            assert record.story_volume is not None
            grouped.setdefault(record.story_volume, []).append(record)
        volumes: list[StoryVolume] = []
        for volume, entries in sorted(grouped.items()):
            sources = {
                (entry.full_story_path, entry.full_story_sha256, entry.full_story_bytes)
                for entry in entries
                if entry.full_story_path is not None
                and entry.full_story_sha256 is not None
                and entry.full_story_bytes is not None
            }
            if len(sources) != 1:
                raise CatalogValidationError("story volume has no unique canonical story document")
            full_story, full_story_sha, full_story_bytes = sources.pop()
            assert full_story is not None
            assert full_story_sha is not None
            assert full_story_bytes is not None
            full_story_data = _verified_file_bytes(
                full_story,
                self.media_root,
                full_story_bytes,
                full_story_sha,
                "cached canonical story",
            )
            title = _story_title(full_story_data)
            volumes.append(
                StoryVolume(
                    volume=volume,
                    title=title or f"Wirtelprimpf Story {_int_to_roman(volume)}",
                    full_story_path=full_story,
                    artifact_count=len(entries),
                    full_story_sha256=full_story_sha,
                    full_story_bytes=full_story_bytes,
                )
            )
        return tuple(volumes)

    def story_artifacts(self, volume: int) -> tuple[CatalogRecord, ...]:
        if isinstance(volume, bool) or not isinstance(volume, int) or volume < 1:
            raise ValueError("story volume must be a positive integer")
        return self._records(
            "valid = 1 AND manifest_confirmed = 1 AND operation = 'story' AND story_volume = ?",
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
            "valid = 1 AND manifest_confirmed = 1 AND operation = 'story' "
            "AND created_at_utc >= ? AND created_at_utc < ?",
            (start.isoformat(), end.isoformat()),
        )

    def _validate_manifest_header(
        self,
        manifest: Mapping[str, object],
    ) -> dict[str, tuple[int, int, int]]:
        required = {
            "archive_index",
            "archive_repository",
            "media",
            "media_count",
            "owner",
            "schema_version",
            "shards",
        }
        if set(manifest) not in (required, required | {"generated_at"}):
            raise CatalogValidationError("media manifest fields are invalid")
        media = manifest.get("media")
        shards = manifest.get("shards")
        archive_index = manifest.get("archive_index")
        media_count = manifest.get("media_count")
        if (
            manifest.get("schema_version") != _MEDIA_SCHEMA
            or isinstance(archive_index, bool)
            or not isinstance(archive_index, int)
            or archive_index != self.archive_index
            or manifest.get("archive_repository") != self.archive_repository
            or manifest.get("owner") != _OWNER
            or not isinstance(media, list)
            or not isinstance(shards, list)
            or isinstance(media_count, bool)
            or not isinstance(media_count, int)
            or media_count != len(media)
        ):
            raise CatalogValidationError("media manifest identity or count mismatch")
        generated_at = manifest.get("generated_at")
        if generated_at is not None and (
            not isinstance(generated_at, str) or not generated_at.strip()
        ):
            raise CatalogValidationError("media manifest generated_at is invalid")
        result: dict[str, tuple[int, int, int]] = {}
        previous = 0
        allowed = {
            "asset_count",
            "bundle_asset_name",
            "bundle_sha256",
            "index",
            "manifest_asset_name",
            "manifest_sha256",
            "open",
            "record_count",
            "tag",
        }
        for raw in shards:
            if not isinstance(raw, Mapping) or not {"asset_count", "index", "record_count", "tag"} <= set(raw):
                raise CatalogValidationError("media manifest shard is invalid")
            if not set(raw) <= allowed:
                raise CatalogValidationError("media manifest shard fields are invalid")
            index = raw.get("index")
            count = raw.get("record_count")
            assets = raw.get("asset_count")
            if (
                isinstance(index, bool)
                or not isinstance(index, int)
                or index != previous + 1
                or isinstance(count, bool)
                or not isinstance(count, int)
                or count < 0
                or isinstance(assets, bool)
                or not isinstance(assets, int)
                or not 0 <= assets < 1_000
            ):
                raise CatalogValidationError("media manifest shard counters are invalid")
            tag = f"archive-{self.archive_index:04d}-media-{index:04d}"
            if raw.get("tag") != tag or tag in result:
                raise CatalogValidationError("media manifest shard tag is invalid")
            if "open" in raw and not isinstance(raw.get("open"), bool):
                raise CatalogValidationError("media manifest shard open flag is invalid")
            bundle_fields = {
                "bundle_asset_name",
                "bundle_sha256",
                "manifest_asset_name",
                "manifest_sha256",
            }
            present_bundle_fields = set(raw) & bundle_fields
            if present_bundle_fields and present_bundle_fields != bundle_fields:
                raise CatalogValidationError("media manifest shard bundle fields are incomplete")
            fixed_assets = 0
            if present_bundle_fields:
                if raw.get("open") is True:
                    raise CatalogValidationError("open media manifest shard has migration assets")
                if (
                    raw.get("bundle_asset_name") != f"{tag}-originals.zip"
                    or raw.get("manifest_asset_name") != f"{tag}-manifest.json"
                ):
                    raise CatalogValidationError("media manifest shard asset name is invalid")
                _sha256(raw.get("bundle_sha256"), "shard bundle sha256")
                _sha256(raw.get("manifest_sha256"), "shard manifest sha256")
                fixed_assets = 2
            result[tag] = (count, assets, fixed_assets)
            previous = index
        return result

    def _validate_raw_manifest_records(
        self,
        raw_media: Sequence[object],
        fixed_release_assets: set[tuple[str, str]],
    ) -> tuple[dict[str, int], dict[str, int]]:
        record_counts: dict[str, int] = {}
        asset_counts: dict[str, int] = {}
        asset_ids: set[str] = set()
        release_assets = set(fixed_release_assets)
        for raw in raw_media:
            if not isinstance(raw, Mapping):
                raise CatalogValidationError("media record is not an object")
            source_path = _portable_path(raw.get("source_path"), "source_path")
            original_sha = _sha256(raw.get("sha256"), "original sha256")
            expected_id = (
                f"archive-{self.archive_index:04d}-{original_sha[:16]}-"
                f"{hashlib.sha256(source_path.encode('utf-8')).hexdigest()[:8]}"
            )
            if raw.get("asset_id") != expected_id:
                raise CatalogValidationError("derived media asset_id mismatch")
            if expected_id in asset_ids:
                raise CatalogValidationError("duplicate media asset_id")
            asset_ids.add(expected_id)
            tag = _release_tag(raw.get("release_tag"), self.archive_index)
            original = raw.get("original")
            variants = raw.get("variants")
            if not isinstance(original, Mapping) or not isinstance(variants, list):
                raise CatalogValidationError("media release assets are invalid")
            names = [_asset_name(original.get("asset_name"))]
            for variant in variants:
                if not isinstance(variant, Mapping):
                    raise CatalogValidationError("media variant is invalid")
                names.append(_asset_name(variant.get("asset_name")))
            record_asset = raw.get("record")
            if record_asset is not None:
                if not isinstance(record_asset, Mapping):
                    raise CatalogValidationError("media record sidecar asset is invalid")
                names.append(_asset_name(record_asset.get("asset_name")))
            for name in names:
                release_asset = (tag, name)
                if release_asset in release_assets:
                    raise CatalogValidationError("duplicate media release asset name")
                release_assets.add(release_asset)
            record_counts[tag] = record_counts.get(tag, 0) + 1
            asset_counts[tag] = asset_counts.get(tag, 0) + len(names)
        return record_counts, asset_counts

    def _manifest_record(
        self,
        raw: object,
        paths: frozenset[str],
        story_index: Mapping[str, tuple[int, str, bytes]],
        revision: str,
    ) -> CatalogRecord:
        required = {
            "asset_id",
            "byte_size",
            "height",
            "kind",
            "mime_type",
            "original",
            "prompt_path",
            "release_tag",
            "sha256",
            "source_path",
            "story_part_path",
            "variants",
            "width",
        }
        if not isinstance(raw, Mapping) or set(raw) not in (required, required | {"record"}):
            raise CatalogValidationError("media record fields are invalid")
        asset_id = _string(raw.get("asset_id"), "asset_id")
        asset_match = _ASSET_ID_RE.fullmatch(asset_id)
        if asset_match is None or int(asset_match.group(1)) != self.archive_index:
            raise CatalogValidationError("media asset_id is invalid")
        kind = raw.get("kind")
        if kind not in {"classic", "story", "legacy"}:
            raise CatalogValidationError("private or unknown media kind is not catalogable")
        operation: CatalogOperation = "story" if kind == "story" else "classic"
        source_path = _portable_path(raw.get("source_path"), "source_path")
        prompt_path = _portable_path(raw.get("prompt_path"), "prompt_path")
        _resolve_remote_path(prompt_path, paths)
        story_value = raw.get("story_part_path")
        story_relative = None if story_value is None else _portable_path(story_value, "story_part_path")
        original_sha = _sha256(raw.get("sha256"), "original sha256")
        original_bytes = _positive_int(
            raw.get("byte_size"),
            "original byte_size",
            _MAX_ASSET_BYTES,
        )
        _positive_int(raw.get("width"), "original width", 100_000)
        _positive_int(raw.get("height"), "original height", 100_000)
        if raw.get("mime_type") not in {"image/png", "image/jpeg", "image/webp"}:
            raise CatalogValidationError("original MIME type is invalid")
        tag = _release_tag(raw.get("release_tag"), self.archive_index)
        original = raw.get("original")
        if not isinstance(original, Mapping) or set(original) != {"asset_name", "url"}:
            raise CatalogValidationError("original release asset is invalid")
        original_name = _asset_name(original.get("asset_name"))
        _validate_release_url(
            _string(original.get("url"), "original URL"),
            owner=_OWNER,
            repository=self.archive_repository,
            tag=tag,
            asset_name=original_name,
        )
        variants = raw.get("variants")
        if not isinstance(variants, list):
            raise CatalogValidationError("media variants are invalid")
        selected: Mapping[str, object] | None = None
        requested_widths: set[int] = set()
        for variant in variants:
            if not isinstance(variant, Mapping) or set(variant) != {
                "actual_height",
                "actual_width",
                "asset_name",
                "byte_size",
                "mime_type",
                "requested_width",
                "sha256",
                "url",
            }:
                raise CatalogValidationError("media variant fields are invalid")
            requested_width = _positive_int(
                variant.get("requested_width"),
                "variant requested_width",
                100_000,
            )
            if requested_width in requested_widths:
                raise CatalogValidationError("media record contains duplicate variant widths")
            requested_widths.add(requested_width)
            if variant.get("mime_type") != "image/webp":
                raise CatalogValidationError("media variant MIME type is invalid")
            variant_name = _asset_name(variant.get("asset_name"))
            _validate_release_url(
                _string(variant.get("url"), "variant URL"),
                owner=_OWNER,
                repository=self.archive_repository,
                tag=tag,
                asset_name=variant_name,
            )
            _sha256(variant.get("sha256"), "variant sha256")
            _positive_int(variant.get("byte_size"), "variant byte_size", _MAX_ASSET_BYTES)
            _positive_int(variant.get("actual_width"), "variant width", 100_000)
            _positive_int(variant.get("actual_height"), "variant height", 100_000)
            if requested_width == 640:
                if selected is not None:
                    raise CatalogValidationError("media record contains duplicate w640 variants")
                selected = variant
        if selected is None or selected.get("mime_type") != "image/webp":
            raise CatalogValidationError("media record has no WebP w640 variant")
        asset_name = _asset_name(selected.get("asset_name"))
        image_url = _string(selected.get("url"), "variant URL")
        _validate_release_url(
            image_url,
            owner=_OWNER,
            repository=self.archive_repository,
            tag=tag,
            asset_name=asset_name,
        )
        image_sha = _sha256(selected.get("sha256"), "variant sha256")
        image_bytes = _positive_int(selected.get("byte_size"), "variant byte_size", _MAX_ASSET_BYTES)
        _positive_int(selected.get("actual_width"), "variant width", 100_000)
        _positive_int(selected.get("actual_height"), "variant height", 100_000)
        record_asset = raw.get("record")
        if record_asset is not None:
            if not isinstance(record_asset, Mapping) or set(record_asset) != {
                "asset_name",
                "byte_size",
                "sha256",
                "url",
            }:
                raise CatalogValidationError("media record sidecar asset is invalid")
            record_name = _asset_name(record_asset.get("asset_name"))
            _validate_release_url(
                _string(record_asset.get("url"), "record URL"),
                owner=_OWNER,
                repository=self.archive_repository,
                tag=tag,
                asset_name=record_name,
            )
            _sha256(record_asset.get("sha256"), "record sha256")
            _positive_int(record_asset.get("byte_size"), "record byte_size", _MAX_ASSET_BYTES)

        story_volume: int | None = None
        story_part_path: Path | None = None
        full_story_path: Path | None = None
        full_story_sha: str | None = None
        full_story_bytes: int | None = None
        story_sha: str | None = None
        story_bytes: int | None = None
        if operation == "story":
            if story_relative is None:
                raise CatalogValidationError("story media has no story_part_path")
            remote_story = _resolve_remote_path(story_relative, paths)
            part = self._git_blob(remote_story, _MAX_STORY_BYTES, revision=revision)
            try:
                part_text = part.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise CatalogValidationError("story part is not UTF-8") from exc
            headings = _H2_RE.findall(part_text)
            if not headings:
                raise CatalogValidationError("story part has no canonical timestamp")
            created = _local_timestamp(headings[0])
            story_sha = hashlib.sha256(part).hexdigest()
            story_bytes = len(part)
            story_part_path = self._cache_story(remote_story, part)
            canonical_matches = {
                (story_index[heading][0], story_index[heading][1])
                for heading in headings
                if heading in story_index
            }
            if len(canonical_matches) != 1:
                raise CatalogValidationError("story part has no unique canonical story document")
            story_volume, full_remote = canonical_matches.pop()
            full = story_index[next(heading for heading in headings if heading in story_index)][2]
            full_story_path = self._cache_story(full_remote, full)
            full_story_sha = hashlib.sha256(full).hexdigest()
            full_story_bytes = len(full)
        else:
            if story_relative is not None:
                raise CatalogValidationError("classic media unexpectedly references a story part")
            match = _SOURCE_TIMESTAMP_RE.match(PurePosixPath(source_path).name)
            if match is None:
                raise CatalogValidationError("classic media source has no canonical timestamp")
            created = _local_timestamp(f"{match.group(1)} {match.group(2).replace('-', ':')}")

        cache_path = self.media_root / "assets" / f"{image_sha}.webp"
        return CatalogRecord(
            generation_id=asset_id,
            request_id=asset_id,
            created_at_utc=created,
            operation=operation,
            cat_identity=None,
            story_volume=story_volume,
            metadata_path=self.repository_root / "media-manifest.json",
            image_path=cache_path,
            story_part_path=story_part_path,
            full_story_path=full_story_path,
            full_story_sha256=full_story_sha,
            full_story_bytes=full_story_bytes,
            image_sha256=image_sha,
            image_bytes=image_bytes,
            manifest_confirmed=True,
            source="manifest",
            valid=True,
            story_sha256=story_sha,
            story_bytes=story_bytes,
            image_url=image_url,
            image_mime_type="image/webp",
            release_tag=tag,
            archive_repository=self.archive_repository,
            asset_name=asset_name,
            original_sha256=original_sha,
            original_bytes=original_bytes,
        )

    def _story_index(
        self,
        paths: frozenset[str],
        revision: str,
    ) -> dict[str, tuple[int, str, bytes]]:
        index: dict[str, tuple[int, str, bytes]] = {}
        for path in sorted(paths):
            match = _STORY_DOCUMENT_RE.fullmatch(PurePosixPath(path).name)
            if match is None or not path.startswith("Wirtelprimpf/"):
                continue
            volume = _roman_to_int(match.group(1))
            data = self._git_blob(path, _MAX_STORY_BYTES, revision=revision)
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise CatalogValidationError("canonical story document is not UTF-8") from exc
            for heading in _H2_RE.findall(text):
                if heading in index:
                    raise CatalogValidationError("canonical story timestamp is ambiguous")
                index[heading] = (volume, path, data)
        return index

    def _cache_story(self, remote_path: str, data: bytes) -> Path:
        digest = hashlib.sha256(data).hexdigest()
        target = self.media_root / "stories" / digest[:16] / PurePosixPath(remote_path).name
        if os.path.lexists(target):
            _verified_file_bytes(target, self.media_root, len(data), digest, "cached story")
        else:
            _atomic_private_bytes(target, data)
        return target

    def _remote_revision(self) -> str:
        encoded = self._git(["rev-parse", "--verify", _REMOTE_REF], 64)
        try:
            revision = encoded.decode("ascii").strip()
        except UnicodeDecodeError as exc:
            raise CatalogError("archive remote revision is invalid") from exc
        if _COMMIT_RE.fullmatch(revision) is None:
            raise CatalogError("archive remote revision is invalid")
        return revision

    def _remote_paths(self, revision: str) -> frozenset[str]:
        encoded = self._git(["ls-tree", "-r", "--name-only", "-z", revision], 8 * 1_048_576)
        try:
            values = encoded.decode("utf-8").split("\0")
        except UnicodeDecodeError as exc:
            raise CatalogError("archive Git paths are not UTF-8") from exc
        return frozenset(_portable_path(value, "Git path") for value in values if value)

    def _git_blob(self, relative: str, limit: int, *, revision: str) -> bytes:
        relative = _portable_path(relative, "Git blob path")
        size_raw = self._git(["cat-file", "-s", f"{revision}:{relative}"], 128)
        try:
            size = int(size_raw.decode("ascii").strip())
        except (UnicodeError, ValueError) as exc:
            raise CatalogError("archive Git blob size is invalid") from exc
        if size < 0 or size > limit:
            raise CatalogValidationError("archive Git blob exceeds size limit")
        data = self._git(["show", f"{revision}:{relative}"], limit)
        if len(data) != size:
            raise CatalogError("archive Git blob size changed during read")
        return data

    def _git(self, args: list[str], limit: int) -> bytes:
        try:
            git = shutil.which("git", path=os.defpath)
            if git is None:
                raise OSError("git is unavailable")
            completed = subprocess.run(
                [git, "-C", str(self.repository_root), *args],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=False,
                env={},
                shell=False,
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CatalogError("could not read archive remote-tracking state") from exc
        if completed.returncode != 0 or len(completed.stdout) > limit:
            raise CatalogError("could not read archive remote-tracking state")
        return completed.stdout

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

    def _initialize_database(self) -> None:
        for attempt in range(2):
            try:
                with self._connection() as connection:
                    connection.executescript(_SCHEMA)
                    columns = tuple(row[1] for row in connection.execute("PRAGMA table_info(generations)"))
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
    source = Path(database_path)
    if not os.path.lexists(source):
        return 0
    for _attempt in range(3):
        before = _snapshot_fingerprints(source)
        with TemporaryDirectory(prefix="teebotus-catalog-snapshot-") as directory:
            snapshot = Path(directory) / "catalog.sqlite3"
            try:
                for suffix in before:
                    shutil.copyfile(source if not suffix else Path(f"{source}{suffix}"), snapshot if not suffix else Path(f"{snapshot}{suffix}"))
            except FileNotFoundError:
                continue
            if before != _snapshot_fingerprints(source):
                continue
            try:
                connection = sqlite3.connect(f"{snapshot.resolve().as_uri()}?mode=ro", uri=True)
                try:
                    row = connection.execute("SELECT COUNT(*) FROM generations").fetchone()
                finally:
                    connection.close()
            except sqlite3.DatabaseError:
                continue
            return 0 if row is None else int(row[0])
    raise CatalogError("could not read stable Wirtelprimpf catalog snapshot")


def _snapshot_fingerprints(database: Path) -> dict[str, tuple[int, int, int, int, int]]:
    result: dict[str, tuple[int, int, int, int, int]] = {}
    for suffix in ("", "-wal"):
        path = database if not suffix else Path(f"{database}{suffix}")
        try:
            path_stat = path.stat(follow_symlinks=False)
        except FileNotFoundError:
            if not suffix:
                raise CatalogError("Wirtelprimpf catalog database disappeared")
            continue
        if not stat.S_ISREG(path_stat.st_mode):
            raise CatalogError("Wirtelprimpf catalog snapshot source is not regular")
        result[suffix] = (
            path_stat.st_dev,
            path_stat.st_ino,
            path_stat.st_size,
            path_stat.st_mtime_ns,
            path_stat.st_ctime_ns,
        )
    return result


def _record_values(record: CatalogRecord) -> tuple[object, ...]:
    return (
        record.generation_id,
        record.request_id,
        record.created_at_utc.isoformat(),
        record.operation,
        record.cat_identity,
        record.story_volume,
        str(record.metadata_path),
        None if record.image_path is None else str(record.image_path),
        None if record.story_part_path is None else str(record.story_part_path),
        None if record.full_story_path is None else str(record.full_story_path),
        record.full_story_sha256,
        record.full_story_bytes,
        record.image_sha256,
        record.image_bytes,
        int(record.manifest_confirmed),
        record.source,
        int(record.valid),
        record.invalid_reason,
        record.story_sha256,
        record.story_bytes,
        record.image_url,
        record.image_mime_type,
        record.release_tag,
        record.archive_repository,
        record.asset_name,
        record.original_sha256,
        record.original_bytes,
    )


def _record_from_row(row: sqlite3.Row) -> CatalogRecord:
    return CatalogRecord(
        generation_id=row["generation_id"],
        request_id=row["request_id"],
        created_at_utc=datetime.fromisoformat(row["created_at_utc"]),
        operation=cast(CatalogOperation, row["operation"]),
        cat_identity=row["cat_identity"],
        story_volume=row["story_volume"],
        metadata_path=Path(row["metadata_path"]),
        image_path=None if row["image_path"] is None else Path(row["image_path"]),
        story_part_path=None if row["story_part_path"] is None else Path(row["story_part_path"]),
        full_story_path=None if row["full_story_path"] is None else Path(row["full_story_path"]),
        full_story_sha256=row["full_story_sha256"],
        full_story_bytes=row["full_story_bytes"],
        image_sha256=row["image_sha256"],
        image_bytes=row["image_bytes"],
        manifest_confirmed=bool(row["manifest_confirmed"]),
        source=cast(CatalogSource, row["source"]),
        valid=bool(row["valid"]),
        invalid_reason=row["invalid_reason"],
        story_sha256=row["story_sha256"],
        story_bytes=row["story_bytes"],
        image_url=row["image_url"],
        image_mime_type=row["image_mime_type"],
        release_tag=row["release_tag"],
        archive_repository=row["archive_repository"],
        asset_name=row["asset_name"],
        original_sha256=row["original_sha256"],
        original_bytes=row["original_bytes"],
    )


def _download_release_asset(url: str, max_bytes: int) -> tuple[bytes, str]:
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or not 1 <= max_bytes <= _MAX_ASSET_BYTES:
        raise CatalogValidationError("release asset size limit is invalid")
    handler = _SafeReleaseRedirect()
    opener = build_opener(handler)
    request = Request(url, headers={"Accept": "application/octet-stream", "User-Agent": "TeeBotus/1"})
    try:
        with opener.open(request, timeout=30) as response:
            final = urlsplit(response.geturl())
            if final.scheme != "https" or final.hostname not in {"github.com", "release-assets.githubusercontent.com"}:
                raise CatalogValidationError("release asset redirected outside GitHub")
            declared = response.headers.get("Content-Length")
            if declared is not None and int(declared) > max_bytes:
                raise CatalogValidationError("release asset exceeds manifest size")
            data = response.read(max_bytes + 1)
            content_type = response.headers.get_content_type()
    except CatalogValidationError:
        raise
    except (HTTPError, URLError, OSError, ValueError) as exc:
        raise CatalogValidationError("release asset download failed") from exc
    if len(data) > max_bytes:
        raise CatalogValidationError("release asset exceeds manifest size")
    return data, content_type


class _SafeReleaseRedirect(HTTPRedirectHandler):
    def __init__(self) -> None:
        super().__init__()
        self._count = 0

    def redirect_request(
        self,
        req: Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> Request | None:
        self._count += 1
        parsed = urlsplit(newurl)
        if (
            self._count > 3
            or parsed.scheme != "https"
            or parsed.username is not None
            or parsed.password is not None
            or parsed.hostname != "release-assets.githubusercontent.com"
        ):
            raise CatalogValidationError("release asset redirect is not allowed")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _validate_release_url(
    url: str,
    *,
    owner: str,
    repository: str,
    tag: str | None,
    asset_name: str | None,
) -> None:
    if tag is None or asset_name is None:
        raise CatalogValidationError("release asset identity is incomplete")
    parsed = urlsplit(url)
    expected_path = (
        f"/{quote(owner, safe='')}/{quote(repository, safe='')}/releases/download/"
        f"{quote(tag, safe='')}/{quote(asset_name, safe='')}"
    )
    if (
        parsed.scheme != "https"
        or parsed.hostname != "github.com"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port is not None
        or parsed.query
        or parsed.fragment
        or parsed.path != expected_path
    ):
        raise CatalogValidationError("release asset URL violates archive contract")


def _resolve_remote_path(relative: str, paths: frozenset[str]) -> str:
    candidates = (relative, f"Wirtelprimpf/{relative}")
    matches = [candidate for candidate in candidates if candidate in paths]
    if len(matches) != 1:
        raise CatalogValidationError("manifest story path is not uniquely tracked")
    return matches[0]


def _json_object(data: bytes, label: str) -> dict[str, object]:
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CatalogValidationError(f"{label} is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise CatalogValidationError(f"{label} must be an object")
    return payload


def _portable_path(value: object, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise CatalogValidationError(f"{label} is invalid")
    path = PurePosixPath(value)
    if path.is_absolute() or value != path.as_posix() or any(part in {"", ".", ".."} for part in path.parts):
        raise CatalogValidationError(f"{label} is unsafe")
    return value


def _string(value: object, label: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 1024 or any(ord(char) < 32 for char in value):
        raise CatalogValidationError(f"{label} is invalid")
    return value


def _sha256(value: object, label: str) -> str:
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise CatalogValidationError(f"{label} is invalid")
    return value


def _positive_int(value: object, label: str, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise CatalogValidationError(f"{label} is invalid")
    return value


def _asset_name(value: object) -> str:
    name = _string(value, "asset_name")
    if _SAFE_COMPONENT_RE.fullmatch(name) is None:
        raise CatalogValidationError("asset_name is unsafe")
    return name


def _release_tag(value: object, archive_index: int) -> str:
    tag = _string(value, "release_tag")
    match = _RELEASE_TAG_RE.fullmatch(tag)
    if match is None or int(match.group(1)) != archive_index or int(match.group(2)) < 1:
        raise CatalogValidationError("release_tag is invalid")
    return tag


def _local_timestamp(value: str) -> datetime:
    try:
        local = datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=ZoneInfo("Europe/Berlin"))
    except ValueError as exc:
        raise CatalogValidationError("media timestamp is invalid") from exc
    return local.astimezone(timezone.utc)


def _aware_utc(value: datetime, label: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{label} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _is_webp(data: bytes) -> bool:
    return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"


def _checked_directory(path: Path, label: str) -> Path:
    if not path.is_absolute() or ".." in path.parts:
        raise CatalogValidationError(f"{label} must be absolute and normalized")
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
    _prepare_private_directory(path.parent)
    if os.path.lexists(path) and (path.is_symlink() or not path.is_file()):
        raise CatalogError("catalog database must be a regular file")
    return path


def _prepare_private_directory(path: Path) -> None:
    _reject_symlink_chain(path)
    try:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not stat.S_ISDIR(path.stat(follow_symlinks=False).st_mode):
            raise OSError("not a directory")
        os.chmod(path, 0o700)
    except OSError as exc:
        raise CatalogError("could not prepare private catalog directory") from exc


def _atomic_private_bytes(path: Path, data: bytes) -> None:
    _prepare_private_directory(path.parent)
    if path.is_symlink():
        raise CatalogValidationError("cache target must not be a symlink")
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.part")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    finally:
        temporary.unlink(missing_ok=True)


def _verified_file_bytes(path: Path, root: Path, size: int, digest: str, label: str) -> bytes:
    _checked_directory(root, f"{label} root")
    try:
        path.relative_to(root)
        _reject_symlink_chain(path)
        path_stat = path.stat(follow_symlinks=False)
        if not stat.S_ISREG(path_stat.st_mode) or path_stat.st_size != size:
            raise CatalogValidationError(f"{label} hash or size mismatch")
        data = path.read_bytes()
    except (OSError, ValueError) as exc:
        raise CatalogValidationError(f"{label} is unavailable") from exc
    if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
        raise CatalogValidationError(f"{label} hash or size mismatch")
    return data


def _ensure_private_database_file(path: Path) -> None:
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    cloexec = getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(
            path,
            os.O_RDWR | os.O_CREAT | os.O_EXCL | nofollow | cloexec,
            0o600,
        )
    except FileExistsError:
        try:
            descriptor = os.open(path, os.O_RDWR | nofollow | cloexec)
        except OSError as exc:
            raise sqlite3.DatabaseError("catalog database is not regular") from exc
    except OSError as exc:
        raise sqlite3.DatabaseError("could not create private catalog database") from exc
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise sqlite3.DatabaseError("catalog database is not regular")
        os.fchmod(descriptor, 0o600)
    finally:
        os.close(descriptor)


def _secure_database_files(database: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        path = database if not suffix else Path(f"{database}{suffix}")
        if os.path.lexists(path):
            if path.is_symlink() or not path.is_file():
                raise CatalogError("catalog database sidecar is not regular")
            os.chmod(path, 0o600)


def _quarantine_database(database: Path) -> None:
    stamp = f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex}"
    for suffix in ("", "-wal", "-shm", "-journal"):
        source = database if not suffix else Path(f"{database}{suffix}")
        if not os.path.lexists(source):
            continue
        if source.is_symlink() or not source.is_file():
            raise CatalogError("unsafe catalog database cannot be quarantined")
        target = database.with_name(f"{database.name}.corrupt-{stamp}{suffix}")
        os.replace(source, target)
        os.chmod(target, 0o600)


def _reject_symlink_chain(path: Path) -> None:
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        if current.is_symlink():
            raise CatalogValidationError("catalog path contains a symlink")


def _story_title(data: bytes) -> str | None:
    try:
        text = data.decode("utf-8")
    except UnicodeError:
        return None
    match = _H1_RE.search(text)
    return None if match is None else match.group(1).strip()


def _roman_to_int(value: str) -> int:
    values = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}
    total = 0
    previous = 0
    for char in reversed(value):
        current = values.get(char)
        if current is None:
            raise CatalogValidationError("story volume numeral is invalid")
        total += -current if current < previous else current
        previous = max(previous, current)
    if total < 1 or total > 3999 or _int_to_roman(total) != value:
        raise CatalogValidationError("story volume numeral is non-canonical")
    return total


def _int_to_roman(value: int) -> str:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 3999:
        raise ValueError("Roman numeral value must be in range 1..3999")
    pairs = (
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
    )
    result: list[str] = []
    remainder = value
    for number, numeral in pairs:
        count, remainder = divmod(remainder, number)
        result.extend(numeral for _ in range(count))
    return "".join(result)
