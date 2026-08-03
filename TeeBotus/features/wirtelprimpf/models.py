from __future__ import annotations

import re
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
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
        "last_provider_started_local_date": None,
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
        _validate_optional_string(
            secret_agent.get("last_provider_started_local_date"),
            "secret_agent.last_provider_started_local_date",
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
