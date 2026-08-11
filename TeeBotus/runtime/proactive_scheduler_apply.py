"""Validate and install proactive scheduler configuration and units."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Mapping

from TeeBotus.proactive_systemd import (
    render_proactive_pressure_unit,
    render_proactive_retry_units,
    render_proactive_scheduler_units,
)
from TeeBotus.runtime.proactive_scheduler import ConfigError, SchedulerConfig, write_scheduler_config
from TeeBotus.runtime.proactive_scheduler_config import _strict_json_object


def apply_scheduler_config(
    *,
    config_path: Path,
    values: Mapping[str, Any],
    repo_root: Path,
    instances_dir: str,
    channels: str,
) -> SchedulerConfig:
    """Apply validated config and unit files without enabling or starting them."""

    config_path = config_path.expanduser().absolute()
    _assert_safe_path(config_path, label="scheduler config")
    original = _read_original(config_path)
    unit_dir = _user_unit_directory()
    _assert_safe_path(unit_dir, label="user systemd directory")
    config: SchedulerConfig | None = None
    previous_units: dict[str, tuple[bytes | None, int]] = {}
    try:
        config = write_scheduler_config(config_path, values)
        scheduler_units = render_proactive_scheduler_units(
            repo_root=repo_root,
            instances_dir=instances_dir,
            config_path=config_path,
        )
    except ValueError as exc:
        _restore_original(config_path, original)
        raise ConfigError(str(exc)) from exc
    try:
        pressure_unit = render_proactive_pressure_unit(
            repo_root=repo_root,
            config_path=config_path,
        )
        retry_units = render_proactive_retry_units(
            repo_root=repo_root,
            instances_dir=instances_dir,
            channels=channels,
            config_path=config_path,
        )
        rendered = {
            pressure_unit.service_name: pressure_unit.service_text,
            scheduler_units.service_name: scheduler_units.service_text,
            scheduler_units.timer_name: scheduler_units.timer_text,
            retry_units.service_name: retry_units.service_text,
            retry_units.timer_name: retry_units.timer_text,
        }
        previous_units = _read_units(unit_dir, rendered)
        _install_units(unit_dir, rendered)
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True, timeout=30)
    except (OSError, subprocess.SubprocessError, ValueError, ConfigError):
        if previous_units:
            _restore_units(unit_dir, previous_units)
        _restore_original(config_path, original)
        raise
    return config


def _install_units(unit_dir: Path, rendered: Mapping[str, str]) -> None:
    unit_dir.mkdir(parents=True, exist_ok=True)
    staged: list[tuple[Path, Path]] = []
    for name, text in rendered.items():
        destination = unit_dir / name
        _assert_safe_path(destination, label="systemd unit")
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=unit_dir,
            prefix=f".{name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            os.fchmod(handle.fileno(), 0o644)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        staged.append((destination, temporary))
    try:
        verify_paths = [str(temporary) for _, temporary in staged]
        verified = subprocess.run(
            ["systemd-analyze", "verify", *verify_paths],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        if verified.returncode != 0:
            detail = (verified.stderr or verified.stdout or "unit verification failed")[-1000:]
            raise ConfigError(detail)
        backups: list[tuple[Path, Path | None]] = []
        replaced: list[tuple[Path, Path | None]] = []
        try:
            for destination, _temporary in staged:
                backup: Path | None = None
                if destination.exists():
                    with tempfile.NamedTemporaryFile(dir=unit_dir, prefix=f".{destination.name}.", suffix=".bak", delete=False) as handle:
                        backup = Path(handle.name)
                    shutil.copyfile(destination, backup)
                    os.chmod(backup, 0o644)
                backups.append((destination, backup))
            for destination, temporary in staged:
                os.replace(temporary, destination)
                replaced.append((destination, next(backup for target, backup in backups if target == destination)))
        except BaseException:
            for destination, backup in reversed(replaced):
                if backup is None:
                    destination.unlink(missing_ok=True)
                else:
                    os.replace(backup, destination)
            raise
        finally:
            for _destination, backup in backups:
                if backup is not None:
                    backup.unlink(missing_ok=True)
    finally:
        for _destination, temporary in staged:
            temporary.unlink(missing_ok=True)


def _read_original(path: Path) -> tuple[bytes | None, int]:
    if not path.exists():
        return None, 0o600
    if not path.is_file() or path.is_symlink():
        raise ConfigError("scheduler config must be a regular non-symlink file")
    return path.read_bytes(), path.stat().st_mode & 0o777


def _read_units(unit_dir: Path, rendered: Mapping[str, str]) -> dict[str, tuple[bytes | None, int]]:
    original: dict[str, tuple[bytes | None, int]] = {}
    for name in rendered:
        path = unit_dir / name
        _assert_safe_path(path, label="systemd unit")
        if not path.exists():
            original[name] = (None, 0o644)
            continue
        if not path.is_file():
            raise ConfigError(f"systemd unit is not a regular file: {path}")
        original[name] = (path.read_bytes(), path.stat().st_mode & 0o777)
    return original


def _restore_units(unit_dir: Path, original: Mapping[str, tuple[bytes | None, int]]) -> None:
    for name, (payload, mode) in original.items():
        path = unit_dir / name
        if payload is None:
            path.unlink(missing_ok=True)
            continue
        with tempfile.NamedTemporaryFile(mode="wb", dir=unit_dir, prefix=f".{name}.", suffix=".restore", delete=False) as handle:
            temporary = Path(handle.name)
            os.fchmod(handle.fileno(), mode)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)


def _restore_original(path: Path, original: tuple[bytes | None, int]) -> None:
    payload, mode = original
    if payload is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent, prefix=f".{path.name}.", suffix=".restore", delete=False) as handle:
        temporary = Path(handle.name)
        os.fchmod(handle.fileno(), mode)
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _user_unit_directory() -> Path:
    config_home = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")).expanduser()
    return config_home / "systemd" / "user"


def _assert_safe_path(path: Path, *, label: str) -> None:
    path = path.absolute()
    if path.is_symlink():
        raise ConfigError(f"{label} must not be a symlink")
    current = Path(path.anchor)
    for part in path.parent.parts:
        if part == path.anchor:
            continue
        current /= part
        if current.is_symlink():
            raise ConfigError(f"{label} parent must not be a symlink: {current}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Apply TeeBotus proactive scheduler config and user units.")
    parser.add_argument("--path", required=True)
    parser.add_argument("--repo-root", required=True)
    parser.add_argument("--instances-dir", default="instances")
    parser.add_argument("--channels", default="telegram,signal")
    parser.add_argument("--values-json", required=True)
    args = parser.parse_args(argv)
    try:
        values = _strict_json_object(args.values_json)
        config = apply_scheduler_config(
            config_path=Path(args.path),
            values=values,
            repo_root=Path(args.repo_root),
            instances_dir=args.instances_dir,
            channels=args.channels,
        )
    except (ConfigError, OSError, subprocess.SubprocessError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps({"ok": True, "enabled_instances": list(config.enabled_instances)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
