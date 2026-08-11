from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from TeeBotus.instructions import load_instructions
from TeeBotus.runtime.config import RuntimeConfigError, resolve_channels
from TeeBotus.runtime.proactive_scheduler import DEFAULT_CONFIG_PATH, SchedulerConfig, load_scheduler_config

PROJECT_ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class ProactiveSystemdUnit:
    service_name: str
    timer_name: str
    service_text: str
    timer_text: str


@dataclass(frozen=True)
class ProactiveSchedulerSystemdUnits:
    service_name: str
    timer_name: str
    service_text: str
    timer_text: str


@dataclass(frozen=True)
class ProactivePressureSystemdUnit:
    service_name: str
    service_text: str


@dataclass(frozen=True)
class ProactiveRetrySystemdUnits:
    service_name: str
    timer_name: str
    service_text: str
    timer_text: str


def render_proactive_retry_units(
    *,
    repo_root: Path,
    instances_dir: str,
    channels: str,
    env_file: str = ".env",
    config_path: Path | str | None = None,
    config: SchedulerConfig | None = None,
) -> ProactiveRetrySystemdUnits:
    if config is not None and config_path is not None:
        raise ValueError("pass either config or config_path, not both")
    resolved_config_path = Path(config_path or DEFAULT_CONFIG_PATH).expanduser().resolve()
    resolved_config = config or load_scheduler_config(resolved_config_path)
    repo = repo_root.expanduser().resolve()
    python_path = _scheduler_python(repo)
    instances_path = Path(instances_dir)
    instances_arg = str(instances_path.resolve() if instances_path.is_absolute() else (repo / instances_path).resolve())
    env_path = Path(env_file).expanduser()
    env_arg = str(env_path.resolve() if env_path.is_absolute() else (repo / env_path).resolve())
    repo_value = _systemd_unit_value(str(repo), label="repo root")
    env_value = _systemd_unit_value(env_arg, label="env file")
    try:
        channel_arg = ",".join(resolve_channels(env={}, cli_channels=str(channels)))
    except RuntimeConfigError as exc:
        raise ValueError(f"invalid retry channels: {exc}") from exc
    preflight_command = " ".join(
        [
            _shell_quote(str(python_path)),
            "-m",
            "TeeBotus.runtime.preflight",
            "--instances-dir",
            _shell_quote(instances_arg),
            "--channels",
            _shell_quote(channel_arg),
            "--env-file",
            _shell_quote(env_arg),
        ]
    )
    service_text = "\n".join(
        [
            "[Unit]",
            "Description=TeeBotus failed-bot retry preflight",
            "After=default.target",
            "",
            "[Service]",
            "Type=oneshot",
            "UMask=0077",
            "NoNewPrivileges=true",
            "PrivateTmp=true",
            f"WorkingDirectory={repo_value}",
            f"EnvironmentFile=-{env_value}",
            "ExecCondition=systemctl --user is-failed teebotus.service",
            f"ExecStartPre={_systemd_unit_value(preflight_command, label='command line')}",
            "ExecStart=systemctl --user start teebotus.service",
            "RestartPreventExitStatus=78",
            "",
        ]
    )
    timer_text = "\n".join(
        [
            "[Unit]",
            "Description=Retry TeeBotus after transient startup failure",
            "",
            "[Timer]",
            "OnBootSec=2min",
            "RandomizedDelaySec=8min",
            f"OnUnitInactiveSec={_systemd_duration(resolved_config.retry_interval_seconds)}",
            "Persistent=true",
            "Unit=teebotus-proactive-retry.service",
            "",
            "[Install]",
            "WantedBy=timers.target",
            "",
        ]
    )
    return ProactiveRetrySystemdUnits(
        service_name="teebotus-proactive-retry.service",
        timer_name="teebotus-proactive-retry.timer",
        service_text=service_text,
        timer_text=timer_text,
    )


def render_proactive_scheduler_units(
    *,
    repo_root: Path,
    instances_dir: str,
    config_path: Path | str | None = None,
    config: SchedulerConfig | None = None,
) -> ProactiveSchedulerSystemdUnits:
    """Render one generic scheduler service/timer from typed config."""

    if config is not None and config_path is not None:
        raise ValueError("pass either config or config_path, not both")
    resolved_config_path = Path(config_path or DEFAULT_CONFIG_PATH).expanduser().resolve()
    resolved_config = config or load_scheduler_config(resolved_config_path)
    repo = repo_root.expanduser().resolve()
    python_path = _scheduler_python(repo)
    instances_path = Path(instances_dir)
    instances_arg = str(instances_path.resolve() if instances_path.is_absolute() else (repo / instances_path).resolve())
    repo_value = _systemd_unit_value(str(repo), label="repo root")
    env_value = _systemd_unit_value(str(repo / ".env"), label="env file")
    instances_arg = _validate_systemd_unit_value(instances_arg, label="instances dir")
    config_arg = _validate_systemd_unit_value(str(resolved_config_path), label="scheduler config")
    command = " ".join(
        [
            _shell_quote(str(python_path)),
            "-m",
            "TeeBotus.proactive_scheduler_runtime",
            "--instances-dir",
            _shell_quote(instances_arg),
            "--config",
            _shell_quote(config_arg),
        ]
    )
    service_text = "\n".join(
        [
            "[Unit]",
            "Description=TeeBotus generic proactive scheduler",
            "After=default.target teebotus-proactive-pressure.service",
            "Wants=teebotus-proactive-pressure.service",
            "",
            "[Service]",
            "Type=oneshot",
            "UMask=0077",
            "NoNewPrivileges=true",
            "PrivateTmp=true",
            f"WorkingDirectory={repo_value}",
            f"EnvironmentFile=-{env_value}",
            f"ExecStart={_systemd_unit_value(command, label='command line')}",
            f"CPUAffinity={' '.join(str(cpu) for cpu in resolved_config.cpu_affinity)}",
            f"Nice={resolved_config.nice}",
            f"CPUWeight={resolved_config.cpu_weight}",
            f"IOWeight={resolved_config.io_weight}",
            "IOSchedulingClass=idle",
            f"TimeoutStartSec={_systemd_duration(resolved_config.runtime_max_seconds)}",
            "",
        ]
    )
    timer_text = "\n".join(
        [
            "[Unit]",
            "Description=Run TeeBotus generic proactive scheduler",
            "",
            "[Timer]",
            "OnBootSec=2min",
            "RandomizedDelaySec=8min",
            f"OnUnitInactiveSec={_systemd_duration(resolved_config.fast_interval_seconds)}",
            "Persistent=true",
            "Unit=teebotus-proactive.service",
            "",
            "[Install]",
            "WantedBy=timers.target",
            "",
        ]
    )
    return ProactiveSchedulerSystemdUnits(
        service_name="teebotus-proactive.service",
        timer_name="teebotus-proactive.timer",
        service_text=service_text,
        timer_text=timer_text,
    )


def render_proactive_pressure_unit(
    *,
    repo_root: Path,
    config_path: Path | str | None = None,
    config: SchedulerConfig | None = None,
) -> ProactivePressureSystemdUnit:
    """Render the low-cost persistent sampler used by the generic scheduler."""

    if config is not None and config_path is not None:
        raise ValueError("pass either config or config_path, not both")
    resolved_config_path = Path(config_path or DEFAULT_CONFIG_PATH).expanduser().resolve()
    resolved_config = config or load_scheduler_config(resolved_config_path)
    repo = repo_root.expanduser().resolve()
    python_path = _scheduler_python(repo)
    repo_value = _systemd_unit_value(str(repo), label="repo root")
    env_value = _systemd_unit_value(str(repo / ".env"), label="env file")
    config_arg = _validate_systemd_unit_value(str(resolved_config_path), label="scheduler config")
    command = " ".join(
        [
            _shell_quote(str(python_path)),
            "-m",
            "TeeBotus.runtime.proactive_pressure",
            "--config",
            _shell_quote(config_arg),
        ]
    )
    service_text = "\n".join(
        [
            "[Unit]",
            "Description=TeeBotus proactive pressure sampler",
            "After=default.target",
            "",
            "[Service]",
            "Type=simple",
            "UMask=0077",
            "NoNewPrivileges=true",
            "PrivateTmp=true",
            f"WorkingDirectory={repo_value}",
            f"EnvironmentFile=-{env_value}",
            f"ExecStart={_systemd_unit_value(command, label='command line')}",
            f"CPUAffinity={' '.join(str(cpu) for cpu in resolved_config.cpu_affinity)}",
            f"Nice={resolved_config.nice}",
            f"CPUWeight={resolved_config.cpu_weight}",
            f"IOWeight={resolved_config.io_weight}",
            "Restart=on-failure",
            "RestartSec=10s",
            "",
            "[Install]",
            "WantedBy=default.target",
            "",
        ]
    )
    return ProactivePressureSystemdUnit("teebotus-proactive-pressure.service", service_text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install or print TeeBotus proactive-agent user systemd units.")
    parser.add_argument("--repo-root", default=str(PROJECT_ROOT), help="TeeBotus repository root used as WorkingDirectory.")
    parser.add_argument("--instances-dir", default="instances", help="Instances directory passed to TeeBotus.proactive.")
    parser.add_argument("--instance", default="Depressionsbot", help="Instance name for the proactive scheduler.")
    parser.add_argument("--interval", default="5min", help="systemd OnUnitActiveSec interval.")
    parser.add_argument("--generic", action="store_true", help="Render/install generic scheduler and retry units.")
    parser.add_argument("--config", default=None, help="Central scheduler JSON path for --generic.")
    parser.add_argument("--channels", default="telegram,signal", help="Channels for generic retry preflight.")
    planner_group = parser.add_mutually_exclusive_group()
    planner_group.add_argument(
        "--llm-plan",
        action="store_const",
        dest="planner",
        const="llm",
        help="Include --llm-plan instead of the default --tool-plan.",
    )
    planner_group.add_argument(
        "--tool-plan",
        action="store_const",
        dest="planner",
        const="tool",
        help="Include --tool-plan. This is the default for the Depressionsbot proactive scheduler.",
    )
    planner_group.add_argument("--no-model-plan", action="store_const", dest="planner", const="none", help="Disable model planning and keep only the local reflection planner.")
    parser.set_defaults(planner="auto")
    parser.add_argument("--print", action="store_true", dest="print_only", help="Print unit files instead of writing them.")
    parser.add_argument("--enable", action="store_true", help="Run systemctl --user daemon-reload and enable --now the timer after writing.")
    args = parser.parse_args(argv)
    repo_root = Path(args.repo_root)
    if args.generic:
        try:
            scheduler_units = render_proactive_scheduler_units(
                repo_root=repo_root,
                instances_dir=args.instances_dir,
                config_path=args.config,
            )
            retry_units = render_proactive_retry_units(
                repo_root=repo_root,
                instances_dir=args.instances_dir,
                channels=args.channels,
                config_path=args.config,
            )
            pressure_unit = render_proactive_pressure_unit(
                repo_root=repo_root,
                config_path=args.config,
            )
        except ValueError as exc:
            parser.error(str(exc))
        if args.print_only:
            print(f"# {pressure_unit.service_name}")
            print(pressure_unit.service_text, end="")
            for generic_unit in (scheduler_units, retry_units):
                print(f"# {generic_unit.service_name}")
                print(generic_unit.service_text, end="")
                print(f"\n# {generic_unit.timer_name}")
                print(generic_unit.timer_text, end="")
            return 0
        user_dir = Path.home() / ".config" / "systemd" / "user"
        user_dir.mkdir(parents=True, exist_ok=True)
        pressure_path = user_dir / pressure_unit.service_name
        _write_unit_file(pressure_path, pressure_unit.service_text)
        print(f"wrote {pressure_path}")
        for generic_unit in (scheduler_units, retry_units):
            service_path = user_dir / generic_unit.service_name
            timer_path = user_dir / generic_unit.timer_name
            _write_unit_file(service_path, generic_unit.service_text)
            _write_unit_file(timer_path, generic_unit.timer_text)
            print(f"wrote {service_path}")
            print(f"wrote {timer_path}")
        if args.enable:
            subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
            subprocess.run(["systemctl", "--user", "enable", "--now", pressure_unit.service_name], check=True)
            for generic_unit in (scheduler_units, retry_units):
                subprocess.run(["systemctl", "--user", "enable", "--now", generic_unit.timer_name], check=True)
            print("enabled generic proactive scheduler and retry timers")
        return 0
    try:
        planner = args.planner
        if planner == "auto":
            planner = _planner_from_instance_instructions(
                repo_root=repo_root,
                instances_dir=args.instances_dir,
                instance_name=args.instance,
            )
        unit = render_proactive_systemd_unit(
            repo_root=repo_root,
            instances_dir=args.instances_dir,
            instance_name=args.instance,
            interval=args.interval,
            llm_plan=planner == "llm",
            tool_plan=planner == "tool",
        )
    except ValueError as exc:
        parser.error(str(exc))
    if args.print_only:
        print(f"# {unit.service_name}")
        print(unit.service_text, end="")
        print(f"\n# {unit.timer_name}")
        print(unit.timer_text, end="")
        return 0
    user_dir = Path.home() / ".config" / "systemd" / "user"
    user_dir.mkdir(parents=True, exist_ok=True)
    _write_unit_file(user_dir / unit.service_name, unit.service_text)
    _write_unit_file(user_dir / unit.timer_name, unit.timer_text)
    print(f"wrote {user_dir / unit.service_name}")
    print(f"wrote {user_dir / unit.timer_name}")
    if args.enable:
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "--user", "enable", "--now", unit.timer_name], check=True)
        print(f"enabled {unit.timer_name}")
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


def _scheduler_python(repo_root: Path) -> Path:
    for venv_name in (".venv-py313", ".venv"):
        candidate = repo_root / venv_name / "bin" / "python"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return Path(os.path.abspath(candidate))
    resolved = shutil.which("python3")
    if resolved is None:
        raise ValueError("python3 was not found for proactive scheduler unit")
    return Path(os.path.abspath(resolved))


def render_proactive_systemd_unit(
    *,
    repo_root: Path,
    instances_dir: str,
    instance_name: str,
    interval: str,
    llm_plan: bool = False,
    tool_plan: bool = True,
) -> ProactiveSystemdUnit:
    if llm_plan and tool_plan:
        raise ValueError("llm_plan and tool_plan are mutually exclusive")
    instance_name = _instance_name(instance_name)
    safe_instance = _systemd_instance_token(instance_name)
    service_name = f"teebotus-proactive-{safe_instance}.service"
    timer_name = f"teebotus-proactive-{safe_instance}.timer"
    repo = repo_root.expanduser().resolve()
    python_path = _scheduler_python(repo)
    instances_arg = str((repo / instances_dir).resolve()) if not Path(instances_dir).is_absolute() else str(Path(instances_dir).resolve())
    repo_value = _systemd_unit_value(str(repo), label="repo root")
    env_value = _systemd_unit_value(str(repo / ".env"), label="env file")
    instances_arg = _validate_systemd_unit_value(instances_arg, label="instances dir")
    command = [
        _shell_quote(str(python_path)),
        "-m",
        "TeeBotus.proactive",
        "--instances-dir",
        _shell_quote(instances_arg),
        _shell_quote(f"--instance={instance_name}"),
        "--dispatch",
        "--plan",
    ]
    if llm_plan:
        command.append("--llm-plan")
    if tool_plan:
        command.append("--tool-plan")
    service_text = "\n".join(
        [
            "[Unit]",
            f"Description={_systemd_unit_value(f'TeeBotus proactive agent cycle for {instance_name}', label='description')}",
            "Documentation=https://github.com/H234598/TeeBotus",
            "",
            "[Service]",
            "Type=oneshot",
            "UMask=0077",
            "NoNewPrivileges=true",
            "PrivateTmp=true",
            f"WorkingDirectory={repo_value}",
            f"EnvironmentFile=-{env_value}",
            "ExecStart=" + _systemd_unit_value(" ".join(command), label="command line"),
            "",
        ]
    )
    timer_text = "\n".join(
        [
            "[Unit]",
            f"Description={_systemd_unit_value(f'Run TeeBotus proactive agent cycle for {instance_name}', label='description')}",
            "",
            "[Timer]",
            "OnBootSec=5min",
            f"OnUnitActiveSec={_systemd_interval(interval)}",
            "Persistent=true",
            f"Unit={service_name}",
            "",
            "[Install]",
            "WantedBy=timers.target",
            "",
        ]
    )
    return ProactiveSystemdUnit(service_name, timer_name, service_text, timer_text)


def _systemd_instance_token(instance_name: str) -> str:
    raw = str(instance_name or "").strip()
    token = "".join(char.casefold() if char.isalnum() else "-" for char in raw)
    token = "-".join(part for part in token.split("-") if part)
    if not token:
        raise ValueError("systemd instance name must contain at least one alphanumeric character")
    if raw.casefold() == token:
        return token
    digest = hashlib.blake2s(raw.encode("utf-8"), digest_size=4).hexdigest()
    return f"{token}-{digest}"


def _instance_name(value: str) -> str:
    text = _validate_systemd_unit_value(str(value or "").strip(), label="instance name")
    if not text:
        raise ValueError("systemd instance name must not be empty")
    if text in {".", ".."} or "/" in text or "\\" in text:
        raise ValueError("systemd instance name must be a single path segment")
    return text


def _systemd_interval(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        return "5min"
    if any(char.isspace() for char in text):
        raise ValueError("systemd interval must not contain whitespace")
    return text


def _systemd_duration(seconds: int) -> str:
    if seconds <= 0:
        raise ValueError("systemd duration must be positive")
    if seconds % 60 == 0:
        return f"{seconds // 60}min"
    return f"{seconds}s"


def _systemd_unit_value(value: str, *, label: str) -> str:
    return _validate_systemd_unit_value(value, label=label).replace("%", "%%")


def _validate_systemd_unit_value(value: str, *, label: str) -> str:
    text = str(value)
    if any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise ValueError(f"systemd {label} contains invalid control characters")
    return text


def _shell_quote(value: str) -> str:
    _validate_systemd_unit_value(value, label="command argument")
    if not value:
        return "''"
    if all(char.isalnum() or char in "@%_+=:,./-" for char in value):
        return value
    return "'" + value.replace("'", "'\\''") + "'"


def _planner_from_instance_instructions(*, repo_root: Path, instances_dir: str, instance_name: str) -> str:
    repo = repo_root.expanduser().resolve()
    instance_name = _instance_name(instance_name)
    instances_path = Path(instances_dir)
    if not instances_path.is_absolute():
        instances_path = repo / instances_path
    instruction_path = instances_path / instance_name / "Bot_Verhalten.md"
    instructions = load_instructions(instruction_path)
    planner = str(instructions.proactive_model_planner or "").strip().casefold()
    if planner in {"llm", "tool", "none"}:
        return planner
    return "tool"


if __name__ == "__main__":
    raise SystemExit(main())
