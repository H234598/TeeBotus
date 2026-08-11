"""One-shot runtime for the lightweight proactive scheduler.

Heavy proactive code is imported only after a source revision or crawl
checkpoint says that work exists.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from TeeBotus.runtime.proactive_scheduler import (
    ConfigError,
    FastPathSignals,
    PressureSample,
    SchedulerConfig,
    fast_path_decision,
    load_scheduler_config,
    pressure_decision,
    read_pressure_state,
)

STATE_SCHEMA_VERSION = 1
MAX_STATE_BYTES = 1_048_576
RevisionProvider = Callable[[Path], str]
HeavyRunner = Callable[[str], int]
FastPathProvider = Callable[[Path, float], FastPathSignals]
PressureProvider = Callable[[], PressureSample]
PROACTIVE_SCHEDULER_MARKER_DIRNAME = "proactive-scheduler"
MAX_FAST_PATH_MARKER_BYTES = 8_192
MAX_FAST_PATH_MARKERS = 1_024


@dataclass(frozen=True)
class SchedulerRunReport:
    ok: bool
    heavy_started: bool
    reasons: tuple[str, ...]


def run_scheduler_once(
    *,
    instances_dir: Path,
    config: SchedulerConfig,
    state_path: Path,
    now: float,
    revision_provider: RevisionProvider | None = None,
    heavy_runner: HeavyRunner | None = None,
    fast_path_provider: FastPathProvider | None = None,
    pressure_provider: PressureProvider | None = None,
) -> SchedulerRunReport:
    """Run cheap checks and invoke heavy work only for due instances."""

    if not config.enabled:
        return SchedulerRunReport(True, False, ("disabled",))

    selected = _selected_instances(instances_dir, config.enabled_instances)
    if not selected:
        return SchedulerRunReport(True, False, ("no_instances",))

    state = _read_state(state_path)
    instance_state = state["instances"]
    revision_reader = revision_provider or instance_source_revision
    reasons: list[str] = []
    heavy_started = False
    ok = True
    changed = False
    intervals = config.crawl_intervals_seconds
    fast_path_reader = fast_path_provider or instance_fast_path_signals
    pressure_reader = pressure_provider or read_pressure_state
    try:
        pressure_sample = pressure_reader()
    except (ConfigError, OSError, ValueError):
        pressure_sample = PressureSample(None, None, 0.0)

    for instance in selected:
        instance_dir = instances_dir / instance
        checkpoint = instance_state.get(instance)
        if not isinstance(checkpoint, dict):
            checkpoint = {}
        current_revision = str(revision_reader(instance_dir))
        previous_revision = checkpoint.get("source_revision")
        marker_changed = previous_revision is not None and str(previous_revision) != current_revision
        next_crawl_at = _finite_float(checkpoint.get("next_crawl_at"))
        crawl_due = next_crawl_at is None or now >= next_crawl_at
        try:
            marker_signals = fast_path_reader(instance_dir, now)
        except (ConfigError, OSError, ValueError):
            marker_signals = FastPathSignals(checkpoint_pending=True)
        decision = fast_path_decision(
            FastPathSignals(
                due_outbox=marker_signals.due_outbox,
                leased_outbox=marker_signals.leased_outbox,
                due_reminders=marker_signals.due_reminders,
                crisis_actions=marker_signals.crisis_actions,
                change_marker_changed=marker_changed,
                checkpoint_pending=marker_signals.checkpoint_pending,
                crawl_due=crawl_due,
            )
        )
        if not decision.has_work:
            reasons.append(f"{instance}:idle")
            continue

        deferred_since = _finite_float(checkpoint.get("pressure_deferred_since"))
        pressure = pressure_decision(
            pressure_sample,
            now=now,
            deferred_since=deferred_since,
            max_defer_seconds=config.max_deferral_seconds,
            cpu_threshold_percent=config.cpu_pressure_threshold_percent,
            io_threshold_percent=config.io_pressure_threshold_percent,
        )
        critical_work = any(
            reason in decision.reasons
            for reason in ("due_outbox", "leased_outbox", "due_reminders", "crisis_actions", "checkpoint_pending")
        )
        if not critical_work and not pressure.allow_noncritical:
            if deferred_since is None:
                checkpoint["pressure_deferred_since"] = now
                instance_state[instance] = dict(checkpoint)
                changed = True
            reasons.append(f"{instance}:{pressure.reason}")
            continue
        if deferred_since is not None:
            checkpoint = dict(checkpoint)
            checkpoint.pop("pressure_deferred_since", None)
            instance_state[instance] = checkpoint
            changed = True

        heavy_started = True
        reason = "+".join(decision.reasons)
        runner = heavy_runner or _default_heavy_runner(instances_dir)
        try:
            result = runner(instance)
        except Exception:
            ok = False
            reasons.append(f"{instance}:{reason}:failed")
            continue
        if int(result or 0) != 0:
            ok = False
            reasons.append(f"{instance}:{reason}:failed")
            continue

        old_level = _bounded_level(checkpoint.get("crawl_level"), len(intervals))
        level = 0 if marker_changed or not checkpoint else min(old_level + 1, len(intervals) - 1)
        instance_state[instance] = {
            "source_revision": current_revision,
            "last_run_at": now,
            "next_crawl_at": now + intervals[level],
            "crawl_level": level,
        }
        changed = True
        reasons.append(f"{instance}:{reason}")

    if changed:
        _write_state(state_path, state)
    return SchedulerRunReport(ok, heavy_started, tuple(reasons))


def instance_source_revision(instance_dir: Path) -> str:
    """Hash cheap metadata only; never read account contents in fast path."""

    candidates = (
        instance_dir / "data" / "accounts",
        instance_dir / "data" / "accounts" / "Account_Memory.sqlite3",
        instance_dir / "data" / "accounts" / "Account_Memory.sqlite3-wal",
        instance_dir / "data" / "accounts" / "Account_Memory.sqlite3-shm",
        instance_dir / "data" / "accounts" / "Account_Memory.backup.sqlite3",
        instance_dir / "data" / "accounts" / "Account_Memory.backup.sqlite3-wal",
        instance_dir / "data" / "runtime" / "Proactive_Scheduler_Marker.json",
    )
    digest = hashlib.sha256()
    for path in candidates:
        try:
            stat_result = _safe_metadata_stat(path)
        except OSError:
            continue
        if stat_result is None:
            continue
        if not stat.S_ISREG(stat_result.st_mode) and not stat.S_ISDIR(stat_result.st_mode):
            continue
        digest.update(str(path).encode("utf-8", "surrogateescape"))
        digest.update(f":{stat_result.st_dev}:{stat_result.st_ino}:{stat_result.st_size}:{stat_result.st_mtime_ns}\n".encode())
    return digest.hexdigest()


def instance_fast_path_signals(instance_dir: Path, now: float) -> FastPathSignals:
    """Read bounded, non-content scheduler markers for one instance."""

    marker_dir = instance_dir / "data" / "runtime" / PROACTIVE_SCHEDULER_MARKER_DIRNAME
    _assert_no_symlink_path(marker_dir, object_name="proactive scheduler marker directory")

    result = {
        "due_outbox": 0,
        "leased_outbox": 0,
        "due_reminders": 0,
        "crisis_actions": 0,
        "checkpoint_pending": False,
    }
    try:
        marker_dir_fd = os.open(
            marker_dir,
            os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
        )
    except FileNotFoundError:
        return FastPathSignals()
    except NotADirectoryError as exc:
        raise ConfigError("proactive scheduler marker directory is invalid") from exc
    try:
        marker_count = 0
        with os.scandir(marker_dir_fd) as entries:
            for entry in entries:
                marker_count += 1
                if marker_count > MAX_FAST_PATH_MARKERS:
                    raise ConfigError("proactive scheduler marker directory has too many markers")
                try:
                    marker_fd = os.open(
                        entry.name,
                        os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW,
                        dir_fd=marker_dir_fd,
                    )
                except OSError:
                    continue
                try:
                    entry_stat = os.fstat(marker_fd)
                    if not stat.S_ISREG(entry_stat.st_mode) or entry_stat.st_size > MAX_FAST_PATH_MARKER_BYTES:
                        continue
                    raw = os.read(marker_fd, MAX_FAST_PATH_MARKER_BYTES + 1)
                finally:
                    os.close(marker_fd)
                if len(raw) > MAX_FAST_PATH_MARKER_BYTES:
                    continue
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except (UnicodeError, json.JSONDecodeError) as exc:
                    raise ConfigError("proactive scheduler marker is unreadable") from exc
                if not isinstance(payload, dict) or payload.get("schema_version") != 1:
                    raise ConfigError("proactive scheduler marker schema is invalid")
                due_at = payload.get("next_due_at")
                if isinstance(due_at, (int, float)) and not isinstance(due_at, bool) and math.isfinite(float(due_at)) and float(due_at) <= now:
                    result["due_outbox"] = 1
                for key in ("leased_outbox", "due_reminders", "crisis_actions"):
                    value = payload.get(key)
                    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                        result[key] = 1
                if payload.get("checkpoint_pending") is True:
                    result["checkpoint_pending"] = True
    finally:
        os.close(marker_dir_fd)
    return FastPathSignals(**result)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one lightweight TeeBotus proactive scheduler cycle.")
    parser.add_argument("--instances-dir", default="instances")
    parser.add_argument("--config", default=None)
    parser.add_argument("--state-path", default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        config = load_scheduler_config(args.config)
        instances_dir = Path(args.instances_dir).expanduser()
        state_path = Path(args.state_path).expanduser() if args.state_path else _default_state_path()
        report = run_scheduler_once(
            instances_dir=instances_dir,
            config=config,
            state_path=state_path,
            now=_now(),
            heavy_runner=_default_heavy_runner(instances_dir),
        )
    except (ConfigError, OSError, ValueError) as exc:
        parser.error(str(exc))
    payload = {"ok": report.ok, "heavy_started": report.heavy_started, "reasons": list(report.reasons)}
    if args.json:
        print(json.dumps(payload, sort_keys=True))
    else:
        print("; ".join(report.reasons) or "idle")
    return 0 if report.ok else 1


def _default_heavy_runner(instances_dir: Path) -> HeavyRunner:
    def run(instance: str) -> int:
        # Delayed import is core scheduler behavior: idle checks stay cheap.
        from TeeBotus.proactive import main as proactive_main

        return int(
            proactive_main(
                [
                    "--instances-dir",
                    str(instances_dir),
                    f"--instance={instance}",
                    "--dispatch",
                ]
            )
            or 0
        )

    return run


def _selected_instances(instances_dir: Path, configured: tuple[str, ...]) -> tuple[str, ...]:
    if configured == ("all",):
        if not instances_dir.exists() or instances_dir.is_symlink():
            return ()
        return tuple(
            sorted(
                path.name
                for path in instances_dir.iterdir()
                if path.is_dir() and not path.is_symlink() and _safe_instance_name(path.name)
            )
        )
    return tuple(name for name in configured if _safe_instance_name(name))


def _safe_instance_name(value: str) -> bool:
    path = Path(value)
    return (
        bool(value)
        and value not in {".", ".."}
        and not path.is_absolute()
        and path.name == value
        and "/" not in value
        and "\\" not in value
        and "\0" not in value
    )


def _read_state(path: Path) -> dict[str, object]:
    _assert_safe_state_path(path)
    if not path.exists():
        return {"schema_version": STATE_SCHEMA_VERSION, "instances": {}}
    if not path.is_file() or path.stat().st_size > MAX_STATE_BYTES:
        raise ConfigError("scheduler state is invalid or too large")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ConfigError(f"cannot read scheduler state: {exc}") from exc
    if not isinstance(value, dict) or value.get("schema_version") != STATE_SCHEMA_VERSION:
        raise ConfigError("scheduler state schema is invalid")
    instances = value.get("instances")
    if not isinstance(instances, dict):
        raise ConfigError("scheduler state instances must be an object")
    return {"schema_version": STATE_SCHEMA_VERSION, "instances": instances}


def _write_state(path: Path, value: dict[str, object]) -> None:
    _assert_safe_state_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"))
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            os.chmod(handle.name, 0o600)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _assert_safe_state_path(path: Path) -> None:
    _assert_no_symlink_path(path, object_name="scheduler state")


def _safe_metadata_stat(path: Path) -> os.stat_result | None:
    """Stat a path through no-following descriptors without reading content."""

    absolute = Path(os.path.abspath(path))
    open_flags = getattr(os, "O_PATH", os.O_RDONLY) | os.O_NOFOLLOW | os.O_CLOEXEC
    current_fd = os.open(absolute.anchor, open_flags | os.O_DIRECTORY)
    try:
        parts = absolute.parts
        for index, part in enumerate(parts[1:], start=1):
            next_fd = os.open(part, open_flags, dir_fd=current_fd)
            try:
                metadata = os.fstat(next_fd)
            except BaseException:
                os.close(next_fd)
                raise
            if stat.S_ISLNK(metadata.st_mode):
                os.close(next_fd)
                raise ConfigError("proactive source must not be a symlink")
            if index < len(parts) - 1 and not stat.S_ISDIR(metadata.st_mode):
                os.close(next_fd)
                return None
            os.close(current_fd)
            current_fd = next_fd
        return os.fstat(current_fd)
    finally:
        os.close(current_fd)


def _assert_no_symlink_path(path: Path, *, object_name: str) -> None:
    if path.is_symlink():
        raise ConfigError(f"{object_name} must not be a symlink")
    current = Path(path.anchor)
    for part in path.parent.parts:
        if part == path.anchor:
            continue
        current /= part
        if current.is_symlink():
            raise ConfigError(f"{object_name} parent must not be a symlink")


def _bounded_level(value: object, count: int) -> int:
    if count <= 0:
        return 0
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(0, min(value, count - 1))


def _finite_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if result == result and abs(result) != float("inf") else None


def _default_state_path() -> Path:
    state_home = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")).expanduser()
    return state_home / "teebotus" / "proactive-scheduler.json"


def _now() -> float:
    import time

    return time.time()


if __name__ == "__main__":
    raise SystemExit(main())
