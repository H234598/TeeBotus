from __future__ import annotations

import argparse
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from TeeBotus.systemd import (
    _env_path,
    _python_path,
    _shell_quote,
    _systemd_unit_value,
    _validate_systemd_unit_value,
    _write_unit_file,
    normalize_service_name,
)


CANONICAL_INSTANCE = "TeeBotus_Logger"
DEFAULT_SERVICE_NAME = "teebotus-history-provider-v2.service"
DEFAULT_TIMER_NAME = "teebotus-history-provider-v2.timer"
DEFAULT_INSTANCES_DIR = "instances"
DEFAULT_LIMIT = 20
DEFAULT_INTERVAL = "60s"
PROJECT_ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class ProviderV2SystemdUnits:
    service_name: str
    service_text: str
    timer_name: str
    timer_text: str


def render_provider_v2_systemd_units(
    *,
    repo_root: Path,
    python_executable: str = "",
    instances_dir: str = DEFAULT_INSTANCES_DIR,
    instance: str = CANONICAL_INSTANCE,
    limit: int = DEFAULT_LIMIT,
    interval: str = DEFAULT_INTERVAL,
    env_file: str = ".env",
    service_name: str = DEFAULT_SERVICE_NAME,
    timer_name: str = DEFAULT_TIMER_NAME,
) -> ProviderV2SystemdUnits:
    repo = Path(repo_root).expanduser().resolve()
    if not repo.is_dir():
        raise ValueError("provider-v2 systemd repo root must be an existing directory")
    instance = _canonical_instance(instance)
    limit = _positive_int(limit, label="limit")
    interval = _systemd_interval(interval)
    instances_path = _instances_path(repo, instances_dir)
    python_path = _python_path(repo, python_executable)
    env_path = _env_path(repo, env_file)
    service_name = normalize_service_name(service_name)
    timer_name = _timer_name(timer_name)

    command = [
        _shell_quote(str(python_path)),
        "-m",
        "TeeBotus.admin",
        "codex-history",
        "dispatch",
        "--instances-dir",
        _shell_quote(instances_path),
        "--instance",
        _shell_quote(instance),
        "--limit",
        str(limit),
    ]
    service_text = "\n".join(
        [
            "[Unit]",
            "Description=TeeBotus History-Dispatcher provider-v2 transport poller",
            "Documentation=https://github.com/H234598/History-Dispatcher",
            "Wants=network-online.target",
            "After=network-online.target",
            "",
            "[Service]",
            "Type=oneshot",
            f"WorkingDirectory={_systemd_unit_value(str(repo), label='repo root')}",
            f"EnvironmentFile=-{_systemd_unit_value(str(env_path), label='env file')}",
            "Environment=TEEBOTUS_HISTORY_DISPATCHER_MODE=provider_v2",
            "ExecStart=" + _systemd_unit_value(" ".join(command), label="command line"),
            "Nice=10",
            "CPUWeight=10",
            "IOWeight=10",
            "MemoryHigh=256M",
            "MemoryMax=512M",
            "UMask=0077",
            "NoNewPrivileges=true",
            "PrivateTmp=true",
            "",
        ]
    )
    timer_text = "\n".join(
        [
            "[Unit]",
            "Description=Poll TeeBotus History-Dispatcher provider-v2 queue",
            "",
            "[Timer]",
            "OnBootSec=2min",
            f"OnUnitActiveSec={_systemd_unit_value(interval, label='provider-v2 interval')}",
            "RandomizedDelaySec=10s",
            "Persistent=true",
            f"Unit={_systemd_unit_value(service_name, label='provider-v2 service name')}",
            "",
            "[Install]",
            "WantedBy=timers.target",
            "",
        ]
    )
    return ProviderV2SystemdUnits(
        service_name=service_name,
        service_text=service_text,
        timer_name=timer_name,
        timer_text=timer_text,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install or print the optional TeeBotus provider-v2 transport timer.")
    parser.add_argument("--repo-root", default=str(PROJECT_ROOT))
    parser.add_argument("--python", default="")
    parser.add_argument("--instances-dir", default=DEFAULT_INSTANCES_DIR)
    parser.add_argument("--instance", default=CANONICAL_INSTANCE)
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    parser.add_argument("--interval", default=DEFAULT_INTERVAL)
    parser.add_argument("--print", action="store_true", dest="print_only")
    parser.add_argument("--enable", action="store_true")
    args = parser.parse_args(argv)

    try:
        units = render_provider_v2_systemd_units(
            repo_root=Path(args.repo_root),
            python_executable=args.python,
            instances_dir=args.instances_dir,
            instance=args.instance,
            limit=args.limit,
            interval=args.interval,
        )
        if args.enable:
            instances_path = _instances_path(Path(args.repo_root).expanduser().resolve(), args.instances_dir)
            canonical_path = Path(instances_path) / CANONICAL_INSTANCE
            if not canonical_path.is_dir():
                print(f"provider-v2 enable requires canonical instance: {CANONICAL_INSTANCE}", file=sys.stderr)
                return 2
    except ValueError as exc:
        parser.error(str(exc))

    if args.print_only:
        print(f"# {units.service_name}")
        print(units.service_text, end="")
        print(f"# {units.timer_name}")
        print(units.timer_text, end="")
        return 0

    unit_dir = Path.home() / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    _write_unit_file(unit_dir / units.service_name, units.service_text)
    _write_unit_file(unit_dir / units.timer_name, units.timer_text)
    print(f"wrote {unit_dir / units.service_name}")
    print(f"wrote {unit_dir / units.timer_name}")
    if args.enable:
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "--user", "enable", "--now", units.timer_name], check=True)
        print(f"enabled {units.timer_name}")
    return 0


def _canonical_instance(value: str) -> str:
    text = _validate_systemd_unit_value(str(value or "").strip(), label="instance name")
    if text != CANONICAL_INSTANCE:
        raise ValueError(f"provider-v2 requires canonical instance {CANONICAL_INSTANCE}")
    return text


def _instances_path(repo: Path, value: str) -> str:
    raw = _validate_systemd_unit_value(str(value or "").strip() or DEFAULT_INSTANCES_DIR, label="instances dir")
    path = Path(raw).expanduser()
    resolved = path.resolve() if path.is_absolute() else (repo / path).resolve()
    if not resolved.is_dir() and resolved.exists():
        raise ValueError("provider-v2 instances dir must be a directory")
    return str(resolved)


def _positive_int(value: int, *, label: str) -> int:
    number = int(value)
    if number < 1:
        raise ValueError(f"provider-v2 {label} must be >= 1")
    return number


def _systemd_interval(value: str) -> str:
    text = _validate_systemd_unit_value(str(value or "").strip() or DEFAULT_INTERVAL, label="provider-v2 interval")
    if any(char.isspace() for char in text):
        raise ValueError("provider-v2 interval must not contain whitespace")
    return text


def _timer_name(value: str) -> str:
    name = str(value or "").strip()
    if not name:
        raise ValueError("provider-v2 timer name must not be empty")
    if not name.endswith(".timer"):
        name += ".timer"
    allowed = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.@-")
    if any(char not in allowed for char in name) or not name[0].isalnum():
        raise ValueError("provider-v2 timer name is invalid")
    return name


if __name__ == "__main__":
    raise SystemExit(main())
