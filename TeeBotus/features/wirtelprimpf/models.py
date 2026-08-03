from __future__ import annotations

import math
import re
from hashlib import sha256
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Literal, Mapping, TypeAlias, cast
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class WirtelprimpfStateError(ValueError):
    """Raised when encrypted Wirtelprimpf account state is not safe to migrate."""


class GeneratorModelError(ValueError):
    """Raised when generator contract data does not match schema version 1."""


GeneratorOperation: TypeAlias = Literal["story", "secret_agent"]
GeneratorStatus: TypeAlias = Literal[
    "succeeded",
    "succeeded_publish_pending",
    "failed_preflight",
    "failed_busy",
    "failed_generation",
    "failed_write",
    "failed_publish",
]
GeneratorPushStatus: TypeAlias = Literal["not_requested", "not_due", "pushed", "failed"]
GeneratorCat: TypeAlias = Literal["morticia", "gomez"]

GENERATOR_SCHEMA_VERSION = 1
GENERATOR_CATS = frozenset({"morticia", "gomez"})
GENERATOR_OPERATIONS = frozenset({"story", "secret_agent"})
GENERATOR_STATUSES = frozenset(
    {
        "succeeded",
        "succeeded_publish_pending",
        "failed_preflight",
        "failed_busy",
        "failed_generation",
        "failed_write",
        "failed_publish",
    }
)
GENERATOR_PUSH_STATUSES = frozenset({"not_requested", "not_due", "pushed", "failed"})
_GENERATOR_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_GENERATOR_COMMIT_RE = re.compile(r"(?:|[0-9a-f]{40})")


def _default_subscription() -> dict[str, Any]:
    return {
        "enabled": False,
        "local_time": "08:00",
        "last_completed_local_date": None,
        "paused_reason": None,
        "version": 1,
    }


def _default_story_quota() -> dict[str, Any]:
    return {"reservations": []}


def _default_secret_agent() -> dict[str, Any]:
    return {
        "active_reservation": None,
        "provider_starts": [],
        "last_provider_started_local_date": None,
        "last_provider_started_timezone": None,
        "last_provider_started_at_utc": None,
        "last_provider_started_reservation_id": None,
    }


def _default_petting() -> dict[str, Any]:
    return {"last_asked_at_utc": None}


@dataclass(frozen=True)
class WirtelprimpfAccountState:
    schema_version: int = 1
    timezone: str = "Europe/Berlin"
    subscription: dict[str, Any] = field(default_factory=_default_subscription)
    story_quota: dict[str, Any] = field(default_factory=_default_story_quota)
    secret_agent: dict[str, Any] = field(default_factory=_default_secret_agent)
    petting: dict[str, Any] = field(default_factory=_default_petting)
    pending_dialog: dict[str, Any] | None = None
    callback_tokens: dict[str, dict[str, Any]] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None = None) -> WirtelprimpfAccountState:
        if data is None:
            source: dict[str, Any] = {}
        elif isinstance(data, Mapping):
            source = deepcopy(dict(data))
        else:
            raise WirtelprimpfStateError("wirtelprimpf state must be an object")

        raw_schema = source.get("schema_version", 0)
        if isinstance(raw_schema, bool) or not isinstance(raw_schema, int) or raw_schema < 0:
            raise WirtelprimpfStateError("wirtelprimpf schema_version must be a non-negative integer")
        if raw_schema > 1:
            raise WirtelprimpfStateError(f"unsupported schema_version: {raw_schema}")

        timezone = source.get("timezone", "Europe/Berlin")
        if not isinstance(timezone, str) or not timezone.strip():
            raise WirtelprimpfStateError("wirtelprimpf timezone must be a non-empty string")
        try:
            ZoneInfo(timezone)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise WirtelprimpfStateError("wirtelprimpf timezone is unknown") from exc

        subscription = _merged_mapping(source, "subscription", _default_subscription())
        _validate_subscription(subscription)
        story_quota = _merged_mapping(source, "story_quota", _default_story_quota())
        reservations = story_quota.get("reservations")
        if not isinstance(reservations, list) or any(not isinstance(item, Mapping) for item in reservations):
            raise WirtelprimpfStateError("wirtelprimpf story_quota.reservations must be a list of objects")
        secret_agent = _merged_mapping(source, "secret_agent", _default_secret_agent())
        _validate_optional_mapping(secret_agent.get("active_reservation"), "secret_agent.active_reservation")
        starts = secret_agent.get("provider_starts")
        if not isinstance(starts, list) or any(not isinstance(item, Mapping) for item in starts):
            raise WirtelprimpfStateError(
                "wirtelprimpf secret_agent.provider_starts must be a list of objects"
            )
        _validate_optional_string(
            secret_agent.get("last_provider_started_local_date"),
            "secret_agent.last_provider_started_local_date",
        )
        for field_name in (
            "last_provider_started_timezone",
            "last_provider_started_at_utc",
            "last_provider_started_reservation_id",
        ):
            _validate_optional_string(
                secret_agent.get(field_name),
                f"secret_agent.{field_name}",
            )
        petting = _merged_mapping(source, "petting", _default_petting())
        _validate_optional_string(petting.get("last_asked_at_utc"), "petting.last_asked_at_utc")

        pending_dialog = source.get("pending_dialog")
        _validate_optional_mapping(pending_dialog, "pending_dialog")
        callback_tokens_raw = source.get("callback_tokens", {})
        if not isinstance(callback_tokens_raw, Mapping):
            raise WirtelprimpfStateError("wirtelprimpf callback_tokens must be an object")
        callback_tokens: dict[str, dict[str, Any]] = {}
        for token, token_state in callback_tokens_raw.items():
            if not isinstance(token, str) or not isinstance(token_state, Mapping):
                raise WirtelprimpfStateError("wirtelprimpf callback_tokens entries must be named objects")
            callback_tokens[token] = deepcopy(dict(token_state))

        known = {
            "schema_version",
            "timezone",
            "subscription",
            "story_quota",
            "secret_agent",
            "petting",
            "pending_dialog",
            "callback_tokens",
        }
        return cls(
            schema_version=1,
            timezone=timezone,
            subscription=subscription,
            story_quota=story_quota,
            secret_agent=secret_agent,
            petting=petting,
            pending_dialog=None if pending_dialog is None else deepcopy(dict(pending_dialog)),
            callback_tokens=callback_tokens,
            extra={key: deepcopy(value) for key, value in source.items() if key not in known},
        )

    def to_mapping(self) -> dict[str, Any]:
        result = deepcopy(self.extra)
        result.update(
            {
                "schema_version": 1,
                "timezone": self.timezone,
                "subscription": deepcopy(self.subscription),
                "story_quota": deepcopy(self.story_quota),
                "secret_agent": deepcopy(self.secret_agent),
                "petting": deepcopy(self.petting),
                "pending_dialog": deepcopy(self.pending_dialog),
                "callback_tokens": deepcopy(self.callback_tokens),
            }
        )
        return result


def _merged_mapping(source: Mapping[str, Any], name: str, defaults: dict[str, Any]) -> dict[str, Any]:
    raw = source.get(name)
    if raw is None:
        return deepcopy(defaults)
    if not isinstance(raw, Mapping):
        raise WirtelprimpfStateError(f"wirtelprimpf {name} must be an object")
    result = deepcopy(defaults)
    result.update(deepcopy(dict(raw)))
    return result


def _validate_subscription(subscription: Mapping[str, Any]) -> None:
    if not isinstance(subscription.get("enabled"), bool):
        raise WirtelprimpfStateError("wirtelprimpf subscription.enabled must be a boolean")
    local_time = subscription.get("local_time")
    if not isinstance(local_time, str) or not _valid_local_time(local_time):
        raise WirtelprimpfStateError("wirtelprimpf subscription.local_time must be HH:MM")
    _validate_optional_string(
        subscription.get("last_completed_local_date"),
        "subscription.last_completed_local_date",
    )
    _validate_optional_string(subscription.get("paused_reason"), "subscription.paused_reason")
    version = subscription.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise WirtelprimpfStateError("wirtelprimpf subscription.version must be a positive integer")


def _valid_local_time(value: str) -> bool:
    parts = value.split(":")
    if len(parts) != 2 or any(len(part) != 2 or not part.isdigit() for part in parts):
        return False
    hours, minutes = (int(part) for part in parts)
    return 0 <= hours <= 23 and 0 <= minutes <= 59


def _validate_optional_string(value: object, name: str) -> None:
    if value is not None and not isinstance(value, str):
        raise WirtelprimpfStateError(f"wirtelprimpf {name} must be a string or null")


def _validate_optional_mapping(value: object, name: str) -> None:
    if value is not None and not isinstance(value, Mapping):
        raise WirtelprimpfStateError(f"wirtelprimpf {name} must be an object or null")


def _generator_exact_fields(value: Mapping[str, object], fields: frozenset[str], label: str) -> None:
    unknown = sorted(set(value) - fields)
    if unknown:
        raise GeneratorModelError(f"unknown {label} fields: {', '.join(unknown)}")
    missing = sorted(fields - set(value))
    if missing:
        raise GeneratorModelError(f"missing {label} fields: {', '.join(missing)}")


def _generator_string(value: object, field_name: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value):
        requirement = "a string" if allow_empty else "a non-empty string"
        raise GeneratorModelError(f"{field_name} must be {requirement}")
    return value


def _generator_uuid(value: object, field_name: str) -> str:
    candidate = _generator_string(value, field_name)
    try:
        parsed = UUID(candidate)
    except ValueError as exc:
        raise GeneratorModelError(f"{field_name} must be a canonical UUID") from exc
    if str(parsed) != candidate:
        raise GeneratorModelError(f"{field_name} must be a canonical UUID")
    return candidate


def _generator_datetime(value: object, field_name: str) -> str:
    candidate = _generator_string(value, field_name)
    try:
        parsed = datetime.fromisoformat(candidate.replace("Z", "+00:00"))
    except ValueError as exc:
        raise GeneratorModelError(f"{field_name} must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise GeneratorModelError(f"{field_name} must include a UTC offset")
    return candidate


def _generator_string_tuple(value: object, field_name: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise GeneratorModelError(f"{field_name} must be an array of non-empty strings")
    if len(value) != len(set(value)):
        raise GeneratorModelError(f"{field_name} must not contain duplicates")
    return tuple(value)


def _generator_int_tuple(value: object, field_name: str) -> tuple[int, ...]:
    if not isinstance(value, list) or any(isinstance(item, bool) or not isinstance(item, int) for item in value):
        raise GeneratorModelError(f"{field_name} must be an array of integers")
    if len(value) != len(set(value)):
        raise GeneratorModelError(f"{field_name} must not contain duplicates")
    return tuple(value)


@dataclass(frozen=True, slots=True)
class GeneratorRequest:
    schema_version: int
    request_id: str
    operation: GeneratorOperation
    secret_agent_cat: GeneratorCat | None
    requested_at_utc: str
    publish: bool

    @classmethod
    def from_mapping(cls, value: Mapping[str, object]) -> GeneratorRequest:
        if not isinstance(value, Mapping):
            raise GeneratorModelError("generation request must be an object")
        _generator_exact_fields(
            value,
            frozenset(
                {
                    "schema_version",
                    "request_id",
                    "operation",
                    "secret_agent_cat",
                    "requested_at_utc",
                    "publish",
                }
            ),
            "request",
        )
        schema_version = value["schema_version"]
        if (
            isinstance(schema_version, bool)
            or not isinstance(schema_version, int)
            or schema_version != GENERATOR_SCHEMA_VERSION
        ):
            raise GeneratorModelError(f"unsupported schema_version: {schema_version!r}")
        raw_operation = value["operation"]
        if not isinstance(raw_operation, str) or raw_operation not in GENERATOR_OPERATIONS:
            raise GeneratorModelError(f"unsupported operation: {raw_operation!r}")
        operation = cast(GeneratorOperation, raw_operation)
        raw_cat = value["secret_agent_cat"]
        if raw_cat is not None and (not isinstance(raw_cat, str) or raw_cat not in GENERATOR_CATS):
            raise GeneratorModelError("secret_agent_cat must be morticia, gomez, or null")
        secret_agent_cat = cast(GeneratorCat | None, raw_cat)
        if operation == "story" and secret_agent_cat is not None:
            raise GeneratorModelError("secret_agent_cat must be null for story requests")
        if operation == "secret_agent" and secret_agent_cat is None:
            raise GeneratorModelError("secret_agent_cat is required for secret_agent requests")
        publish = value["publish"]
        if not isinstance(publish, bool):
            raise GeneratorModelError("publish must be a boolean")
        return cls(
            schema_version=schema_version,
            request_id=_generator_uuid(value["request_id"], "request_id"),
            operation=operation,
            secret_agent_cat=secret_agent_cat,
            requested_at_utc=_generator_datetime(value["requested_at_utc"], "requested_at_utc"),
            publish=publish,
        )

    def to_mapping(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "request_id": self.request_id,
            "operation": self.operation,
            "secret_agent_cat": self.secret_agent_cat,
            "requested_at_utc": self.requested_at_utc,
            "publish": self.publish,
        }


@dataclass(frozen=True, slots=True)
class GeneratorArtifact:
    kind: str
    local_path: str
    repo_path: str | None
    sha256: str
    bytes: int

    @classmethod
    def from_mapping(cls, value: Mapping[str, object]) -> GeneratorArtifact:
        if not isinstance(value, Mapping):
            raise GeneratorModelError("artifact must be an object")
        _generator_exact_fields(
            value,
            frozenset({"kind", "local_path", "repo_path", "sha256", "bytes"}),
            "artifact",
        )
        repo_path = value["repo_path"]
        if repo_path is not None:
            repo_path = _generator_string(repo_path, "artifact.repo_path")
        sha256 = _generator_string(value["sha256"], "artifact.sha256")
        if _GENERATOR_SHA256_RE.fullmatch(sha256) is None:
            raise GeneratorModelError("artifact.sha256 must be 64 lowercase hexadecimal characters")
        byte_count = value["bytes"]
        if isinstance(byte_count, bool) or not isinstance(byte_count, int) or byte_count < 0:
            raise GeneratorModelError("artifact.bytes must be a non-negative integer")
        return cls(
            kind=_generator_string(value["kind"], "artifact.kind"),
            local_path=_generator_string(value["local_path"], "artifact.local_path"),
            repo_path=repo_path,
            sha256=sha256,
            bytes=byte_count,
        )

    def to_mapping(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "local_path": self.local_path,
            "repo_path": self.repo_path,
            "sha256": self.sha256,
            "bytes": self.bytes,
        }


@dataclass(frozen=True, slots=True)
class GeneratorPublication:
    repository_updated: bool
    commit_sha: str
    push_status: GeneratorPushStatus

    @classmethod
    def from_mapping(cls, value: Mapping[str, object]) -> GeneratorPublication:
        if not isinstance(value, Mapping):
            raise GeneratorModelError("publication must be an object")
        _generator_exact_fields(
            value,
            frozenset({"repository_updated", "commit_sha", "push_status"}),
            "publication",
        )
        repository_updated = value["repository_updated"]
        if not isinstance(repository_updated, bool):
            raise GeneratorModelError("publication.repository_updated must be a boolean")
        commit_sha = _generator_string(value["commit_sha"], "publication.commit_sha", allow_empty=True)
        if _GENERATOR_COMMIT_RE.fullmatch(commit_sha) is None:
            raise GeneratorModelError("publication.commit_sha must be empty or 40 lowercase hexadecimal characters")
        raw_push_status = value["push_status"]
        if not isinstance(raw_push_status, str) or raw_push_status not in GENERATOR_PUSH_STATUSES:
            raise GeneratorModelError(f"unsupported publication.push_status: {raw_push_status!r}")
        return cls(
            repository_updated=repository_updated,
            commit_sha=commit_sha,
            push_status=cast(GeneratorPushStatus, raw_push_status),
        )

    def to_mapping(self) -> dict[str, object]:
        return {
            "repository_updated": self.repository_updated,
            "commit_sha": self.commit_sha,
            "push_status": self.push_status,
        }


@dataclass(frozen=True, slots=True)
class GeneratorResult:
    schema_version: int
    request_id: str
    generator_version: str
    status: GeneratorStatus
    provider_request_started: bool
    generation_id: str
    operation: GeneratorOperation
    cat_identity: GeneratorCat | None
    created_at_utc: str
    story_volume: int | None
    story_title: str
    artifacts: tuple[GeneratorArtifact, ...]
    publication: GeneratorPublication
    warnings: tuple[str, ...]

    @classmethod
    def from_mapping(cls, value: Mapping[str, object]) -> GeneratorResult:
        if not isinstance(value, Mapping):
            raise GeneratorModelError("generation result must be an object")
        _generator_exact_fields(
            value,
            frozenset(
                {
                    "schema_version",
                    "request_id",
                    "generator_version",
                    "status",
                    "provider_request_started",
                    "generation_id",
                    "operation",
                    "cat_identity",
                    "created_at_utc",
                    "story_volume",
                    "story_title",
                    "artifacts",
                    "publication",
                    "warnings",
                }
            ),
            "result",
        )
        schema_version = value["schema_version"]
        if (
            isinstance(schema_version, bool)
            or not isinstance(schema_version, int)
            or schema_version != GENERATOR_SCHEMA_VERSION
        ):
            raise GeneratorModelError(f"unsupported schema_version: {schema_version!r}")
        raw_status = value["status"]
        if not isinstance(raw_status, str) or raw_status not in GENERATOR_STATUSES:
            raise GeneratorModelError(f"unsupported result status: {raw_status!r}")
        provider_request_started = value["provider_request_started"]
        if not isinstance(provider_request_started, bool):
            raise GeneratorModelError("provider_request_started must be a boolean")
        raw_operation = value["operation"]
        if not isinstance(raw_operation, str) or raw_operation not in GENERATOR_OPERATIONS:
            raise GeneratorModelError(f"unsupported operation: {raw_operation!r}")
        operation = cast(GeneratorOperation, raw_operation)
        raw_cat = value["cat_identity"]
        if raw_cat is not None and (not isinstance(raw_cat, str) or raw_cat not in GENERATOR_CATS):
            raise GeneratorModelError("cat_identity must be morticia, gomez, or null")
        cat_identity = cast(GeneratorCat | None, raw_cat)
        if operation == "story" and cat_identity is not None:
            raise GeneratorModelError("cat_identity must be null for story results")
        if operation == "secret_agent" and cat_identity is None:
            raise GeneratorModelError("cat_identity is required for secret_agent results")
        story_volume = value["story_volume"]
        if story_volume is not None and (
            isinstance(story_volume, bool) or not isinstance(story_volume, int) or story_volume < 1
        ):
            raise GeneratorModelError("story_volume must be a positive integer or null")
        raw_artifacts = value["artifacts"]
        if not isinstance(raw_artifacts, list):
            raise GeneratorModelError("artifacts must be an array")
        raw_publication = value["publication"]
        if not isinstance(raw_publication, Mapping):
            raise GeneratorModelError("publication must be an object")
        raw_warnings = value["warnings"]
        if not isinstance(raw_warnings, list) or not all(isinstance(item, str) for item in raw_warnings):
            raise GeneratorModelError("warnings must be an array of strings")
        return cls(
            schema_version=schema_version,
            request_id=_generator_uuid(value["request_id"], "request_id"),
            generator_version=_generator_string(value["generator_version"], "generator_version"),
            status=cast(GeneratorStatus, raw_status),
            provider_request_started=provider_request_started,
            generation_id=_generator_string(value["generation_id"], "generation_id"),
            operation=operation,
            cat_identity=cat_identity,
            created_at_utc=_generator_datetime(value["created_at_utc"], "created_at_utc"),
            story_volume=story_volume,
            story_title=_generator_string(value["story_title"], "story_title", allow_empty=True),
            artifacts=tuple(GeneratorArtifact.from_mapping(item) for item in raw_artifacts),
            publication=GeneratorPublication.from_mapping(raw_publication),
            warnings=tuple(raw_warnings),
        )

    @property
    def is_deliverable(self) -> bool:
        return self.status in {"succeeded", "succeeded_publish_pending"} and any(
            artifact.kind == "image" for artifact in self.artifacts
        )

    def to_mapping(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "request_id": self.request_id,
            "generator_version": self.generator_version,
            "status": self.status,
            "provider_request_started": self.provider_request_started,
            "generation_id": self.generation_id,
            "operation": self.operation,
            "cat_identity": self.cat_identity,
            "created_at_utc": self.created_at_utc,
            "story_volume": self.story_volume,
            "story_title": self.story_title,
            "artifacts": [artifact.to_mapping() for artifact in self.artifacts],
            "publication": self.publication.to_mapping(),
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True, slots=True)
class GeneratorCapabilities:
    contract_schema_versions: tuple[int, ...]
    generator_version: str
    operations: tuple[str, ...]
    cats: tuple[str, ...]
    metadata_schema_versions: tuple[int, ...]
    modes: tuple[str, ...]

    @classmethod
    def from_mapping(cls, value: Mapping[str, object]) -> GeneratorCapabilities:
        if not isinstance(value, Mapping):
            raise GeneratorModelError("generator capabilities must be an object")
        _generator_exact_fields(
            value,
            frozenset(
                {
                    "contract_schema_versions",
                    "generator_version",
                    "operations",
                    "cats",
                    "metadata_schema_versions",
                    "modes",
                }
            ),
            "capabilities",
        )
        return cls(
            contract_schema_versions=_generator_int_tuple(
                value["contract_schema_versions"],
                "capabilities.contract_schema_versions",
            ),
            generator_version=_generator_string(value["generator_version"], "capabilities.generator_version"),
            operations=_generator_string_tuple(value["operations"], "capabilities.operations"),
            cats=_generator_string_tuple(value["cats"], "capabilities.cats"),
            metadata_schema_versions=_generator_int_tuple(
                value["metadata_schema_versions"],
                "capabilities.metadata_schema_versions",
            ),
            modes=_generator_string_tuple(value["modes"], "capabilities.modes"),
        )

    def to_mapping(self) -> dict[str, object]:
        return {
            "contract_schema_versions": list(self.contract_schema_versions),
            "generator_version": self.generator_version,
            "operations": list(self.operations),
            "cats": list(self.cats),
            "metadata_schema_versions": list(self.metadata_schema_versions),
            "modes": list(self.modes),
        }


CatalogOperation: TypeAlias = Literal["classic", "story", "secret_agent"]
CatalogSource: TypeAlias = Literal["manifest", "sidecar", "legacy"]


@dataclass(frozen=True, slots=True)
class CatalogIssue:
    path: Path
    reason: str


@dataclass(frozen=True, slots=True)
class CatalogRebuildResult:
    indexed: int
    invalid: int
    skipped: int
    issues: tuple[CatalogIssue, ...] = ()


@dataclass(frozen=True, slots=True)
class CatalogRecord:
    generation_id: str
    request_id: str
    created_at_utc: datetime
    operation: CatalogOperation
    cat_identity: str | None
    story_volume: int | None
    metadata_path: Path
    image_path: Path | None
    story_part_path: Path | None
    full_story_path: Path | None
    image_sha256: str | None
    image_bytes: int | None
    manifest_confirmed: bool
    source: CatalogSource
    valid: bool
    invalid_reason: str = ""
    story_sha256: str | None = None
    story_bytes: int | None = None
    image_url: str | None = None
    image_mime_type: str | None = None
    release_tag: str | None = None
    archive_repository: str | None = None
    asset_name: str | None = None
    original_sha256: str | None = None
    original_bytes: int | None = None
    full_story_sha256: str | None = None
    full_story_bytes: int | None = None



@dataclass(frozen=True, slots=True)
class StoryVolume:
    volume: int
    title: str
    full_story_path: Path | None
    artifact_count: int
    full_story_sha256: str | None = None
    full_story_bytes: int | None = None


@dataclass(frozen=True, slots=True)
class ExportArtifact:
    data: bytes
    filename: str
    content_type: str


@dataclass(frozen=True, slots=True)
class DigestJobKey:
    account_id: str
    local_date: date
    subscription_version: int

    def __post_init__(self) -> None:
        if not isinstance(self.account_id, str) or not self.account_id:
            raise WirtelprimpfJobModelError("digest account_id must be non-empty")
        if not isinstance(self.local_date, date) or isinstance(self.local_date, datetime):
            raise WirtelprimpfJobModelError("digest local_date must be a date")
        if (
            isinstance(self.subscription_version, bool)
            or not isinstance(self.subscription_version, int)
            or self.subscription_version < 1
        ):
            raise WirtelprimpfJobModelError("digest subscription_version must be positive")

    @property
    def job_id(self) -> str:
        material = (
            f"{self.account_id}\0{self.local_date.isoformat()}\0"
            f"{self.subscription_version}"
        ).encode("utf-8")
        return f"digest-{sha256(material).hexdigest()}"


class WirtelprimpfJobModelError(ValueError):
    """Raised when persisted Wirtelprimpf job data violates schema 1."""


class WirtelprimpfJobStateError(RuntimeError):
    """Raised when a job status transition is not allowed."""


JobStatus: TypeAlias = Literal[
    "admitting",
    "queued",
    "running",
    "retry_wait",
    "delivering",
    "completed",
    "failed",
    "cancelled",
]
JobAdmissionStatus: TypeAlias = Literal["admitted", "duplicate", "full"]
WorkerCycleStatus: TypeAlias = Literal["idle", "delivering", "completed", "retry_wait", "failed"]

JOB_STATUSES = frozenset(
    {
        "admitting",
        "queued",
        "running",
        "retry_wait",
        "delivering",
        "completed",
        "failed",
        "cancelled",
    }
)
JOB_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})
JOB_ACTIVE_STATUSES = JOB_STATUSES - JOB_TERMINAL_STATUSES
JOB_ALLOWED_TRANSITIONS: dict[JobStatus, frozenset[JobStatus]] = {
    "admitting": frozenset({"queued", "cancelled"}),
    "queued": frozenset({"running", "cancelled"}),
    "running": frozenset({"queued", "retry_wait", "delivering", "completed", "failed", "cancelled"}),
    "retry_wait": frozenset({"running", "cancelled"}),
    "delivering": frozenset({"queued", "retry_wait", "completed", "failed", "cancelled"}),
    "completed": frozenset(),
    "failed": frozenset(),
    "cancelled": frozenset(),
}
_JOB_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@+-]{0,255}")


def job_utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _job_exact_fields(value: Mapping[str, object], fields: frozenset[str], label: str) -> None:
    unknown = sorted(set(value) - fields)
    if unknown:
        raise WirtelprimpfJobModelError(f"unknown {label} fields: {', '.join(unknown)}")
    missing = sorted(fields - set(value))
    if missing:
        raise WirtelprimpfJobModelError(f"missing {label} fields: {', '.join(missing)}")


def _job_string(value: object, field_name: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value):
        requirement = "a string" if allow_empty else "a non-empty string"
        raise WirtelprimpfJobModelError(f"{field_name} must be {requirement}")
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in value):
        raise WirtelprimpfJobModelError(f"{field_name} contains control characters")
    return value


def _job_token(value: object, field_name: str) -> str:
    candidate = _job_string(value, field_name)
    if _JOB_TOKEN_RE.fullmatch(candidate) is None:
        raise WirtelprimpfJobModelError(f"{field_name} must be a plain safe token")
    return candidate


def _job_datetime(value: object, field_name: str, *, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    candidate = _job_string(value, field_name)
    try:
        parsed = datetime.fromisoformat(candidate.replace("Z", "+00:00"))
    except ValueError as exc:
        raise WirtelprimpfJobModelError(f"{field_name} must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise WirtelprimpfJobModelError(f"{field_name} must include a UTC offset")
    return candidate


def _job_json_value(value: object, field_name: str, *, depth: int = 0) -> Any:
    if depth > 32:
        raise WirtelprimpfJobModelError(f"{field_name} exceeds maximum nesting depth")
    if value is None or isinstance(value, (str, bool, int)):
        return deepcopy(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise WirtelprimpfJobModelError(f"{field_name} contains a non-finite number")
        return value
    if isinstance(value, list):
        return [_job_json_value(item, field_name, depth=depth + 1) for item in value]
    if isinstance(value, tuple):
        return [_job_json_value(item, field_name, depth=depth + 1) for item in value]
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise WirtelprimpfJobModelError(f"{field_name} keys must be strings")
            result[key] = _job_json_value(item, field_name, depth=depth + 1)
        return result
    raise WirtelprimpfJobModelError(f"{field_name} must contain JSON values, never binary data")


@dataclass(frozen=True, slots=True)
class DeleteMessageJob:
    job_id: str
    account_id: str
    route: dict[str, Any]
    message_id: str
    due_at_utc: str
    attempts: int
    last_error_class: str | None

    @classmethod
    def from_mapping(cls, value: Mapping[str, object]) -> DeleteMessageJob:
        if not isinstance(value, Mapping):
            raise WirtelprimpfJobModelError("delete message job must be an object")
        _job_exact_fields(
            value,
            frozenset(
                {
                    "job_id",
                    "account_id",
                    "route",
                    "message_id",
                    "due_at_utc",
                    "attempts",
                    "last_error_class",
                }
            ),
            "delete message job",
        )
        raw_route = value["route"]
        if not isinstance(raw_route, Mapping):
            raise WirtelprimpfJobModelError("delete message route must be an object")
        _job_exact_fields(
            raw_route,
            frozenset({"channel", "chat_id", "chat_type", "adapter_slot"}),
            "delete message route",
        )
        if raw_route["channel"] != "telegram" or raw_route["chat_type"] != "private":
            raise WirtelprimpfJobModelError("delete message route must be private Telegram")
        chat_id = _positive_decimal_id(raw_route["chat_id"], "delete message chat_id")
        adapter_slot = raw_route["adapter_slot"]
        if (
            isinstance(adapter_slot, bool)
            or not isinstance(adapter_slot, int)
            or adapter_slot < 0
        ):
            raise WirtelprimpfJobModelError(
                "delete message adapter_slot must be non-negative"
            )
        attempts = value["attempts"]
        if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 0:
            raise WirtelprimpfJobModelError(
                "delete message attempts must be non-negative"
            )
        last_error_class = value["last_error_class"]
        if last_error_class is not None:
            last_error_class = _job_token(
                last_error_class,
                "delete message last_error_class",
            )
        due_at_utc = _job_datetime(value["due_at_utc"], "delete message due_at_utc")
        assert due_at_utc is not None
        return cls(
            job_id=_job_token(value["job_id"], "delete message job_id"),
            account_id=_job_token(value["account_id"], "delete message account_id"),
            route={
                "channel": "telegram",
                "chat_id": chat_id,
                "chat_type": "private",
                "adapter_slot": adapter_slot,
            },
            message_id=_positive_decimal_id(
                value["message_id"],
                "delete message message_id",
            ),
            due_at_utc=due_at_utc,
            attempts=attempts,
            last_error_class=last_error_class,
        )

    def to_mapping(self) -> dict[str, object]:
        checked = DeleteMessageJob.from_mapping(
            {
                "job_id": self.job_id,
                "account_id": self.account_id,
                "route": self.route,
                "message_id": self.message_id,
                "due_at_utc": self.due_at_utc,
                "attempts": self.attempts,
                "last_error_class": self.last_error_class,
            }
        )
        return {
            "job_id": checked.job_id,
            "account_id": checked.account_id,
            "route": deepcopy(checked.route),
            "message_id": checked.message_id,
            "due_at_utc": checked.due_at_utc,
            "attempts": checked.attempts,
            "last_error_class": checked.last_error_class,
        }


def _positive_decimal_id(value: object, field_name: str) -> str:
    candidate = _job_string(value, field_name)
    if not candidate.isdecimal() or int(candidate) < 1:
        raise WirtelprimpfJobModelError(f"{field_name} must be a positive decimal ID")
    return candidate


@dataclass(frozen=True, slots=True)
class JobStatusEvent:
    status: JobStatus
    at_utc: str
    reason: str = ""

    @classmethod
    def from_mapping(cls, value: Mapping[str, object]) -> JobStatusEvent:
        if not isinstance(value, Mapping):
            raise WirtelprimpfJobModelError("job history event must be an object")
        _job_exact_fields(value, frozenset({"status", "at_utc", "reason"}), "job history event")
        raw_status = value["status"]
        if not isinstance(raw_status, str) or raw_status not in JOB_STATUSES:
            raise WirtelprimpfJobModelError(f"unsupported job status: {raw_status!r}")
        at_utc = _job_datetime(value["at_utc"], "job history event at_utc")
        assert at_utc is not None
        return cls(
            status=cast(JobStatus, raw_status),
            at_utc=at_utc,
            reason=_job_string(value["reason"], "job history event reason", allow_empty=True),
        )

    def to_mapping(self) -> dict[str, object]:
        return {
            "status": self.status,
            "at_utc": self.at_utc,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class JobCheckpoint:
    stage: str
    data: dict[str, Any]
    updated_at_utc: str

    @classmethod
    def from_mapping(cls, value: Mapping[str, object]) -> JobCheckpoint:
        if not isinstance(value, Mapping):
            raise WirtelprimpfJobModelError("job checkpoint must be an object")
        _job_exact_fields(value, frozenset({"stage", "data", "updated_at_utc"}), "job checkpoint")
        raw_data = value["data"]
        if not isinstance(raw_data, Mapping):
            raise WirtelprimpfJobModelError("job checkpoint data must be an object")
        updated_at_utc = _job_datetime(value["updated_at_utc"], "job checkpoint updated_at_utc")
        assert updated_at_utc is not None
        return cls(
            stage=_job_token(value["stage"], "job checkpoint stage"),
            data=cast(dict[str, Any], _job_json_value(raw_data, "job checkpoint data")),
            updated_at_utc=updated_at_utc,
        )

    def to_mapping(self) -> dict[str, object]:
        checked = JobCheckpoint.from_mapping(
            {
                "stage": self.stage,
                "data": self.data,
                "updated_at_utc": self.updated_at_utc,
            }
        )
        return {
            "stage": checked.stage,
            "data": deepcopy(checked.data),
            "updated_at_utc": checked.updated_at_utc,
        }


@dataclass(frozen=True, slots=True)
class DigestCheckpoint:
    next_image_index: int = 0
    sent_image_message_ids: tuple[str, ...] = ()
    story_file_message_id: str | None = None

    def __post_init__(self) -> None:
        if (
            isinstance(self.next_image_index, bool)
            or not isinstance(self.next_image_index, int)
            or self.next_image_index < 0
        ):
            raise WirtelprimpfJobModelError("digest next_image_index must be non-negative")
        if len(self.sent_image_message_ids) != self.next_image_index or any(
            not isinstance(message_id, str) or not message_id
            for message_id in self.sent_image_message_ids
        ):
            raise WirtelprimpfJobModelError("digest image checkpoints are inconsistent")
        if self.story_file_message_id is not None and (
            not isinstance(self.story_file_message_id, str)
            or not self.story_file_message_id
        ):
            raise WirtelprimpfJobModelError("digest story_file_message_id is invalid")

    @classmethod
    def from_mapping(cls, value: Mapping[str, object]) -> DigestCheckpoint:
        if not isinstance(value, Mapping):
            raise WirtelprimpfJobModelError("digest checkpoint must be an object")
        _job_exact_fields(
            value,
            frozenset(
                {
                    "next_image_index",
                    "sent_image_message_ids",
                    "story_file_message_id",
                }
            ),
            "digest checkpoint",
        )
        raw_ids = value["sent_image_message_ids"]
        if not isinstance(raw_ids, list):
            raise WirtelprimpfJobModelError("digest sent_image_message_ids must be an array")
        return cls(
            next_image_index=cast(int, value["next_image_index"]),
            sent_image_message_ids=tuple(cast(list[str], raw_ids)),
            story_file_message_id=cast(str | None, value["story_file_message_id"]),
        )

    def to_mapping(self) -> dict[str, object]:
        return {
            "next_image_index": self.next_image_index,
            "sent_image_message_ids": list(self.sent_image_message_ids),
            "story_file_message_id": self.story_file_message_id,
        }


@dataclass(frozen=True, slots=True)
class JobError:
    kind: str
    message: str
    retryable: bool
    retry_after_seconds: int | None = None

    @classmethod
    def from_mapping(cls, value: Mapping[str, object]) -> JobError:
        if not isinstance(value, Mapping):
            raise WirtelprimpfJobModelError("job error must be an object")
        _job_exact_fields(
            value,
            frozenset({"kind", "message", "retryable", "retry_after_seconds"}),
            "job error",
        )
        retryable = value["retryable"]
        if not isinstance(retryable, bool):
            raise WirtelprimpfJobModelError("job error retryable must be a boolean")
        retry_after = value["retry_after_seconds"]
        if retry_after is not None and (
            isinstance(retry_after, bool) or not isinstance(retry_after, int) or retry_after < 0
        ):
            raise WirtelprimpfJobModelError("job error retry_after_seconds must be non-negative or null")
        return cls(
            kind=_job_token(value["kind"], "job error kind"),
            message=_job_string(value["message"], "job error message", allow_empty=True),
            retryable=retryable,
            retry_after_seconds=retry_after,
        )

    def to_mapping(self) -> dict[str, object]:
        checked = JobError.from_mapping(
            {
                "kind": self.kind,
                "message": self.message,
                "retryable": self.retryable,
                "retry_after_seconds": self.retry_after_seconds,
            }
        )
        return {
            "kind": checked.kind,
            "message": checked.message,
            "retryable": checked.retryable,
            "retry_after_seconds": checked.retry_after_seconds,
        }


@dataclass(frozen=True, slots=True)
class WirtelprimpfJob:
    job_id: str
    idempotency_key: str
    kind: str = "generation"
    request: GeneratorRequest | None = None
    job_dir: str = ""
    created_at_utc: str = field(default_factory=job_utc_now)
    due_at_utc: str | None = None
    max_attempts: int = 3
    payload: dict[str, Any] = field(default_factory=dict)
    status: JobStatus = "queued"
    attempts: int = 0
    available_at_utc: str | None = None
    lease_owner: str | None = None
    lease_expires_at_utc: str | None = None
    checkpoint: JobCheckpoint | None = None
    last_error: JobError | None = None
    history: tuple[JobStatusEvent, ...] = ()
    sequence: int = 0

    @classmethod
    def from_mapping(cls, value: Mapping[str, object]) -> WirtelprimpfJob:
        if not isinstance(value, Mapping):
            raise WirtelprimpfJobModelError("job must be an object")
        fields = frozenset(
            {
                "job_id",
                "idempotency_key",
                "kind",
                "request",
                "job_dir",
                "created_at_utc",
                "due_at_utc",
                "max_attempts",
                "payload",
                "status",
                "attempts",
                "available_at_utc",
                "lease_owner",
                "lease_expires_at_utc",
                "checkpoint",
                "last_error",
                "history",
                "sequence",
            }
        )
        _job_exact_fields(value, fields, "job")
        raw_status = value["status"]
        if not isinstance(raw_status, str) or raw_status not in JOB_STATUSES:
            raise WirtelprimpfJobModelError(f"unsupported job status: {raw_status!r}")
        request_value = value["request"]
        if request_value is not None and not isinstance(request_value, Mapping):
            raise WirtelprimpfJobModelError("job request must be an object or null")
        checkpoint_value = value["checkpoint"]
        if checkpoint_value is not None and not isinstance(checkpoint_value, Mapping):
            raise WirtelprimpfJobModelError("job checkpoint must be an object or null")
        error_value = value["last_error"]
        if error_value is not None and not isinstance(error_value, Mapping):
            raise WirtelprimpfJobModelError("job last_error must be an object or null")
        raw_history = value["history"]
        if not isinstance(raw_history, list):
            raise WirtelprimpfJobModelError("job history must be an array")
        history = tuple(JobStatusEvent.from_mapping(item) for item in raw_history)
        _validate_job_history(history, cast(JobStatus, raw_status))
        max_attempts = value["max_attempts"]
        attempts = value["attempts"]
        sequence = value["sequence"]
        if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts < 1:
            raise WirtelprimpfJobModelError("job max_attempts must be a positive integer")
        if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 0:
            raise WirtelprimpfJobModelError("job attempts must be a non-negative integer")
        if attempts > max_attempts:
            raise WirtelprimpfJobModelError("job attempts exceeds max_attempts")
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 0:
            raise WirtelprimpfJobModelError("job sequence must be a non-negative integer")
        raw_payload = value["payload"]
        if not isinstance(raw_payload, Mapping):
            raise WirtelprimpfJobModelError("job payload must be an object")
        created_at_utc = _job_datetime(value["created_at_utc"], "job created_at_utc")
        assert created_at_utc is not None
        lease_owner = value["lease_owner"]
        if lease_owner is not None:
            lease_owner = _job_token(lease_owner, "job lease_owner")
        lease_expires_at_utc = _job_datetime(
            value["lease_expires_at_utc"],
            "job lease_expires_at_utc",
            optional=True,
        )
        if (lease_owner is None) != (lease_expires_at_utc is None):
            raise WirtelprimpfJobModelError("job lease owner and expiry must be set together")
        if raw_status in {"running", "delivering"} and lease_owner is None:
            raise WirtelprimpfJobModelError("running or delivering job must hold a lease")
        if raw_status not in {"running", "delivering"} and lease_owner is not None:
            raise WirtelprimpfJobModelError("non-running job must not hold a lease")
        available_at_utc = _job_datetime(
            value["available_at_utc"],
            "job available_at_utc",
            optional=True,
        )
        if raw_status == "retry_wait" and available_at_utc is None:
            raise WirtelprimpfJobModelError("retry_wait job must have available_at_utc")
        if raw_status != "retry_wait" and available_at_utc is not None:
            raise WirtelprimpfJobModelError("only retry_wait job may have available_at_utc")
        try:
            request = None if request_value is None else GeneratorRequest.from_mapping(request_value)
        except GeneratorModelError as exc:
            raise WirtelprimpfJobModelError(f"job request violates generator schema: {exc}") from exc
        return cls(
            job_id=_job_token(value["job_id"], "job_id"),
            idempotency_key=_job_string(value["idempotency_key"], "job idempotency_key"),
            kind=_job_token(value["kind"], "job kind"),
            request=request,
            job_dir=_job_string(value["job_dir"], "job job_dir", allow_empty=True),
            created_at_utc=created_at_utc,
            due_at_utc=_job_datetime(value["due_at_utc"], "job due_at_utc", optional=True),
            max_attempts=max_attempts,
            payload=cast(dict[str, Any], _job_json_value(raw_payload, "job payload")),
            status=cast(JobStatus, raw_status),
            attempts=attempts,
            available_at_utc=available_at_utc,
            lease_owner=lease_owner,
            lease_expires_at_utc=lease_expires_at_utc,
            checkpoint=None if checkpoint_value is None else JobCheckpoint.from_mapping(checkpoint_value),
            last_error=None if error_value is None else JobError.from_mapping(error_value),
            history=history,
            sequence=sequence,
        )

    def to_mapping(self) -> dict[str, object]:
        raw: dict[str, object] = {
            "job_id": self.job_id,
            "idempotency_key": self.idempotency_key,
            "kind": self.kind,
            "request": None if self.request is None else self.request.to_mapping(),
            "job_dir": self.job_dir,
            "created_at_utc": self.created_at_utc,
            "due_at_utc": self.due_at_utc,
            "max_attempts": self.max_attempts,
            "payload": self.payload,
            "status": self.status,
            "attempts": self.attempts,
            "available_at_utc": self.available_at_utc,
            "lease_owner": self.lease_owner,
            "lease_expires_at_utc": self.lease_expires_at_utc,
            "checkpoint": None if self.checkpoint is None else self.checkpoint.to_mapping(),
            "last_error": None if self.last_error is None else self.last_error.to_mapping(),
            "history": [event.to_mapping() for event in self.history],
            "sequence": self.sequence,
        }
        checked = WirtelprimpfJob.from_mapping(raw)
        return {
            "job_id": checked.job_id,
            "idempotency_key": checked.idempotency_key,
            "kind": checked.kind,
            "request": None if checked.request is None else checked.request.to_mapping(),
            "job_dir": checked.job_dir,
            "created_at_utc": checked.created_at_utc,
            "due_at_utc": checked.due_at_utc,
            "max_attempts": checked.max_attempts,
            "payload": deepcopy(checked.payload),
            "status": checked.status,
            "attempts": checked.attempts,
            "available_at_utc": checked.available_at_utc,
            "lease_owner": checked.lease_owner,
            "lease_expires_at_utc": checked.lease_expires_at_utc,
            "checkpoint": None if checked.checkpoint is None else checked.checkpoint.to_mapping(),
            "last_error": None if checked.last_error is None else checked.last_error.to_mapping(),
            "history": [event.to_mapping() for event in checked.history],
            "sequence": checked.sequence,
        }


@dataclass(frozen=True, slots=True)
class JobAdmission:
    status: JobAdmissionStatus
    job_id: str | None = None
    existing_job_id: str | None = None


@dataclass(frozen=True, slots=True)
class WorkerCycleResult:
    status: WorkerCycleStatus
    job_id: str | None = None
    recovered_job_ids: tuple[str, ...] = ()


def _validate_job_history(history: tuple[JobStatusEvent, ...], status: JobStatus) -> None:
    if not history:
        if status != "queued":
            raise WirtelprimpfJobModelError("only a fresh queued job may omit status history")
        return
    if history[0].status != "admitting" or history[-1].status != status:
        raise WirtelprimpfJobModelError("job history endpoints do not match status lifecycle")
    previous_at: datetime | None = None
    for previous, current in zip(history, history[1:]):
        if current.status not in JOB_ALLOWED_TRANSITIONS[previous.status]:
            raise WirtelprimpfJobModelError(
                f"job history contains invalid transition {previous.status} -> {current.status}"
            )
    for event in history:
        event_at = datetime.fromisoformat(event.at_utc.replace("Z", "+00:00"))
        if previous_at is not None and event_at < previous_at:
            raise WirtelprimpfJobModelError("job history timestamps must be monotone")
        previous_at = event_at
