"""Small, dependency-free primitives for the proactive scheduler.

This module is deliberately isolated from adapters, storage backends and LLM
clients. The scheduler can therefore decide whether a run is needed before
those modules are imported.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Mapping

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "teebotus" / "scheduler.json"
CONFIG_SCHEMA_VERSION = 1
PRESSURE_STATE_SCHEMA_VERSION = 1
MAX_CONFIG_BYTES = 65_536
MAX_PRESSURE_STATE_BYTES = 8_192
DEFAULT_ENABLED_INSTANCES = ("Depressionsbot",)
DEFAULT_CRAWL_INTERVALS = (300, 600, 1_200, 1_800, 3_600, 7_200)

_CONFIG_FIELDS = frozenset(
    {
        "schema_version",
        "enabled",
        "enabled_instances",
        "fast_interval_seconds",
        "crawl_intervals_seconds",
        "worker_count",
        "cpu_affinity",
        "nice",
        "cpu_weight",
        "io_weight",
        "cpu_pressure_threshold_percent",
        "io_pressure_threshold_percent",
        "pressure_sample_interval_seconds",
        "pressure_window_seconds",
        "max_deferral_seconds",
        "soft_runtime_seconds",
        "grace_runtime_seconds",
        "runtime_max_seconds",
        "retry_interval_seconds",
        "retry_backoff_min_seconds",
        "retry_backoff_max_seconds",
        "max_delivery_attempts",
        "model_planning_budget",
    }
)


class ConfigError(ValueError):
    """Raised when central scheduler configuration is unsafe or invalid."""


@dataclass(frozen=True)
class SchedulerConfig:
    source: str
    enabled: bool = True
    enabled_instances: tuple[str, ...] = DEFAULT_ENABLED_INSTANCES
    fast_interval_seconds: int = 300
    crawl_intervals_seconds: tuple[int, ...] = DEFAULT_CRAWL_INTERVALS
    worker_count: int = 4
    cpu_affinity: tuple[int, ...] = (8, 9, 10, 11)
    nice: int = 10
    cpu_weight: int = 10
    io_weight: int = 10
    cpu_pressure_threshold_percent: float = 60.0
    io_pressure_threshold_percent: float = 60.0
    pressure_sample_interval_seconds: int = 5
    pressure_window_seconds: int = 60
    max_deferral_seconds: int = 43_200
    soft_runtime_seconds: int = 3_600
    grace_runtime_seconds: int = 600
    runtime_max_seconds: int = 4_200
    retry_interval_seconds: int = 300
    retry_backoff_min_seconds: int = 60
    retry_backoff_max_seconds: int = 900
    max_delivery_attempts: int = 4
    model_planning_budget: int = 1


@dataclass(frozen=True)
class PressureSample:
    cpu_percent: float | None
    io_full_avg60: float | None
    observed_at: float


@dataclass(frozen=True)
class PressureDecision:
    allow_noncritical: bool
    reason: str


@dataclass(frozen=True)
class FastPathSignals:
    due_outbox: int = 0
    leased_outbox: int = 0
    due_reminders: int = 0
    crisis_actions: int = 0
    change_marker_changed: bool = False
    checkpoint_pending: bool = False
    crawl_due: bool = False


@dataclass(frozen=True)
class FastPathDecision:
    has_work: bool
    reasons: tuple[str, ...]
    crawl_due: bool


def default_pressure_state_path() -> Path:
    runtime_home = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_home:
        return Path(runtime_home).expanduser() / "teebotus" / "proactive-pressure.json"
    state_home = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")).expanduser()
    return state_home / "teebotus" / "proactive-pressure.json"


def read_pressure_state(path: Path | str | None = None) -> PressureSample:
    """Read the bounded sampler state; missing state means pressure unknown."""

    state_path = Path(path).expanduser() if path is not None else default_pressure_state_path()
    _assert_safe_config_path(state_path)
    if not state_path.exists():
        return PressureSample(None, None, 0.0)
    if not state_path.is_file():
        raise ConfigError("pressure state must be a regular file")
    try:
        if state_path.stat().st_size > MAX_PRESSURE_STATE_BYTES:
            raise ConfigError("pressure state is too large")
        value = json.loads(state_path.read_text(encoding="utf-8"))
    except ConfigError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ConfigError(f"cannot read pressure state: {exc}") from exc
    if not isinstance(value, dict) or value.get("schema_version") != PRESSURE_STATE_SCHEMA_VERSION:
        raise ConfigError("pressure state schema is invalid")
    return PressureSample(
        _finite_number_or_none(value.get("cpu_percent")),
        _finite_number_or_none(value.get("io_full_avg60")),
        _finite_number_or_zero(value.get("observed_at")),
    )


def _finite_number_or_none(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    parsed = float(value)
    return parsed if math.isfinite(parsed) and parsed >= 0 else None


def _finite_number_or_zero(value: object) -> float:
    parsed = _finite_number_or_none(value)
    return parsed if parsed is not None else 0.0


def load_scheduler_config(
    path: Path | str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> SchedulerConfig:
    """Load central JSON config, preserving old env behavior when absent."""

    env = os.environ if environ is None else environ
    configured_path = path
    if configured_path is None:
        configured_path = env.get("TEEBOTUS_SCHEDULER_CONFIG") or DEFAULT_CONFIG_PATH
    config_path = Path(configured_path).expanduser()
    if config_path.exists() or config_path.is_symlink():
        payload = _read_central_config(config_path)
        return _config_from_mapping(payload, source="central")

    instances, source = _instances_from_environment(env)
    return SchedulerConfig(source=source, enabled_instances=instances)


def write_scheduler_config(
    path: Path | str,
    updates: Mapping[str, object] | SchedulerConfig,
) -> SchedulerConfig:
    """Validate and atomically write central scheduler JSON."""

    config_path = Path(path).expanduser().absolute()
    _assert_safe_config_path(config_path)
    current: dict[str, object] = {}
    if config_path.exists() or config_path.is_symlink():
        current = _read_central_config(config_path)
    if isinstance(updates, SchedulerConfig):
        candidate = _config_payload(updates)
    elif isinstance(updates, Mapping):
        candidate = {**current, **dict(updates)}
    else:
        raise ConfigError("scheduler config updates must be an object")
    config = _config_from_mapping(candidate, source="central")
    encoded = json.dumps(_config_payload(config), ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")
    if len(encoded) > MAX_CONFIG_BYTES:
        raise ConfigError("scheduler config is too large")
    config_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=config_path.parent,
            prefix=f".{config_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            os.fchmod(handle.fileno(), 0o600)
            handle.write(encoded)
            handle.write(b"\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, config_path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
    return config


def parse_cpu_times(text: str, *, cpus: tuple[int, ...]) -> dict[int, tuple[int, ...]]:
    """Parse selected ``/proc/stat`` CPU counters without reading the file."""

    wanted = set(cpus)
    result: dict[int, tuple[int, ...]] = {}
    for line in text.splitlines():
        fields = line.split()
        if not fields or not fields[0].startswith("cpu"):
            continue
        suffix = fields[0][3:]
        if not suffix.isdigit():
            continue
        number = int(suffix)
        if number not in wanted or len(fields) < 9:
            continue
        try:
            counters = tuple(int(value) for value in fields[1:9])
        except ValueError:
            continue
        if any(value < 0 for value in counters):
            continue
        result[number] = counters
    return result


def parse_io_pressure(text: str) -> float | None:
    """Return Linux PSI ``full avg60`` or ``None`` for unknown input."""

    for line in text.splitlines():
        fields = line.split()
        if not fields or fields[0] != "full":
            continue
        for field in fields[1:]:
            key, separator, value = field.partition("=")
            if key != "avg60" or not separator:
                continue
            try:
                parsed = float(value)
            except ValueError:
                return None
            return parsed if math.isfinite(parsed) and parsed >= 0 else None
    return None


def pressure_decision(
    sample: PressureSample,
    *,
    now: float,
    deferred_since: float | None,
    max_defer_seconds: float,
    cpu_threshold_percent: float = 60.0,
    io_threshold_percent: float = 60.0,
    max_age_seconds: float = 15.0,
) -> PressureDecision:
    """Decide whether non-critical work may run under current pressure."""

    values = (sample.cpu_percent, sample.io_full_avg60)
    stale = sample.observed_at <= 0 or now < sample.observed_at or now - sample.observed_at > max_age_seconds
    if stale or any(value is None or not math.isfinite(value) for value in values):
        return PressureDecision(True, "pressure_unknown")

    high = sample.cpu_percent >= cpu_threshold_percent or sample.io_full_avg60 >= io_threshold_percent
    if not high:
        return PressureDecision(True, "pressure_normal")

    if deferred_since is not None and now - deferred_since >= max_defer_seconds:
        return PressureDecision(True, "max_deferral_reached")
    return PressureDecision(False, "pressure_high")


def fast_path_decision(signals: FastPathSignals) -> FastPathDecision:
    """Translate cheap scheduler signals into a heavy-work decision."""

    reasons: list[str] = []
    if signals.due_outbox > 0:
        reasons.append("due_outbox")
    if signals.leased_outbox > 0:
        reasons.append("leased_outbox")
    if signals.due_reminders > 0:
        reasons.append("due_reminders")
    if signals.crisis_actions > 0:
        reasons.append("crisis_actions")
    if signals.checkpoint_pending:
        reasons.append("checkpoint_pending")
    crawl_due = signals.crawl_due or signals.change_marker_changed
    if signals.change_marker_changed:
        reasons.append("change_marker")
    if signals.crawl_due:
        reasons.append("crawl_due")
    return FastPathDecision(bool(reasons), tuple(reasons), crawl_due)


def _read_central_config(path: Path) -> dict[str, object]:
    if path.is_symlink():
        raise ConfigError("scheduler config must not be a symlink")
    try:
        stat_result = path.stat()
    except OSError as exc:
        raise ConfigError(f"cannot stat scheduler config: {exc}") from exc
    if not path.is_file():
        raise ConfigError("scheduler config must be a regular file")
    if stat_result.st_size > MAX_CONFIG_BYTES:
        raise ConfigError("scheduler config is too large")
    try:
        raw = path.read_text(encoding="utf-8")
        value = json.loads(raw)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ConfigError(f"cannot read scheduler config: {exc}") from exc
    if not isinstance(value, dict):
        raise ConfigError("scheduler config must contain a JSON object")
    return value


def _assert_safe_config_path(path: Path) -> None:
    if path.is_symlink():
        raise ConfigError("scheduler config must not be a symlink")
    current = Path(path.anchor)
    for part in path.parent.parts:
        if part == path.anchor:
            continue
        current /= part
        if current.is_symlink():
            raise ConfigError(f"scheduler config parent must not be a symlink: {current}")


def _config_payload(config: SchedulerConfig) -> dict[str, object]:
    payload = asdict(config)
    payload.pop("source", None)
    return payload


def _config_from_mapping(value: Mapping[str, object], *, source: str) -> SchedulerConfig:
    unknown = set(value) - _CONFIG_FIELDS
    if unknown:
        raise ConfigError(f"unknown scheduler config keys: {', '.join(sorted(unknown))}")
    schema_version = _int(value.get("schema_version", CONFIG_SCHEMA_VERSION), "schema_version", 1, 1)
    if schema_version != CONFIG_SCHEMA_VERSION:
        raise ConfigError(f"unsupported scheduler schema_version: {schema_version}")

    config = SchedulerConfig(
        source=source,
        enabled=_bool(value.get("enabled", True), "enabled"),
        enabled_instances=_instances(value.get("enabled_instances", DEFAULT_ENABLED_INSTANCES)),
        fast_interval_seconds=_int(value.get("fast_interval_seconds", 300), "fast_interval_seconds", 60, 3_600),
        crawl_intervals_seconds=_intervals(value.get("crawl_intervals_seconds", DEFAULT_CRAWL_INTERVALS)),
        worker_count=_int(value.get("worker_count", 4), "worker_count", 1, 4),
        cpu_affinity=_cpus(value.get("cpu_affinity", (8, 9, 10, 11))),
        nice=_int(value.get("nice", 10), "nice", -20, 19),
        cpu_weight=_int(value.get("cpu_weight", 10), "cpu_weight", 1, 10_000),
        io_weight=_int(value.get("io_weight", 10), "io_weight", 1, 10_000),
        cpu_pressure_threshold_percent=_number(value.get("cpu_pressure_threshold_percent", 60.0), "cpu_pressure_threshold_percent", 0.0, 100.0),
        io_pressure_threshold_percent=_number(value.get("io_pressure_threshold_percent", 60.0), "io_pressure_threshold_percent", 0.0, 100.0),
        pressure_sample_interval_seconds=_int(value.get("pressure_sample_interval_seconds", 5), "pressure_sample_interval_seconds", 1, 300),
        pressure_window_seconds=_int(value.get("pressure_window_seconds", 60), "pressure_window_seconds", 5, 3_600),
        max_deferral_seconds=_int(value.get("max_deferral_seconds", 43_200), "max_deferral_seconds", 0, 86_400),
        soft_runtime_seconds=_int(value.get("soft_runtime_seconds", 3_600), "soft_runtime_seconds", 60, 86_400),
        grace_runtime_seconds=_int(value.get("grace_runtime_seconds", 600), "grace_runtime_seconds", 0, 3_600),
        runtime_max_seconds=_int(value.get("runtime_max_seconds", 4_200), "runtime_max_seconds", 60, 90_000),
        retry_interval_seconds=_int(value.get("retry_interval_seconds", 300), "retry_interval_seconds", 60, 3_600),
        retry_backoff_min_seconds=_int(value.get("retry_backoff_min_seconds", 60), "retry_backoff_min_seconds", 1, 3_600),
        retry_backoff_max_seconds=_int(value.get("retry_backoff_max_seconds", 900), "retry_backoff_max_seconds", 1, 86_400),
        max_delivery_attempts=_int(value.get("max_delivery_attempts", 4), "max_delivery_attempts", 1, 4),
        model_planning_budget=_int(value.get("model_planning_budget", 1), "model_planning_budget", 0, 1),
    )
    if config.worker_count > len(config.cpu_affinity):
        raise ConfigError("worker_count exceeds cpu_affinity size")
    if config.runtime_max_seconds != config.soft_runtime_seconds + config.grace_runtime_seconds:
        raise ConfigError("runtime_max_seconds must equal soft_runtime_seconds + grace_runtime_seconds")
    if config.retry_backoff_min_seconds > config.retry_backoff_max_seconds:
        raise ConfigError("retry backoff minimum exceeds maximum")
    return config


def _instances(value: object) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or isinstance(value, (str, bytes)):
        raise ConfigError("enabled_instances must be a list")
    result = tuple(_instance_name(item) for item in value)
    if len(set(result)) != len(result):
        raise ConfigError("enabled_instances contains duplicates")
    return result


def _instances_from_environment(environ: Mapping[str, str]) -> tuple[tuple[str, ...], str]:
    raw = str(environ.get("TEEBOTUS_PROACTIVE_AGENT_INSTANCES", "")).strip()
    if raw:
        values = tuple(item.strip() for item in raw.split(",") if item.strip())
        if any(item.casefold() == "all" for item in values):
            return ("all",), "environment"
        return _instances(values), "environment"
    flag = environ.get("TEEBOTUS_PROACTIVE_AGENT_DEPRESSIONSBOT")
    if flag is not None:
        return (("Depressionsbot",), "environment") if _truthy(flag) else ((), "environment")
    return DEFAULT_ENABLED_INSTANCES, "default"


def _instance_name(value: object) -> str:
    if not isinstance(value, str):
        raise ConfigError("instance names must be strings")
    if not value or value in {".", ".."} or "/" in value or "\\" in value:
        raise ConfigError("instance name must be a single path segment")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ConfigError("instance name contains control characters")
    return value


def _intervals(value: object) -> tuple[int, ...]:
    if not isinstance(value, (list, tuple)) or isinstance(value, (str, bytes)) or not value:
        raise ConfigError("crawl_intervals_seconds must be a non-empty list")
    result = tuple(_int(item, "crawl interval", 60, 7_200) for item in value)
    if tuple(sorted(result)) != result:
        raise ConfigError("crawl intervals must be non-decreasing")
    return result


def _cpus(value: object) -> tuple[int, ...]:
    if not isinstance(value, (list, tuple)) or isinstance(value, (str, bytes)) or not value:
        raise ConfigError("cpu_affinity must be a non-empty list")
    result = tuple(_int(item, "cpu affinity", 0, 4096) for item in value)
    if len(set(result)) != len(result):
        raise ConfigError("cpu_affinity contains duplicates")
    return result


def _bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{name} must be boolean")
    return value


def _int(value: object, name: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{name} must be integer")
    if value < minimum or value > maximum:
        raise ConfigError(f"{name} outside allowed range")
    return value


def _number(value: object, name: str, minimum: float, maximum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{name} must be number")
    parsed = float(value)
    if not math.isfinite(parsed) or parsed < minimum or parsed > maximum:
        raise ConfigError(f"{name} outside allowed range")
    return parsed


def _truthy(value: object) -> bool:
    return str(value).strip().casefold() in {"1", "true", "yes", "on"}
