from __future__ import annotations

import hashlib
import os
import re
import stat
import tempfile
import warnings
from dataclasses import dataclass
from datetime import date, datetime
from io import BytesIO
from pathlib import Path
from typing import Any, Sequence

from TeeBotus.adapters.telegram import split_telegram_message
from TeeBotus.features.wirtelprimpf.config import WirtelprimpfConfig
from TeeBotus.features.wirtelprimpf.models import CatalogRecord, GeneratorArtifact, GeneratorResult
from TeeBotus.runtime.actions import OutgoingAction, SendAttachment, SendPhoto, SendText


_FORMAT_BY_SUFFIX = {
    ".jpeg": "JPEG",
    ".jpg": "JPEG",
    ".png": "PNG",
    ".webp": "WEBP",
}
_MIME_BY_FORMAT = {
    "JPEG": "image/jpeg",
    "PNG": "image/png",
    "WEBP": "image/webp",
}
_SUFFIX_BY_FORMAT = {
    "JPEG": ".jpg",
    "PNG": ".png",
    "WEBP": ".webp",
}
_MAX_IMAGE_PIXELS = 40_000_000
_MAX_SOURCE_BYTES = 50_000_000
_MAX_STORY_PART_BYTES = 16 * 1_048_576
_MAX_TELEGRAM_DIMENSION_SUM = 10_000
_MAX_TELEGRAM_ASPECT_RATIO = 20.0
_PUBLISH_WARNING = (
    "Miau. Das Bild ist da; die Veröffentlichung im Repository wird später erneut versucht."
)


@dataclass(frozen=True)
class PreparedPhoto:
    data: bytes
    filename: str
    content_type: str
    as_document: bool
    caption: str = ""
    cleanup_path: Path | None = None

    def cleanup(self) -> None:
        path = self.cleanup_path
        if path is None:
            return
        parent = path.parent
        try:
            path.unlink(missing_ok=True)
        finally:
            try:
                parent.rmdir()
            except OSError:
                pass


def build_digest_markdown(
    records: Sequence[CatalogRecord],
    local_date: date,
    *,
    timezone_name: str = "Europe/Berlin",
    story_parts: Sequence[str] | None = None,
) -> bytes:
    if not isinstance(local_date, date) or isinstance(local_date, datetime):
        raise ValueError("digest local_date must be a date")
    if not isinstance(timezone_name, str) or not timezone_name:
        raise ValueError("digest timezone must be non-empty")
    selected: dict[str, CatalogRecord] = {}
    for record in sorted(records, key=lambda item: (item.created_at_utc, item.generation_id)):
        if not isinstance(record, CatalogRecord) or record.operation != "story" or not record.valid:
            continue
        selected.setdefault(record.generation_id, record)
    if story_parts is None:
        parts = [_read_digest_story_part(record) for record in selected.values()]
    else:
        if len(story_parts) != len(selected) or any(not isinstance(part, str) for part in story_parts):
            raise ValueError("digest story parts do not match records")
        parts = list(story_parts)
    header = (
        f"# Wirtelprimpf-Story {local_date.isoformat()}\n\n"
        f"Datum: {local_date.isoformat()}\n\n"
        f"Zeitzone: {timezone_name}\n"
    )
    body = "\n\n".join(part.strip() for part in parts if part.strip())
    suffix = f"\n\n{body}" if body else ""
    return f"{header}{suffix}\n".encode("utf-8")


def _read_digest_story_part(record: CatalogRecord) -> str:
    if record.story_part_path is None:
        raise ValueError("digest story record has no story part")
    path = record.story_part_path.absolute()
    try:
        file_stat = path.lstat()
        if (
            stat.S_ISLNK(file_stat.st_mode)
            or not stat.S_ISREG(file_stat.st_mode)
            or file_stat.st_nlink != 1
            or file_stat.st_size > _MAX_STORY_PART_BYTES
            or path.resolve(strict=True) != path
        ):
            raise ValueError("digest story part is unsafe")
        descriptor = _open_unchanged_regular_file(path, file_stat)
        with os.fdopen(descriptor, "rb", closefd=True) as handle:
            data = handle.read(_MAX_STORY_PART_BYTES + 1)
    except OSError as exc:
        raise ValueError("digest story part is unavailable") from exc
    if len(data) > _MAX_STORY_PART_BYTES:
        raise ValueError("digest story part is too large")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("digest story part is not UTF-8") from exc


def prepare_photo_delivery(
    path: Path,
    *,
    max_bytes: int,
    expected_bytes: int | None = None,
    expected_sha256: str | None = None,
) -> PreparedPhoto:
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1:
        raise ValueError("photo delivery max_bytes must be a positive integer")
    if expected_bytes is not None and (
        isinstance(expected_bytes, bool)
        or not isinstance(expected_bytes, int)
        or expected_bytes < 0
    ):
        raise ValueError("photo delivery expected_bytes must be non-negative or null")
    if expected_sha256 is not None and re.fullmatch(r"[0-9a-f]{64}", expected_sha256) is None:
        raise ValueError("photo delivery expected_sha256 must be lowercase SHA-256 or null")
    source = Path(path).expanduser().absolute()
    try:
        source_stat = source.lstat()
    except OSError as exc:
        raise ValueError("photo delivery source is unavailable") from exc
    if stat.S_ISLNK(source_stat.st_mode) or not stat.S_ISREG(source_stat.st_mode):
        raise ValueError("photo delivery source must be a regular non-symlink file")
    try:
        if source.resolve(strict=True) != source:
            raise ValueError("photo delivery source path must not traverse symlinks")
    except OSError as exc:
        raise ValueError("photo delivery source is unavailable") from exc
    if source_stat.st_size > _MAX_SOURCE_BYTES:
        raise ValueError("photo delivery source exceeds Telegram document limit")

    expected_format = _FORMAT_BY_SUFFIX.get(source.suffix.casefold())
    if expected_format is None:
        raise ValueError("photo delivery extension is unsupported")
    image_module, image_ops = _pillow()
    temp_dir = Path(tempfile.mkdtemp(prefix="wirtelprimpf-delivery-"))
    temp_dir.chmod(0o700)
    delivery_path = temp_dir / "delivery.png"
    try:
        descriptor = _open_unchanged_regular_file(source, source_stat)
        with os.fdopen(descriptor, "rb", closefd=True) as source_handle:
            source_data = source_handle.read(_MAX_SOURCE_BYTES + 1)
        if len(source_data) != source_stat.st_size:
            raise ValueError("photo delivery source changed while it was read")
        if expected_bytes is not None and len(source_data) != expected_bytes:
            raise ValueError("photo delivery source size changed")
        if (
            expected_sha256 is not None
            and hashlib.sha256(source_data).hexdigest() != expected_sha256
        ):
            raise ValueError("photo delivery source hash changed")
        with BytesIO(source_data) as source_handle:
            with warnings.catch_warnings():
                warnings.simplefilter("error", image_module.DecompressionBombWarning)
                with image_module.open(source_handle) as opened:
                    actual_format = str(opened.format or "").upper()
                    if actual_format != expected_format:
                        raise ValueError("photo delivery extension does not match actual image format")
                    if int(getattr(opened, "n_frames", 1)) != 1:
                        raise ValueError("animated images are not valid Telegram photos")
                    width, height = opened.size
                    _validate_dimensions(width, height)
                    opened.load()
                    image = image_ops.exif_transpose(opened).copy()

        if image.width + image.height > _MAX_TELEGRAM_DIMENSION_SUM:
            scale = _MAX_TELEGRAM_DIMENSION_SUM / (image.width + image.height)
            image = image.resize(
                (max(1, int(image.width * scale)), max(1, int(image.height * scale))),
                image_module.Resampling.LANCZOS,
            )

        candidates: list[tuple[bytes, str]] = []
        original_copy = _encode_image(image, delivery_path, expected_format)
        candidates.append((original_copy, expected_format))
        if len(original_copy) > max_bytes and expected_format != "JPEG":
            rgb = _rgb_image(image, image_module)
            for quality in (90, 80, 70, 60, 50, 40):
                encoded = _encode_image(rgb, delivery_path, "JPEG", quality=quality)
                candidates.append((encoded, "JPEG"))
                if len(encoded) <= max_bytes:
                    break
        elif len(original_copy) > max_bytes:
            rgb = _rgb_image(image, image_module)
            for quality in (80, 70, 60, 50, 40):
                encoded = _encode_image(rgb, delivery_path, "JPEG", quality=quality)
                candidates.append((encoded, "JPEG"))
                if len(encoded) <= max_bytes:
                    break

        fitting = [candidate for candidate in candidates if len(candidate[0]) <= max_bytes]
        data, output_format = min(fitting or candidates, key=lambda candidate: len(candidate[0]))
        suffix = _SUFFIX_BY_FORMAT[output_format]
        final_path = temp_dir / f"delivery{suffix}"
        if final_path != delivery_path:
            delivery_path.replace(final_path)
            delivery_path = final_path
        delivery_path.write_bytes(data)
        delivery_path.chmod(0o600)
        safe_stem = _safe_filename_stem(source.stem)
        as_document = not fitting
        return PreparedPhoto(
            data=data,
            filename=f"{safe_stem}{suffix}",
            content_type=_MIME_BY_FORMAT[output_format],
            as_document=as_document,
            caption=(
                "Bildgrenze nicht sicher erreichbar; Versand als Dokument."
                if as_document
                else ""
            ),
            cleanup_path=delivery_path,
        )
    except Exception:
        try:
            delivery_path.unlink(missing_ok=True)
        finally:
            try:
                temp_dir.rmdir()
            except OSError:
                pass
        raise


def story_delivery_actions(
    chat_id: str,
    result: GeneratorResult,
    config: WirtelprimpfConfig,
) -> tuple[OutgoingAction, ...]:
    if not result.is_deliverable:
        return ()
    image_artifact = next(artifact for artifact in result.artifacts if artifact.kind == "image")
    _verify_artifact(image_artifact, max_bytes=config.max_export_bytes)
    prepared = prepare_photo_delivery(
        Path(image_artifact.local_path),
        max_bytes=config.max_photo_bytes,
        expected_bytes=image_artifact.bytes,
        expected_sha256=image_artifact.sha256,
    )
    try:
        caption = result.story_title.strip()
        if prepared.as_document:
            if len(prepared.data) > config.max_export_bytes:
                raise ValueError("prepared image exceeds Telegram document limit")
            photo_action: OutgoingAction = SendAttachment(
                chat_id,
                prepared.data,
                prepared.filename,
                prepared.content_type,
                caption=prepared.caption,
            )
        else:
            photo_action = SendPhoto(
                chat_id,
                prepared.data,
                prepared.filename,
                prepared.content_type,
                caption=caption,
            )
        actions: list[OutgoingAction] = [photo_action]
    finally:
        prepared.cleanup()

    story_artifact = next((artifact for artifact in result.artifacts if artifact.kind == "story"), None)
    if story_artifact is not None:
        story_data = _verify_artifact(story_artifact, max_bytes=config.max_export_bytes)
        story_text = story_data.decode("utf-8")
        chunks = split_telegram_message(story_text, chunk_size=3900)
        actions.extend(SendText(chat_id, chunk) for chunk in chunks)
        if len(chunks) > 2:
            actions.append(
                SendAttachment(
                    chat_id,
                    story_data,
                    _story_filename(result),
                    "text/markdown",
                    caption="Gesamte Story als Markdown.",
                )
            )
    if result.status == "succeeded_publish_pending":
        actions.append(SendText(chat_id, _PUBLISH_WARNING))
    return tuple(actions)


def _pillow() -> tuple[Any, Any]:
    try:
        from PIL import Image, ImageOps
    except ImportError as exc:  # pragma: no cover - exercised in installs without optional extra.
        raise RuntimeError("Wirtelprimpf photo delivery requires the 'wirtelprimpf' Pillow extra") from exc
    return Image, ImageOps


def _validate_dimensions(width: int, height: int) -> None:
    if width < 1 or height < 1 or width * height > _MAX_IMAGE_PIXELS:
        raise ValueError("photo delivery image dimensions are unsafe")
    ratio = max(width / height, height / width)
    if ratio > _MAX_TELEGRAM_ASPECT_RATIO:
        raise ValueError("photo delivery aspect ratio exceeds Telegram limit")


def _rgb_image(image: Any, image_module: Any) -> Any:
    if image.mode in {"RGBA", "LA"} or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        background = image_module.new("RGB", rgba.size, "white")
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return image.convert("RGB")


def _encode_image(image: Any, path: Path, output_format: str, *, quality: int = 85) -> bytes:
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o600)
    try:
        with os.fdopen(descriptor, "wb", closefd=True) as handle:
            if output_format == "JPEG":
                image.save(handle, format="JPEG", quality=quality, optimize=True, progressive=True)
            elif output_format == "PNG":
                image.save(handle, format="PNG", optimize=True)
            else:
                image.save(handle, format="WEBP", quality=90, method=6)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        try:
            os.close(descriptor)
        except OSError:
            pass
        raise
    path.chmod(0o600)
    return path.read_bytes()


def _verify_artifact(artifact: GeneratorArtifact, *, max_bytes: int | None) -> bytes:
    path = Path(artifact.local_path).expanduser().absolute()
    try:
        path_stat = path.lstat()
    except OSError as exc:
        raise ValueError(f"generator artifact is unavailable: {artifact.kind}") from exc
    if stat.S_ISLNK(path_stat.st_mode) or not stat.S_ISREG(path_stat.st_mode):
        raise ValueError(f"generator artifact is not a regular file: {artifact.kind}")
    if path_stat.st_size != artifact.bytes:
        raise ValueError(f"generator artifact size changed: {artifact.kind}")
    if max_bytes is not None and path_stat.st_size > max_bytes:
        raise ValueError(f"generator artifact exceeds delivery limit: {artifact.kind}")
    descriptor = _open_unchanged_regular_file(path, path_stat)
    with os.fdopen(descriptor, "rb", closefd=True) as handle:
        data = handle.read()
    if hashlib.sha256(data).hexdigest() != artifact.sha256:
        raise ValueError(f"generator artifact hash changed: {artifact.kind}")
    return data


def _open_unchanged_regular_file(path: Path, expected_stat: os.stat_result) -> int:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise ValueError("delivery source changed before it could be opened") from exc
    try:
        opened_stat = os.fstat(descriptor)
        if (
            not stat.S_ISREG(opened_stat.st_mode)
            or opened_stat.st_dev != expected_stat.st_dev
            or opened_stat.st_ino != expected_stat.st_ino
            or opened_stat.st_size != expected_stat.st_size
        ):
            raise ValueError("delivery source changed before it could be read")
        return descriptor
    except Exception:
        os.close(descriptor)
        raise


def _safe_filename_stem(value: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip(".-")
    return (safe or "wirtelprimpf-bild")[:80]


def _story_filename(result: GeneratorResult) -> str:
    volume = f"band-{result.story_volume}" if result.story_volume is not None else "story"
    title = _safe_filename_stem(result.story_title)
    return f"{volume}-{title}.md"
