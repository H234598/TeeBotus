from __future__ import annotations

import json
import math
import os
import re
import shutil
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

WIRTELPRIMPF_INSTANCE_NAME = "WirtelprimpfBot"
GENERATOR_REPO_NAME = "Wirtelprimpf-generator"
GENERATOR_REPO_URL = "https://github.com/H234598/Wirtelprimpf-generator"
HUB_URL = "https://wirtelprimpf.telacore.org/"
ARCHIVE_CAPACITY = 50
STORIES_PER_BOOK = 10

_ENV_PREFIX = "TEEBOTUS_WIRTELPRIMPF_"
_ENV_SUFFIX = "_WIRTELPRIMPFBOT"
_GIT_TIMEOUT_SECONDS = 5
_GIT_OUTPUT_LIMIT_BYTES = 8192
_COMMIT_RE = re.compile(r"[0-9a-f]{40}\Z")
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_ROTATION_PHASES = frozenset(
    {
        "ARCHIVE_FINALIZED",
        "NEXT_REPOSITORY_RESERVED",
        "REMOTE_CREATED",
        "LOCAL_CLONE_READY",
        "RELEASE_AND_PAGES_READY",
        "DNS_CREATED",
        "PAGES_DOMAIN_VERIFIED",
        "CATALOG_UPDATED",
        "ACTIVE_TARGET_SWITCHED",
        "ROTATION_COMPLETE",
    }
)


def _env_key(name: str) -> str:
    return f"{_ENV_PREFIX}{name}{_ENV_SUFFIX}"


@dataclass(frozen=True)
class WirtelprimpfConfig:
    enabled: bool = False
    generator_python: Path | None = None
    generator_script: Path | None = None
    generator_env_file: Path | None = None
    repo_path: Path | None = None
    platform_state_path: Path | None = None
    archive_root: Path | None = None
    repo_url: str = GENERATOR_REPO_URL
    website_url: str | None = HUB_URL
    timezone: str = "Europe/Berlin"
    max_per_hour: int = 6
    rate_window_seconds: int = 3600
    secret_agent_max_per_day: int = 1
    generator_concurrency: int = 1
    queue_capacity: int = 12
    generator_timeout_seconds: int = 1200
    worker_lease_seconds: int = 1800
    digest_catchup_hours: int = 36
    petting_probability: float = 0.05
    petting_cooldown_days: int = 7
    delete_after_seconds: int = 60
    delete_max_age_seconds: int = 172800
    max_photo_bytes: int = 9_500_000
    max_export_bytes: int = 45_000_000

    @classmethod
    def from_env(cls, instance_name: str, env: Mapping[str, str]) -> WirtelprimpfConfig:
        enabled = _parse_bool(env, "ENABLED", False)
        if not enabled:
            return cls()
        if instance_name != WIRTELPRIMPF_INSTANCE_NAME:
            raise ValueError("Wirtelprimpf is only supported for WirtelprimpfBot")

        repo_url = _generator_repo_url(env.get(_env_key("REPO_URL"), GENERATOR_REPO_URL))
        website_key = _env_key("WEBSITE_URL")
        website_url = HUB_URL if website_key not in env else _optional_https_url(env[website_key], "WEBSITE_URL")
        timezone = str(env.get(_env_key("TIMEZONE"), "Europe/Berlin")).strip()
        try:
            ZoneInfo(timezone)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError(f"{_env_key('TIMEZONE')} is not a known timezone") from exc

        generator_timeout_seconds = _parse_int(env, "GENERATOR_TIMEOUT_SECONDS", 1200, 60, 3600)
        worker_lease_seconds = _parse_int(env, "WORKER_LEASE_SECONDS", 1800, 1, None)
        if worker_lease_seconds <= generator_timeout_seconds + 60:
            raise ValueError(
                f"{_env_key('WORKER_LEASE_SECONDS')} must exceed GENERATOR_TIMEOUT_SECONDS by more than 60 seconds"
            )

        return cls(
            enabled=enabled,
            generator_python=_optional_path(env.get(_env_key("GENERATOR_PYTHON"))),
            generator_script=_optional_path(env.get(_env_key("GENERATOR_SCRIPT"))),
            generator_env_file=_optional_path(env.get(_env_key("GENERATOR_ENV_FILE"))),
            repo_path=_optional_path(env.get(_env_key("REPO_PATH"))),
            platform_state_path=_optional_path(env.get(_env_key("PLATFORM_STATE"))),
            archive_root=_optional_path(env.get(_env_key("ARCHIVE_ROOT"))),
            repo_url=repo_url,
            website_url=website_url,
            timezone=timezone,
            max_per_hour=_parse_int(env, "MAX_PER_HOUR", 6, 1, 24),
            rate_window_seconds=_parse_int(env, "RATE_WINDOW_SECONDS", 3600, 60, 86400),
            secret_agent_max_per_day=_parse_int(env, "SECRET_AGENT_MAX_PER_DAY", 1, 1, 1),
            generator_concurrency=_parse_int(env, "GENERATOR_CONCURRENCY", 1, 1, 1),
            queue_capacity=_parse_int(env, "QUEUE_CAPACITY", 12, 1, 100),
            generator_timeout_seconds=generator_timeout_seconds,
            worker_lease_seconds=worker_lease_seconds,
            digest_catchup_hours=_parse_int(env, "DIGEST_CATCHUP_HOURS", 36, 1, 168),
            petting_probability=_parse_float(env, "PETTING_PROBABILITY", 0.05, 0.0, 1.0),
            petting_cooldown_days=_parse_int(env, "PETTING_COOLDOWN_DAYS", 7, 1, 365),
            delete_after_seconds=_parse_int(env, "DELETE_AFTER_SECONDS", 60, 60, 60),
            delete_max_age_seconds=_parse_int(env, "DELETE_MAX_AGE_SECONDS", 172800, 60, 172800),
            max_photo_bytes=_parse_int(env, "MAX_PHOTO_BYTES", 9_500_000, 100_000, 10_000_000),
            max_export_bytes=_parse_int(env, "MAX_EXPORT_BYTES", 45_000_000, 1_000_000, 50_000_000),
        )

    def validate_runtime_paths(self) -> Path | None:
        if not self.enabled:
            return None
        generator_python = _required_path(self.generator_python, "GENERATOR_PYTHON")
        generator_script = _required_path(self.generator_script, "GENERATOR_SCRIPT")
        generator_env_file = _required_path(self.generator_env_file, "GENERATOR_ENV_FILE")
        repo_path = _required_path(self.repo_path, "REPO_PATH")
        platform_state_path = _required_path(self.platform_state_path, "PLATFORM_STATE")
        archive_root = _required_path(self.archive_root, "ARCHIVE_ROOT")

        _validate_directory(repo_path, "REPO_PATH")
        if repo_path.name != GENERATOR_REPO_NAME:
            raise ValueError(f"{_env_key('REPO_PATH')} must point to {GENERATOR_REPO_NAME}")
        _validate_git_worktree(repo_path)

        _validate_regular_file(generator_python, "GENERATOR_PYTHON")
        if not os.access(generator_python, os.X_OK):
            raise ValueError(f"{_env_key('GENERATOR_PYTHON')} must be executable")
        _reject_group_or_other_write(generator_python, "GENERATOR_PYTHON")

        _validate_regular_file(generator_script, "GENERATOR_SCRIPT")
        _reject_group_or_other_write(generator_script, "GENERATOR_SCRIPT")
        try:
            generator_script.resolve(strict=True).relative_to(repo_path.resolve(strict=True))
        except (OSError, ValueError) as exc:
            raise ValueError(
                f"{_env_key('GENERATOR_SCRIPT')} must be inside {GENERATOR_REPO_NAME}"
            ) from exc

        _validate_regular_file(generator_env_file, "GENERATOR_ENV_FILE")
        env_mode = stat.S_IMODE(generator_env_file.stat(follow_symlinks=False).st_mode)
        if not env_mode & stat.S_IRUSR or env_mode & ~0o600:
            raise ValueError(f"{_env_key('GENERATOR_ENV_FILE')} permissions must be at most 0600")

        _validate_regular_file(platform_state_path, "PLATFORM_STATE")
        _reject_group_or_other_write(platform_state_path, "PLATFORM_STATE")
        _validate_directory(archive_root, "ARCHIVE_ROOT")
        return self.active_archive_path()

    def active_archive_path(self) -> Path:
        platform_state_path = _required_path(self.platform_state_path, "PLATFORM_STATE")
        archive_root = _required_path(self.archive_root, "ARCHIVE_ROOT")
        _validate_regular_file(platform_state_path, "PLATFORM_STATE")
        _validate_directory(archive_root, "ARCHIVE_ROOT")
        state = _read_json_object(platform_state_path, "platform state")
        expected_state_keys = {
            "active_archive_index",
            "completed_volumes",
            "current_volume",
            "rotation",
            "schema_version",
        }
        if set(state) != expected_state_keys or state.get("schema_version") != "1.0.0":
            raise ValueError("invalid Wirtelprimpf platform state")
        active_index = state.get("active_archive_index")
        completed = state.get("completed_volumes")
        current = state.get("current_volume")
        rotation = state.get("rotation")
        if (
            isinstance(active_index, bool)
            or not isinstance(active_index, int)
            or active_index < 1
            or isinstance(completed, bool)
            or not isinstance(completed, int)
            or completed < 0
            or isinstance(current, bool)
            or not isinstance(current, int)
            or current != completed + 1
        ):
            raise ValueError("invalid Wirtelprimpf platform state")
        if rotation is None:
            if active_index != ((current - 1) // ARCHIVE_CAPACITY) + 1:
                raise ValueError("invalid Wirtelprimpf platform state")
        elif not _valid_pending_rotation(
            rotation,
            active_index=active_index,
            completed=completed,
        ):
            raise ValueError("invalid Wirtelprimpf platform state")

        repository = f"Wirtelprimpf-{active_index:04d}"
        archive = archive_root / repository
        _validate_directory(archive, "ARCHIVE_ROOT")
        _validate_git_worktree(archive, "ARCHIVE_ROOT")
        manifest = _read_json_object(archive / "archive-manifest.json", "archive manifest")
        expected_manifest = {
            "archive_index": active_index,
            "book_end": (active_index * ARCHIVE_CAPACITY) // STORIES_PER_BOOK,
            "book_start": (((active_index - 1) * ARCHIVE_CAPACITY) // STORIES_PER_BOOK) + 1,
            "domain": f"wirtelprimpf-{active_index:04d}.telacore.org",
            "repository": repository,
            "schema_version": "1.0.0",
            "status": "active",
            "stories_per_book": STORIES_PER_BOOK,
            "story_end": active_index * ARCHIVE_CAPACITY,
            "story_start": ((active_index - 1) * ARCHIVE_CAPACITY) + 1,
            "volume_end": active_index * ARCHIVE_CAPACITY,
            "volume_start": ((active_index - 1) * ARCHIVE_CAPACITY) + 1,
        }
        if manifest != expected_manifest:
            raise ValueError("invalid Wirtelprimpf archive manifest")
        if _read_git_json_object(archive, "archive-manifest.json") != expected_manifest:
            raise ValueError("invalid Wirtelprimpf remote archive manifest")
        return archive


def _valid_pending_rotation(
    value: object,
    *,
    active_index: int,
    completed: int,
) -> bool:
    keys = {
        "manifest_sha256",
        "phase",
        "remote_id",
        "source_archive_index",
        "source_repository",
        "source_revision",
        "target_archive_index",
        "target_branch",
        "target_domain",
        "target_repository",
        "target_revision",
        "transaction_id",
        "triggering_volume",
    }
    if not isinstance(value, Mapping) or set(value) != keys:
        return False
    target_index = active_index + 1
    transaction_id = value.get("transaction_id")
    remote_id = value.get("remote_id")
    source_revision = value.get("source_revision")
    target_revision = value.get("target_revision")
    manifest_sha = value.get("manifest_sha256")
    return (
        isinstance(transaction_id, str)
        and 1 <= len(transaction_id) <= 128
        and value.get("source_archive_index") == active_index
        and value.get("target_archive_index") == target_index
        and value.get("source_repository") == f"Wirtelprimpf-{active_index:04d}"
        and value.get("target_repository") == f"Wirtelprimpf-{target_index:04d}"
        and value.get("target_domain") == f"wirtelprimpf-{target_index:04d}.telacore.org"
        and value.get("triggering_volume") == completed
        and completed > 0
        and completed % ARCHIVE_CAPACITY == 0
        and value.get("phase") in _ROTATION_PHASES
        and value.get("target_branch") == "main"
        and (
            remote_id is None
            or (
                not isinstance(remote_id, bool)
                and isinstance(remote_id, int)
                and remote_id > 0
            )
        )
        and (source_revision is None or _matches(_COMMIT_RE, source_revision))
        and (target_revision is None or _matches(_COMMIT_RE, target_revision))
        and (manifest_sha is None or _matches(_SHA256_RE, manifest_sha))
    )


def _matches(pattern: re.Pattern[str], value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _parse_bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    key = _env_key(name)
    if key not in env:
        return default
    value = str(env[key]).strip().casefold()
    if value in {"1", "true", "yes", "ja", "on"}:
        return True
    if value in {"0", "false", "no", "nein", "off"}:
        return False
    raise ValueError(f"{key} must be a boolean")


def _parse_int(
    env: Mapping[str, str],
    name: str,
    default: int,
    minimum: int,
    maximum: int | None,
) -> int:
    key = _env_key(name)
    raw = env.get(key, str(default))
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key} must be an integer") from exc
    if value < minimum or (maximum is not None and value > maximum):
        maximum_text = "unbounded" if maximum is None else str(maximum)
        raise ValueError(f"{key} must be in range {minimum}..{maximum_text}")
    return value


def _parse_float(
    env: Mapping[str, str],
    name: str,
    default: float,
    minimum: float,
    maximum: float,
) -> float:
    key = _env_key(name)
    raw = env.get(key, str(default))
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key} must be a number") from exc
    if not math.isfinite(value) or not minimum <= value <= maximum:
        raise ValueError(f"{key} must be in range {minimum}..{maximum}")
    return value


def _optional_path(value: str | None) -> Path | None:
    if value is None or not str(value).strip():
        return None
    return Path(str(value).strip())


def _required_path(value: Path | None, name: str) -> Path:
    if value is None:
        raise ValueError(f"{_env_key(name)} is required when the feature is enabled")
    if not value.is_absolute():
        raise ValueError(f"{_env_key(name)} must be absolute")
    return value


def _validate_regular_file(path: Path, name: str) -> None:
    _reject_symlink_components(path, name)
    try:
        file_stat = path.stat(follow_symlinks=False)
    except OSError as exc:
        raise ValueError(f"{_env_key(name)} must be an existing regular file") from exc
    if not stat.S_ISREG(file_stat.st_mode):
        raise ValueError(f"{_env_key(name)} must be an existing regular file")


def _validate_directory(path: Path, name: str) -> None:
    _reject_symlink_components(path, name)
    try:
        directory_stat = path.stat(follow_symlinks=False)
    except OSError as exc:
        raise ValueError(f"{_env_key(name)} must be an existing directory") from exc
    if not stat.S_ISDIR(directory_stat.st_mode):
        raise ValueError(f"{_env_key(name)} must be an existing directory")
    _reject_group_or_other_write(path, name)


def _validate_git_worktree(repo_path: Path, name: str = "REPO_PATH") -> None:
    error = f"{_env_key(name)} must be a Git worktree"
    _reject_symlink_components(repo_path / ".git", name)
    try:
        git_binary = shutil.which("git", path=os.defpath)
        if git_binary is None:
            raise OSError("git executable not found")
        resolved_repo = repo_path.resolve(strict=True)
        result = subprocess.run(
            [git_binary, "-C", str(resolved_repo), "rev-parse", "--show-toplevel"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            env={},
            shell=False,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(error) from exc
    if result.returncode != 0 or not result.stdout or len(result.stdout) > _GIT_OUTPUT_LIMIT_BYTES:
        raise ValueError(error)
    try:
        top_level = Path(result.stdout.decode("utf-8").rstrip("\r\n")).resolve(strict=True)
    except (OSError, UnicodeError) as exc:
        raise ValueError(error) from exc
    if top_level != resolved_repo:
        raise ValueError(error)


def _read_json_object(path: Path, label: str) -> dict[str, object]:
    _reject_symlink_components(path, label.upper().replace(" ", "_"))
    try:
        file_stat = path.stat(follow_symlinks=False)
        if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_size > 65_536:
            raise ValueError(f"invalid Wirtelprimpf {label}")
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid Wirtelprimpf {label}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"invalid Wirtelprimpf {label}")
    return payload


def _read_git_json_object(repo_path: Path, relative: str) -> dict[str, object]:
    try:
        git_binary = shutil.which("git", path=os.defpath)
        if git_binary is None:
            raise OSError("git executable not found")
        result = subprocess.run(
            [
                git_binary,
                "-C",
                str(repo_path),
                "show",
                f"refs/remotes/origin/main:{relative}",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            env={},
            shell=False,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("invalid Wirtelprimpf remote archive manifest") from exc
    if result.returncode != 0 or not result.stdout or len(result.stdout) > 65_536:
        raise ValueError("invalid Wirtelprimpf remote archive manifest")
    try:
        payload = json.loads(result.stdout.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid Wirtelprimpf remote archive manifest") from exc
    if not isinstance(payload, dict):
        raise ValueError("invalid Wirtelprimpf remote archive manifest")
    return payload


def _reject_symlink_components(path: Path, name: str) -> None:
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        if current.is_symlink():
            raise ValueError(f"{_env_key(name)} must not contain a symlink")


def _reject_group_or_other_write(path: Path, name: str) -> None:
    mode = stat.S_IMODE(path.stat(follow_symlinks=False).st_mode)
    if mode & 0o022:
        raise ValueError(f"{_env_key(name)} has untrusted permissions")


def _generator_repo_url(value: str) -> str:
    raw = str(value)
    _reject_unsafe_url_text(raw, "REPO_URL")
    normalized = raw.strip().rstrip("/")
    if normalized != GENERATOR_REPO_URL:
        raise ValueError(f"{_env_key('REPO_URL')} must be {GENERATOR_REPO_URL}")
    return GENERATOR_REPO_URL


def _optional_https_url(value: str, name: str) -> str | None:
    raw = str(value)
    if not raw.strip():
        return None
    _reject_unsafe_url_text(raw, name)
    normalized = raw.strip()
    parsed = urlsplit(normalized)
    try:
        _port = parsed.port
    except ValueError as exc:
        raise ValueError(f"{_env_key(name)} is not a valid HTTPS URL") from exc
    if (
        parsed.scheme.casefold() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError(f"{_env_key(name)} must be an HTTPS URL without credentials")
    return normalized


def _reject_unsafe_url_text(value: str, name: str) -> None:
    decoded = unquote(value)
    if any(ord(char) < 32 or ord(char) == 127 or char.isspace() for char in value + decoded):
        raise ValueError(f"{_env_key(name)} contains whitespace or control characters")
