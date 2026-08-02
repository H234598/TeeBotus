from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import stat
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping

try:
    import fcntl
except ImportError:  # pragma: no cover - fcntl is unavailable on non-POSIX platforms.
    fcntl = None  # type: ignore[assignment]

from TeeBotus.runtime.bibliothekar import (
    _coerce_bool,
    _is_allowed_library_source_path,
    _manifest_library_path,
    _manifest_relative_from_library_prefix,
    _manifest_sha256,
    _manifest_token,
)
from TeeBotus.runtime.source_quality import SourceQualityInput, SourceQualityPipeline, SourceQualityReport, SourceRoute


HARVEST_MANIFEST = "harvest_manifest.jsonl"
HARVEST_LOCK_FILENAME = ".harvest.lock"
HARVEST_DIRS = ("inbox", "quarantine", "accepted", "rejected")
PROMOTED_DIR = "books"

_HARVEST_LOCK_GUARD = threading.Lock()
_HARVEST_LOCKS: dict[str, threading.RLock] = {}


def _directory_identity(directory_fd: int) -> tuple[int, int]:
    descriptor_stat = os.fstat(directory_fd)
    if not stat.S_ISDIR(descriptor_stat.st_mode):
        raise OSError("SourceHarvester library_fd must reference a directory")
    return descriptor_stat.st_dev, descriptor_stat.st_ino


def _pinned_directory_path(directory_fd: int) -> Path:
    descriptor_identity = _directory_identity(directory_fd)
    path = Path("/proc/self/fd") / str(directory_fd)
    try:
        path_stat = path.stat()
    except OSError as exc:
        raise OSError("SourceHarvester requires /proc/self/fd for pinned storage") from exc
    if (path_stat.st_dev, path_stat.st_ino) != descriptor_identity:
        raise OSError("SourceHarvester pinned storage descriptor changed")
    return path


def _manifest_relative_path(library_root: Path, value: object, required_parent: str | None = None) -> Path | None:
    if not isinstance(value, str):
        return None
    text = value.strip().replace("\\", "/")
    if not text or "\0" in text or _looks_like_uri_destination(text):
        return None
    raw_path = Path(text)
    if any(part == ".." for part in raw_path.parts):
        return None
    root_absolute = library_root.absolute()
    candidates: list[Path] = []
    if raw_path.is_absolute():
        try:
            candidates.append(raw_path.relative_to(root_absolute))
        except ValueError:
            return None
    else:
        try:
            candidates.append(raw_path.relative_to(library_root))
        except ValueError:
            pass
        prefixed = _manifest_relative_from_library_prefix(raw_path, root_absolute)
        if prefixed is not None:
            candidates.append(prefixed)
        candidates.append(raw_path)
    for relative in dict.fromkeys(candidates):
        if relative.is_absolute() or any(part in {"", ".."} for part in relative.parts):
            continue
        if required_parent is not None and (not relative.parts or relative.parts[0] != required_parent):
            continue
        return relative
    return None


@dataclass(frozen=True)
class SourceHarvestResult:
    source_path: Path
    route: SourceRoute
    stored_path: Path | None
    sha256: str
    report: SourceQualityReport
    duplicate_of: Path | None = None

    @property
    def accepted_for_ingest(self) -> bool:
        return self.route == "accepted" and self.duplicate_of is None and self.stored_path is not None


@dataclass(frozen=True)
class SourcePromoteResult:
    staged_path: Path
    promoted_path: Path
    sha256: str
    copied: bool = True


class SourceHarvester:
    """Gate local source files before they can become Bibliothekar material."""

    def __init__(
        self,
        library_root: str | Path,
        *,
        quality_pipeline: SourceQualityPipeline | None = None,
        library_fd: int | None = None,
    ) -> None:
        self.library_root = Path(library_root)
        self._library_fd = library_fd
        self._library_identity = _directory_identity(library_fd) if library_fd is not None else None
        self._io_root = _pinned_directory_path(library_fd) if library_fd is not None else self.library_root
        self.quality_pipeline = quality_pipeline or SourceQualityPipeline()
        self.manifest_path = self._io_root / HARVEST_MANIFEST

    def prepare(self) -> None:
        if self._library_fd is None:
            _ensure_private_dir(self.library_root, label="library root")
        else:
            try:
                current_identity = _directory_identity(self._library_fd)
                logical_stat = self.library_root.stat()
            except OSError as exc:
                raise OSError("SourceHarvester storage path changed") from exc
            if current_identity != self._library_identity or (logical_stat.st_dev, logical_stat.st_ino) != current_identity:
                raise OSError("SourceHarvester storage path changed")
        _refuse_symlink_manifest_file(self.manifest_path)
        for dirname in HARVEST_DIRS:
            path = self._io_root / dirname
            _ensure_private_dir(path, label="harvest staging directory")

    def harvest_path(
        self,
        source_path: str | Path,
        *,
        metadata: Mapping[str, Any] | None = None,
        claims: Iterable[str] = (),
        evidence: Iterable[str] = (),
        copy: bool = True,
    ) -> SourceHarvestResult:
        self.prepare()
        source = self._io_path(Path(source_path))
        if source.is_symlink():
            raise ValueError("SourceHarvester refuses symlink sources")
        if not source.is_file():
            raise FileNotFoundError(source)

        sha256 = _file_sha256(source)
        source_input = SourceQualityInput(
            identifier=str(self._logical_path(source)),
            size_bytes=source.stat().st_size,
            suffix=source.suffix.strip(),
            metadata=dict(metadata or {}),
            claims=tuple(str(item) for item in claims),
            evidence=tuple(str(item) for item in evidence),
        )
        report = self.quality_pipeline.evaluate(source_input)
        with _harvest_library_lock(self._io_root):
            duplicate = self._existing_path_for_hash(sha256, route=report.route)
            if duplicate is not None:
                result = SourceHarvestResult(source, report.route, None, sha256, report, duplicate_of=duplicate)
                self._append_manifest(result)
                return self._logical_harvest_result(result)

            stored_path = self._stored_path(source, sha256, report.route)
            _refuse_symlink_destination_file(stored_path)
            stored_existed = stored_path.exists()
            source_stat = _copy_file_private(source, stored_path)
            stored_stat = _stat_regular_file(stored_path)
            result = SourceHarvestResult(source, report.route, stored_path, sha256, report)
            try:
                self._append_manifest(result)
            except Exception:
                if not stored_existed and stored_stat is not None:
                    _unlink_new_destination_if_same(stored_path, stored_stat)
                raise
            if not copy:
                _unlink_if_same_file(source, source_stat, expected_sha256=sha256)
            return self._logical_harvest_result(result)

    def promote_accepted(
        self,
        staged_path: str | Path,
        *,
        destination_dir: str = PROMOTED_DIR,
        copy: bool = True,
    ) -> SourcePromoteResult:
        self.prepare()
        staged = self._io_path(Path(staged_path))
        if staged.is_symlink():
            raise ValueError("SourceHarvester refuses symlink sources")
        if not staged.is_file():
            raise FileNotFoundError(staged)
        if self._library_fd is None:
            accepted_root = (self._io_root / "accepted").resolve()
            try:
                resolved_staged = staged.resolve(strict=True)
                resolved_staged.relative_to(accepted_root)
            except ValueError as exc:
                raise ValueError("Only files from the accepted harvest staging directory can be promoted") from exc
        else:
            try:
                staged.relative_to(self._io_root / "accepted")
            except ValueError as exc:
                raise ValueError("Only files from the accepted harvest staging directory can be promoted") from exc

        sha256 = _file_sha256(staged)
        target_dir = self._io_root / _safe_destination_dir(destination_dir)
        candidate_path = target_dir / staged.name
        if not _is_allowed_library_source_path(candidate_path, self._io_root):
            raise ValueError("destination_dir must resolve to an indexed Bibliothek source path")
        with _harvest_library_lock(self._io_root):
            if not self._manifest_accepts_hash(sha256, staged):
                raise ValueError("Accepted source is not marked accepted_for_ingest in the harvest manifest")
            self._ensure_private_target_dir(target_dir)
            promoted_path = _unique_destination(candidate_path, sha256=sha256)
            promoted_existed = promoted_path.exists()
            source_stat = _copy_file_private(staged, promoted_path)
            promoted_stat = _stat_regular_file(promoted_path)
            result = SourcePromoteResult(staged, promoted_path, sha256, copied=copy)
            try:
                self._append_promote_manifest(result)
            except Exception:
                if not promoted_existed and promoted_stat is not None:
                    _unlink_new_destination_if_same(promoted_path, promoted_stat)
                raise
            if not copy:
                _unlink_if_same_file(staged, source_stat, expected_sha256=sha256)
            return SourcePromoteResult(
                self._logical_path(result.staged_path),
                self._logical_path(result.promoted_path),
                result.sha256,
                copied=result.copied,
            )

    def _stored_path(self, source: Path, sha256: str, route: SourceRoute) -> Path:
        safe_name = _safe_filename(source.name)
        return self._io_root / _route_dir(route) / f"{sha256[:16]}-{safe_name}"

    def _existing_path_for_hash(self, sha256: str, *, route: SourceRoute) -> Path | None:
        for line in _read_manifest_lines_nofollow(self.manifest_path):
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict) or _manifest_sha256(row.get("sha256")) != sha256 or _manifest_token(row.get("route")) != route:
                continue
            if _manifest_token(row.get("event")) == "promoted":
                continue
            if route == "accepted" and not _coerce_bool(row.get("accepted_for_ingest")):
                continue
            stored = self._manifest_storage_path(row.get("stored_path"), _route_dir(route))
            if stored is None:
                continue
            if _file_matches_sha256(stored, sha256):
                return stored
        return None

    def _manifest_accepts_hash(self, sha256: str, staged_path: Path) -> bool:
        for line in _read_manifest_lines_nofollow(self.manifest_path):
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict):
                continue
            if _manifest_token(row.get("event")) == "promoted":
                continue
            stored = self._manifest_storage_path(row.get("stored_path"), "accepted")
            paths_match = stored == staged_path if self._library_fd is not None else _same_path(stored, staged_path)
            if _manifest_sha256(row.get("sha256")) != sha256 or stored is None or not paths_match:
                continue
            if _manifest_token(row.get("route")) == "accepted" and _coerce_bool(row.get("accepted_for_ingest")):
                return True
        return False

    def _append_manifest(self, result: SourceHarvestResult) -> None:
        row = {
            "created_at": datetime.now(UTC).isoformat(),
            "source_path": self._manifest_path_value(result.source_path),
            "stored_path": self._manifest_path_value(result.stored_path),
            "duplicate_of": self._manifest_path_value(result.duplicate_of),
            "sha256": result.sha256,
            "route": result.route,
            "accepted_for_ingest": result.accepted_for_ingest,
            "decision": {
                "status": result.report.decision.status,
                "reason": result.report.decision.reason,
                "requires_human_review": result.report.decision.requires_human_review,
                "confidence": result.report.decision.confidence,
            },
            "source": {
                "identifier": result.report.source.identifier,
                "suffix": result.report.source.suffix,
                "size_bytes": result.report.source.size_bytes,
                "metadata": dict(result.report.source.metadata or {}),
            },
            "issues": list(result.report.issues),
            "nli": [
                {
                    "stance": item.stance,
                    "confidence": item.confidence,
                    "model_name": item.model_name,
                    "reason": item.reason,
                }
                for item in result.report.nli_results
            ],
        }
        _append_manifest_row(self.manifest_path, row)

    def _append_promote_manifest(self, result: SourcePromoteResult) -> None:
        row = {
            "created_at": datetime.now(UTC).isoformat(),
            "event": "promoted",
            "source_path": self._manifest_path_value(result.staged_path),
            "stored_path": self._manifest_path_value(result.promoted_path),
            "sha256": result.sha256,
            "route": "promoted",
            "accepted_for_ingest": False,
            "copied": result.copied,
        }
        _append_manifest_row(self.manifest_path, row)

    def _io_path(self, path: Path) -> Path:
        if self._library_fd is None:
            return path
        try:
            relative = path.relative_to(self.library_root)
        except ValueError:
            return path
        return self._io_root / relative

    def _logical_path(self, path: Path) -> Path:
        if self._library_fd is None:
            return path
        try:
            relative = path.relative_to(self._io_root)
        except ValueError:
            return path
        return self.library_root / relative

    def _logical_harvest_result(self, result: SourceHarvestResult) -> SourceHarvestResult:
        return SourceHarvestResult(
            self._logical_path(result.source_path),
            result.route,
            self._logical_path(result.stored_path) if result.stored_path is not None else None,
            result.sha256,
            result.report,
            duplicate_of=self._logical_path(result.duplicate_of) if result.duplicate_of is not None else None,
        )

    def _manifest_path_value(self, path: Path | None) -> str:
        if path is None:
            return ""
        if self._library_fd is not None:
            try:
                return path.relative_to(self._io_root).as_posix()
            except ValueError:
                pass
        return str(path)

    def _manifest_storage_path(self, value: object, required_parent: str | None = None) -> Path | None:
        if self._library_fd is None:
            return _manifest_library_path(self.library_root, value, required_parent)
        relative = _manifest_relative_path(self.library_root, value, required_parent)
        return self._io_root / relative if relative is not None else None

    def _ensure_private_target_dir(self, target_dir: Path) -> None:
        if self._library_fd is None:
            _ensure_private_dir(target_dir, label="promote destination directory", root=self.library_root)
            return
        relative = target_dir.relative_to(self._io_root)
        cursor = self._io_root
        for part in relative.parts:
            cursor /= part
            _ensure_private_dir(cursor, label="promote destination directory")


def _route_dir(route: SourceRoute) -> str:
    if route == "accepted":
        return "accepted"
    if route == "rejected":
        return "rejected"
    return "quarantine"


@contextmanager
def _harvest_library_lock(library_root: Path) -> Iterator[None]:
    key = str(library_root.resolve(strict=False))
    with _HARVEST_LOCK_GUARD:
        process_lock = _HARVEST_LOCKS.setdefault(key, threading.RLock())
    with process_lock:
        fd = -1
        handle = None
        lock_path = library_root / HARVEST_LOCK_FILENAME
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(lock_path, flags, 0o600)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError(f"SourceHarvester refuses symlink lock file: {lock_path}") from exc
            raise
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError(f"SourceHarvester requires regular lock file: {lock_path}")
            _chmod_private_fd(fd)
            handle = os.fdopen(fd, "r+b")
            fd = -1
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            if handle is not None:
                if fcntl is not None:
                    try:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
                handle.close()
            _close_fd_if_open(fd)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    fd = _open_existing_file_nofollow(path)
    try:
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    finally:
        _close_fd_if_open(fd)
    return digest.hexdigest()


def _safe_filename(value: str) -> str:
    raw = str(value or "").strip()
    suffix = Path(raw).suffix
    stem = raw[: -len(suffix)] if suffix else raw
    safe_stem = "".join(char if char.isalnum() or char in {".", "-", "_"} else "_" for char in stem)
    safe_suffix = "".join(char if char.isalnum() or char in {"."} else "_" for char in suffix)
    return f"{safe_stem.strip('._') or 'source'}{safe_suffix}"


def _safe_destination_dir(value: str) -> str:
    raw = str(value or PROMOTED_DIR).strip()
    if Path(raw).is_absolute() or raw.startswith(("/", "\\")) or (len(raw) >= 2 and raw[1] == ":") or _looks_like_uri_destination(raw):
        raise ValueError("destination_dir must be a relative library subdirectory")
    text = raw.replace("\\", "/")
    parts = tuple(part for part in text.split("/") if part and part != ".")
    if not parts or any(part == ".." for part in parts):
        raise ValueError("destination_dir must be a relative library subdirectory")
    if any(not any(char.isalnum() for char in part) for part in parts):
        raise ValueError("destination_dir contains a path segment without a usable name")
    if parts[0].casefold() in set(HARVEST_DIRS):
        raise ValueError("destination_dir must not be a harvest staging directory")
    return "/".join(_safe_filename(part) for part in parts)


def _looks_like_uri_destination(value: str) -> bool:
    text = str(value or "").strip().casefold()
    scheme, separator, _rest = text.partition(":")
    if not separator:
        return False
    return bool(scheme) and scheme[0].isalpha() and all(char.isalnum() or char in {"+", "-", "."} for char in scheme)


def _unique_destination(candidate: Path, *, sha256: str) -> Path:
    _refuse_symlink_destination_file(candidate)
    if not candidate.exists():
        return candidate
    try:
        if candidate.is_file() and _file_sha256(candidate) == sha256:
            return candidate
    except OSError:
        pass
    stem = candidate.stem or "source"
    suffix = candidate.suffix
    for index in range(2, 10_000):
        versioned = candidate.with_name(f"{stem}-{index}{suffix}")
        _refuse_symlink_destination_file(versioned)
        if not versioned.exists():
            return versioned
    raise FileExistsError(candidate)


def _refuse_symlink_destination_file(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"SourceHarvester refuses symlink destination file: {path}")


def _refuse_symlink_manifest_file(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"SourceHarvester refuses symlink manifest file: {path}")


def _append_manifest_row(path: Path, row: Mapping[str, Any]) -> None:
    _refuse_symlink_manifest_file(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"SourceHarvester refuses symlink manifest file: {path}") from exc
        raise
    _chmod_private_fd(fd)
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def _read_manifest_lines_nofollow(path: Path) -> tuple[str, ...]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return ()
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"SourceHarvester refuses symlink manifest file: {path}") from exc
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"SourceHarvester requires regular manifest file: {path}")
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            fd = -1
            return tuple(handle.read().splitlines())
    finally:
        _close_fd_if_open(fd)


def _copy_file_private(source: Path, destination: Path) -> os.stat_result:
    src_fd = _open_existing_file_nofollow(source)
    dst_fd = -1
    try:
        source_stat = os.fstat(src_fd)
        dst_fd = _open_destination_file_nofollow(destination)
        _chmod_private_fd(dst_fd)
        with os.fdopen(src_fd, "rb") as source_handle:
            src_fd = -1
            with os.fdopen(dst_fd, "wb") as destination_handle:
                dst_fd = -1
                shutil.copyfileobj(source_handle, destination_handle, length=1024 * 1024)
        return source_stat
    finally:
        _close_fd_if_open(src_fd)
        _close_fd_if_open(dst_fd)


def _unlink_if_same_file(
    path: Path,
    expected_stat: os.stat_result,
    *,
    expected_sha256: str = "",
) -> None:
    try:
        current = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(current.st_mode) or current.st_dev != expected_stat.st_dev or current.st_ino != expected_stat.st_ino:
        raise ValueError(f"SourceHarvester source changed before unlink: {path}")
    if expected_sha256 and _file_sha256(path) != expected_sha256:
        raise ValueError(f"SourceHarvester source changed before unlink: {path}")
    path.unlink()


def _unlink_new_destination_if_same(path: Path, expected_stat: os.stat_result) -> None:
    try:
        current = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        return
    if stat.S_ISREG(current.st_mode) and current.st_dev == expected_stat.st_dev and current.st_ino == expected_stat.st_ino:
        path.unlink()


def _stat_regular_file(path: Path) -> os.stat_result | None:
    try:
        current = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(current.st_mode):
        return None
    return current


def _open_existing_file_nofollow(path: Path) -> int:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError("SourceHarvester refuses symlink sources") from exc
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"SourceHarvester requires regular file: {path}")
        return fd
    except Exception:
        _close_fd_if_open(fd)
        raise


def _open_destination_file_nofollow(path: Path) -> int:
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    try:
        return os.open(path, flags, 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"SourceHarvester refuses symlink destination file: {path}") from exc
        raise


def _close_fd_if_open(fd: int) -> None:
    if fd < 0:
        return
    try:
        os.close(fd)
    except OSError:
        return


def _same_path(left: object, right: Path) -> bool:
    left_text = str(left or "")
    if not left_text:
        return False
    if left_text == str(right):
        return True
    try:
        return Path(left_text).resolve(strict=False) == right.resolve(strict=False)
    except OSError:
        return False


def _file_matches_sha256(path: Path, sha256: str) -> bool:
    expected = str(sha256 or "").strip().casefold()
    if not expected:
        return False
    try:
        return path.is_file() and not path.is_symlink() and _file_sha256(path).casefold() == expected
    except OSError:
        return False


def _ensure_private_dir(path: Path, *, label: str, root: Path | None = None) -> None:
    if root is not None:
        try:
            relative_path = path.relative_to(root)
        except ValueError as exc:
            raise ValueError(f"SourceHarvester requires {label} under library root: {path}") from exc
        _ensure_private_dir(root, label="library root")
        cursor = root
        for part in relative_path.parts:
            if not part or part == ".":
                continue
            cursor /= part
            _ensure_private_dir(cursor, label=label)
        return
    if path.is_symlink():
        raise ValueError(f"SourceHarvester refuses symlink {label}: {path}")
    path.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError(f"SourceHarvester refuses symlink {label}: {path}")
    if not path.is_dir():
        raise ValueError(f"SourceHarvester requires directory {label}: {path}")
    _chmod_private_dir(path, label=label)


def _chmod_private_dir(path: Path, *, label: str) -> None:
    fd = -1
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"SourceHarvester refuses symlink {label}: {path}") from exc
        if exc.errno == errno.ENOTDIR and path.is_symlink():
            raise ValueError(f"SourceHarvester refuses symlink {label}: {path}") from exc
        if exc.errno == errno.ENOTDIR:
            raise ValueError(f"SourceHarvester requires directory {label}: {path}") from exc
        return
    try:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise ValueError(f"SourceHarvester requires directory {label}: {path}")
        os.fchmod(fd, 0o700)
    except OSError:
        return
    finally:
        _close_fd_if_open(fd)


def _chmod_private_fd(fd: int) -> None:
    try:
        os.fchmod(fd, 0o600)
    except OSError:
        return


__all__ = [
    "HARVEST_DIRS",
    "HARVEST_LOCK_FILENAME",
    "HARVEST_MANIFEST",
    "PROMOTED_DIR",
    "SourceHarvestResult",
    "SourceHarvester",
    "SourcePromoteResult",
]
