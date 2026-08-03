from __future__ import annotations

import hashlib
import io
import json
import os
import re
import stat
import unicodedata
import zipfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Literal

from TeeBotus.features.wirtelprimpf.catalog import CatalogError, _int_to_roman
from TeeBotus.features.wirtelprimpf.models import (
    CatalogRecord,
    ExportArtifact,
    StoryVolume,
)


_STORY_VOLUME_ID_RE = re.compile(r"wp-story-v1:([1-9][0-9]{0,3})\Z")
_SAFE_COMPONENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".webp"})
_DEFAULT_MAX_EXPORT_BYTES = 45_000_000

ImageReader = Callable[..., bytes]
StoryReader = Callable[..., str]
StoryStatus = Literal["active", "completed"]


class StoryExportError(ValueError):
    """Raised when a story export cannot be built safely."""


class StoryExportTooLargeError(StoryExportError):
    """Raised when one contiguous story export exceeds its configured limit."""


@dataclass(frozen=True, slots=True)
class StoryPageEntry:
    volume: StoryVolume
    volume_id: str
    status: StoryStatus


@dataclass(frozen=True, slots=True)
class StoryPage:
    entries: tuple[StoryPageEntry, ...]
    page: int
    page_size: int
    total_pages: int
    has_previous: bool
    has_next: bool


def story_volume_id(volume: int) -> str:
    if isinstance(volume, bool) or not isinstance(volume, int) or not 1 <= volume <= 3999:
        raise StoryExportError("story volume must be between 1 and 3999")
    return f"wp-story-v1:{volume}"


def parse_story_volume_id(value: str) -> int:
    if not isinstance(value, str) or (match := _STORY_VOLUME_ID_RE.fullmatch(value)) is None:
        raise StoryExportError("story volume ID is invalid")
    volume = int(match.group(1))
    if volume > 3999:
        raise StoryExportError("story volume ID is outside the supported range")
    return volume


def story_volume_roman(volume: int) -> str:
    story_volume_id(volume)
    return _int_to_roman(volume)


def story_page(
    volumes: Sequence[StoryVolume],
    page: int,
    page_size: int = 8,
) -> StoryPage:
    if isinstance(page, bool) or not isinstance(page, int) or page < 0:
        raise StoryExportError("story page must be non-negative")
    if isinstance(page_size, bool) or not isinstance(page_size, int) or page_size < 1:
        raise StoryExportError("story page size must be positive")
    ordered = tuple(
        sorted(
            (item for item in volumes if item.volume <= 3999),
            key=lambda item: item.volume,
        )
    )
    if len({item.volume for item in ordered}) != len(ordered):
        raise StoryExportError("story volumes contain duplicates")
    total_pages = max(1, (len(ordered) + page_size - 1) // page_size)
    if page >= total_pages:
        raise StoryExportError("story page does not exist")
    start = page * page_size
    selected = ordered[start : start + page_size]
    active_volume = ordered[-1].volume if ordered else None
    entries = tuple(
        StoryPageEntry(
            volume=item,
            volume_id=story_volume_id(item.volume),
            status="active" if item.volume == active_volume else "completed",
        )
        for item in selected
    )
    return StoryPage(
        entries=entries,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
        has_previous=page > 0,
        has_next=page + 1 < total_pages,
    )


class StoryExportBuilder:
    def __init__(
        self,
        story_root: Path,
        image_reader: ImageReader,
        story_reader: StoryReader,
        *,
        max_export_bytes: int = _DEFAULT_MAX_EXPORT_BYTES,
    ) -> None:
        root = Path(story_root).expanduser().absolute()
        try:
            resolved = root.resolve(strict=True)
            root_stat = root.stat(follow_symlinks=False)
        except OSError as exc:
            raise StoryExportError("story root is unavailable") from exc
        if resolved != root or not stat.S_ISDIR(root_stat.st_mode):
            raise StoryExportError("story root must be a real directory")
        if not callable(image_reader):
            raise StoryExportError("image reader is unavailable")
        if not callable(story_reader):
            raise StoryExportError("story reader is unavailable")
        if (
            isinstance(max_export_bytes, bool)
            or not isinstance(max_export_bytes, int)
            or max_export_bytes < 1
        ):
            raise StoryExportError("export size limit must be positive")
        self.story_root = root
        self.image_reader = image_reader
        self.story_reader = story_reader
        self.max_export_bytes = max_export_bytes

    def markdown_export(self, volume: StoryVolume) -> ExportArtifact:
        checked = _checked_volume(volume)
        if checked.full_story_path is None:
            raise StoryExportError("canonical story file is unavailable")
        data = _read_story(checked.full_story_path, self.story_root, self.max_export_bytes)
        if (
            checked.full_story_sha256 is None
            or checked.full_story_bytes is None
            or len(data) != checked.full_story_bytes
            or hashlib.sha256(data).hexdigest() != checked.full_story_sha256
        ):
            raise StoryExportError("canonical story changed after catalog selection")
        return ExportArtifact(
            data=data,
            filename=_export_filename(checked, ".md"),
            content_type="text/markdown",
        )

    def zip_export(
        self,
        volume: StoryVolume,
        records: Sequence[CatalogRecord],
    ) -> ExportArtifact:
        checked = _checked_volume(volume)
        story = self.markdown_export(checked)
        selected = tuple(
            sorted(records, key=lambda item: (item.created_at_utc, item.generation_id))
        )
        generation_ids = [record.generation_id for record in selected]
        if len(set(generation_ids)) != len(generation_ids):
            raise StoryExportError("story export contains duplicate generations")
        images: list[tuple[str, CatalogRecord]] = []
        manifest_entries: list[dict[str, object]] = []
        aggregate_input_bytes = len(story.data)
        for index, record in enumerate(selected, start=1):
            if (
                not isinstance(record, CatalogRecord)
                or not record.valid
                or record.operation != "story"
                or record.story_volume != checked.volume
                or record.image_path is None
                or record.story_part_path is None
                or record.image_sha256 is None
                or record.image_bytes is None
                or record.story_sha256 is None
                or record.story_bytes is None
            ):
                raise StoryExportError("story export record is invalid")
            if _path_is_excluded(record.image_path) or _path_is_excluded(
                record.story_part_path
            ):
                raise StoryExportError("story export record resolves to excluded media")
            if (
                record.image_bytes > self.max_export_bytes
                or record.story_bytes > self.max_export_bytes
            ):
                raise StoryExportTooLargeError(
                    f"story export exceeds the {self.max_export_bytes} byte limit"
                )
            aggregate_input_bytes += record.image_bytes + record.story_bytes
            if aggregate_input_bytes > self.max_export_bytes:
                raise StoryExportTooLargeError(
                    f"story export exceeds the {self.max_export_bytes} byte limit"
                )
            suffix = record.image_path.suffix.casefold()
            if suffix not in _IMAGE_SUFFIXES:
                raise StoryExportError("story export image suffix is unsupported")
            archive_name = f"images/{index:04d}{suffix}"
            _checked_archive_name(archive_name)
            story_part = record.story_part_path.name
            if _SAFE_COMPONENT_RE.fullmatch(story_part) is None:
                raise StoryExportError("story part name is unsafe")
            try:
                story_text = self.story_reader(
                    record,
                    max_bytes=self.max_export_bytes,
                )
                story_data = story_text.encode("utf-8")
            except (CatalogError, OSError, UnicodeError, ValueError) as exc:
                raise StoryExportError("story part is unavailable") from exc
            if (
                len(story_data) != record.story_bytes
                or hashlib.sha256(story_data).hexdigest() != record.story_sha256
            ):
                raise StoryExportError("story part changed after catalog selection")
            images.append((archive_name, record))
            manifest_entries.append(
                {
                    "generation_id": record.generation_id,
                    "story_part": story_part,
                    "image": archive_name,
                    "image_sha256": record.image_sha256,
                }
            )

        manifest = json.dumps(
            {
                "schema_version": 1,
                "volume": checked.volume,
                "title": checked.title,
                "entries": manifest_entries,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8") + b"\n"
        reference_time = (
            selected[-1].created_at_utc
            if selected
            else datetime(1980, 1, 1, tzinfo=timezone.utc)
        )
        created_at = reference_time.astimezone(timezone.utc).isoformat()
        readme = (
            "# Wirtelprimpf-Storyexport\n\n"
            f"Bandtitel: {checked.title}\n"
            f"Erstellungszeit (UTC): {created_at}\n\n"
            "Story.md enthält die kanonische Geschichte. manifest.json ordnet Bilder zu.\n"
        ).encode("utf-8")
        if aggregate_input_bytes + len(manifest) + len(readme) > self.max_export_bytes:
            raise StoryExportTooLargeError(
                f"story export exceeds the {self.max_export_bytes} byte limit"
            )
        output = io.BytesIO()
        with zipfile.ZipFile(
            output,
            mode="w",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=9,
        ) as archive:
            _write_zip_entry(archive, "README.md", readme, reference_time)
            _check_zip_size(output, self.max_export_bytes)
            _write_zip_entry(archive, "Story.md", story.data, reference_time)
            _check_zip_size(output, self.max_export_bytes)
            _write_zip_entry(archive, "manifest.json", manifest, reference_time)
            _check_zip_size(output, self.max_export_bytes)
            for archive_name, record in images:
                try:
                    data = self.image_reader(
                        record,
                        max_bytes=self.max_export_bytes,
                    )
                except (CatalogError, OSError, ValueError) as exc:
                    raise StoryExportError("story export image is unavailable") from exc
                if (
                    len(data) != record.image_bytes
                    or hashlib.sha256(data).hexdigest() != record.image_sha256
                ):
                    raise StoryExportError(
                        "story export image changed after catalog selection"
                    )
                _write_zip_entry(archive, archive_name, data, record.created_at_utc)
                _check_zip_size(output, self.max_export_bytes)
        data = output.getvalue()
        if len(data) > self.max_export_bytes:
            raise StoryExportTooLargeError(
                f"story export exceeds the {self.max_export_bytes} byte limit"
            )
        return ExportArtifact(
            data=data,
            filename=_export_filename(checked, ".zip"),
            content_type="application/zip",
        )


def _checked_volume(volume: StoryVolume) -> StoryVolume:
    if not isinstance(volume, StoryVolume):
        raise StoryExportError("story volume is invalid")
    story_volume_id(volume.volume)
    if not isinstance(volume.title, str) or not volume.title.strip():
        raise StoryExportError("story title is invalid")
    return volume


def _path_is_excluded(path: Path) -> bool:
    folded_parts = tuple(part.casefold() for part in path.parts)
    return any(part in {"secret-agents", "working"} for part in folded_parts) or any(
        "prompt" in part or ".tmp" in part or ".corrupt" in part
        for part in folded_parts
    )


def _export_filename(volume: StoryVolume, suffix: str) -> str:
    roman = story_volume_roman(volume.volume)
    normalized = unicodedata.normalize("NFKD", volume.title).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", normalized.casefold()).strip("-") or "story"
    return f"Wirtelprimpf-Story-{roman}-{slug[:64]}{suffix}"


def _read_story(path: Path, root: Path, limit: int) -> bytes:
    candidate = Path(path).expanduser().absolute()
    try:
        resolved = candidate.resolve(strict=True)
        relative = resolved.relative_to(root)
        before = resolved.stat(follow_symlinks=False)
    except (OSError, ValueError) as exc:
        raise StoryExportError("canonical story escapes story root") from exc
    folded_parts = tuple(part.casefold() for part in relative.parts)
    if (
        resolved.suffix.casefold() != ".md"
        or any(part in {"secret-agents", "working"} for part in folded_parts)
        or any(
            "prompt" in part or ".tmp" in part or ".corrupt" in part
            for part in folded_parts
        )
    ):
        raise StoryExportError("canonical story resolves to excluded media")
    if not stat.S_ISREG(before.st_mode):
        raise StoryExportError("canonical story is not a regular file")
    if before.st_size > limit:
        raise StoryExportTooLargeError(
            f"canonical story exceeds the {limit} byte limit"
        )
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(resolved, flags)
        with os.fdopen(descriptor, "rb", closefd=True) as handle:
            opened = os.fstat(handle.fileno())
            if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
                raise StoryExportError("canonical story changed while opening")
            data = handle.read(limit + 1)
    except OSError as exc:
        raise StoryExportError("canonical story is unavailable") from exc
    if len(data) > limit:
        raise StoryExportTooLargeError(
            f"canonical story exceeds the {limit} byte limit"
        )
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise StoryExportError("canonical story is not UTF-8") from exc
    return data


def _checked_archive_name(value: str) -> None:
    path = PurePosixPath(value)
    if path.is_absolute() or not path.parts or any(part in {"", ".", ".."} for part in path.parts):
        raise StoryExportError("story export archive name escapes root")


def _check_zip_size(output: io.BytesIO, limit: int) -> None:
    if output.tell() > limit:
        raise StoryExportTooLargeError(
            f"story export exceeds the {limit} byte limit"
        )


def _write_zip_entry(
    archive: zipfile.ZipFile,
    name: str,
    data: bytes,
    created_at: datetime,
) -> None:
    _checked_archive_name(name)
    aware = created_at.astimezone(timezone.utc)
    year = min(2107, max(1980, aware.year))
    info = zipfile.ZipInfo(
        name,
        (year, aware.month, aware.day, aware.hour, aware.minute, aware.second // 2 * 2),
    )
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = 3
    info.external_attr = 0o600 << 16
    archive.writestr(info, data)
