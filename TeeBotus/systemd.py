from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from TeeBotus.runtime.config import RuntimeConfigError, resolve_channels


DEFAULT_CHANNELS = "telegram,signal"
SYSTEMD_EXEC_PREFIX_CHARS = frozenset("@-:+!|")
PROJECT_ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class TeeBotusSystemdUnit:
    service_name: str
    service_text: str


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install or print TeeBotus user systemd service.")
    parser.add_argument("--check-env-file", default="", help=argparse.SUPPRESS)
    parser.add_argument("--repo-root", default=str(PROJECT_ROOT), help="TeeBotus repository root used as WorkingDirectory.")
    parser.add_argument(
        "--python",
        default="",
        help="Python executable. Defaults to .venv-py313/bin/python if present, then .venv/bin/python, else python3.",
    )
    parser.add_argument("--service-name", default="teebotus.service", help="User systemd service filename.")
    parser.add_argument("--env-file", default=".env", help="EnvironmentFile path, relative to repo root unless absolute.")
    parser.add_argument("--channels", default=DEFAULT_CHANNELS, help="Comma-separated channels for python -m TeeBotus.")
    parser.add_argument("--no-all", action="store_true", help="Omit --all from ExecStart.")
    parser.add_argument("--print", action="store_true", dest="print_only", help="Print unit file instead of writing it.")
    parser.add_argument("--enable", action="store_true", help="Reload systemd, enable the service, and restart it after writing.")
    args = parser.parse_args(argv)
    if args.check_env_file:
        return _check_env_file_permissions(Path(args.check_env_file))

    try:
        unit = render_teebotus_systemd_unit(
            repo_root=Path(args.repo_root),
            python_executable=args.python,
            service_name=args.service_name,
            env_file=args.env_file,
            channels=args.channels,
            all_instances=not args.no_all,
        )
    except ValueError as exc:
        parser.error(str(exc))
    if args.print_only:
        print(f"# {unit.service_name}")
        print(unit.service_text, end="")
        return 0
    env_path = _env_path(Path(args.repo_root).expanduser().resolve(), args.env_file)
    if _check_env_file_permissions(env_path) != 0:
        return 1
    user_dir = Path.home() / ".config" / "systemd" / "user"
    user_dir.mkdir(parents=True, exist_ok=True)
    target = user_dir / unit.service_name
    _write_unit_file(target, unit.service_text)
    print(f"wrote {target}")
    if args.enable:
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "--user", "enable", unit.service_name], check=True)
        subprocess.run(["systemctl", "--user", "restart", unit.service_name], check=True)
        print(f"enabled {unit.service_name}")
    return 0


def render_teebotus_systemd_unit(
    *,
    repo_root: Path,
    python_executable: str = "",
    service_name: str = "teebotus.service",
    env_file: str = ".env",
    channels: str = DEFAULT_CHANNELS,
    all_instances: bool = True,
) -> TeeBotusSystemdUnit:
    service_name = normalize_service_name(service_name)
    repo_path = repo_root.expanduser()
    _validate_systemd_unit_value(str(repo_path), label="repo root")
    repo = repo_path.resolve()
    if not repo.is_dir():
        raise ValueError("systemd repo root must be an existing directory")
    python_path = _python_path(repo, python_executable)
    env_path = _env_path(repo, env_file)
    repo_value = _systemd_unit_value(str(repo), label="repo root")
    env_value = _systemd_unit_value(str(env_path), label="env file")
    channel_arg = normalize_channels(channels)
    command = [_shell_quote(str(python_path)), "-m", "TeeBotus"]
    if all_instances:
        command.append("--all")
    command.extend(["--channels", _shell_quote(channel_arg)])
    service_text = "\n".join(
        [
            "[Unit]",
            "Description=TeeBotus multi-channel bot",
            "Documentation=https://github.com/H234598/TeeBotus",
            "Wants=network-online.target",
            "PartOf=graphical-session.target",
            "After=graphical-session.target network-online.target",
            "StartLimitIntervalSec=0",
            "",
            "[Service]",
            "Type=simple",
            f"WorkingDirectory={repo_value}",
            f"EnvironmentFile={env_value}",
            "ExecStartPre="
            + _systemd_unit_value(
                " ".join(
                    [
                        _shell_quote(str(python_path)),
                        "-m",
                        "TeeBotus.systemd",
                        "--check-env-file",
                        _shell_quote(str(env_path)),
                    ]
                ),
                label="command line",
            ),
            "ExecStartPre="
            + _systemd_unit_value(
                " ".join(
                    [
                        _shell_quote(str(python_path)),
                        "-m",
                        "TeeBotus.runtime.preflight",
                        "--instances-dir",
                        _shell_quote(str(repo / "instances")),
                        "--channels",
                        _shell_quote(channel_arg),
                        "--env-file",
                        _shell_quote(str(env_path)),
                    ]
                ),
                label="command line",
            ),
            "ExecStart=" + _systemd_unit_value(" ".join(command), label="command line"),
            "Restart=on-failure",
            "RestartPreventExitStatus=78",
            "RestartSec=60s",
            "RestartSteps=5",
            "RestartMaxDelaySec=15min",
            "NoNewPrivileges=true",
            "PrivateTmp=true",
            "",
            "[Install]",
            "WantedBy=graphical-session.target",
            "",
        ]
    )
    return TeeBotusSystemdUnit(service_name=service_name, service_text=service_text)


def _python_path(repo_root: Path, value: str) -> Path | str:
    raw = str(value or "").strip()
    if raw:
        _validate_systemd_unit_value(raw, label="python executable")
        path = Path(raw).expanduser()
        if path.name == raw:
            if raw[0] in SYSTEMD_EXEC_PREFIX_CHARS:
                raise ValueError("systemd python executable must not start with a special ExecStart prefix")
            resolved = shutil.which(raw)
            if resolved is None:
                raise ValueError("systemd python executable was not found or not executable")
            return _absolute_without_symlink_resolution(Path(resolved))
        resolved = _absolute_without_symlink_resolution(path if path.is_absolute() else repo_root / path)
        if not resolved.is_file() or not os.access(resolved, os.X_OK):
            raise ValueError("systemd python executable was not found or not executable")
        return resolved
    for venv_name in (".venv-py313", ".venv"):
        venv_python = repo_root / venv_name / "bin" / "python"
        if venv_python.is_file() and os.access(venv_python, os.X_OK):
            return _absolute_without_symlink_resolution(venv_python)
    fallback = shutil.which("python3")
    if fallback is None:
        raise ValueError("systemd python executable was not found or not executable")
    return _absolute_without_symlink_resolution(Path(fallback))


def _absolute_without_symlink_resolution(path: Path) -> Path:
    return Path(os.path.abspath(os.fspath(path.expanduser())))


def _env_path(repo_root: Path, value: str) -> Path:
    raw = str(value or "").strip() or ".env"
    path = Path(raw).expanduser()
    return _absolute_without_symlink_resolution(path if path.is_absolute() else repo_root / path)


def _check_env_file_permissions(path: Path) -> int:
    try:
        if not path.exists():
            print(f"EnvironmentFile permission check failed for {path}: file does not exist", file=sys.stderr)
            return 1
        if not path.is_file():
            print(f"EnvironmentFile permission check failed for {path}: regular file required", file=sys.stderr)
            return 1
        mode = path.stat().st_mode & 0o777
    except OSError as exc:
        print(f"EnvironmentFile permission check failed for {path}: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if mode & 0o077:
        print(f"EnvironmentFile permission check failed for {path}: mode={mode:03o} expected=600-or-stricter", file=sys.stderr)
        return 1
    if not mode & 0o400 or not os.access(path, os.R_OK):
        print(f"EnvironmentFile permission check failed for {path}: file is not readable", file=sys.stderr)
        return 1
    return 0


def _write_unit_file(path: Path, text: str) -> None:
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def normalize_service_name(value: str) -> str:
    name = str(value or "").strip()
    if not name:
        raise ValueError("systemd service name must not be empty")
    if not name.endswith(".service"):
        name = f"{name}.service"
    allowed = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.@-")
    if any(char not in allowed for char in name):
        raise ValueError("systemd service name contains unsupported characters")
    if not name[0].isalnum():
        raise ValueError("systemd service name must start with an ASCII letter or digit")
    return name


def _systemd_unit_value(value: str, *, label: str) -> str:
    return _validate_systemd_unit_value(value, label=label).replace("%", "%%")


def _validate_systemd_unit_value(value: str, *, label: str) -> str:
    text = str(value)
    if any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise ValueError(f"systemd {label} contains invalid control characters")
    return text


def normalize_channels(value: str) -> str:
    try:
        return ",".join(resolve_channels(env={}, cli_channels=str(value or "")))
    except RuntimeConfigError as exc:
        raise ValueError(f"invalid systemd TeeBotus channels: {exc}") from exc


def _shell_quote(value: str) -> str:
    _validate_systemd_unit_value(value, label="command argument")
    if not value:
        return "''"
    if all(char.isalnum() or char in "@%_+=:,./-" for char in value):
        return value
    return "'" + value.replace("'", "'\\''") + "'"


if __name__ == "__main__":
    raise SystemExit(main())
