from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

ADMIN_COMMAND_OUTPUT_LIMIT = 3600
CODEX_HISTORY_SERVICE = "teebotus-codex-history-collector.service"

ADMIN_RUNTIME_COMMANDS = frozenset(
    {
        "/dispatch",
        "/dispatch_dry_run",
        "/dispatch_senden",
        "/codex_report",
        "/codex_watch",
        "/codex_restart",
        "/codex_index",
        "/status_auth_report",
        "/accounts_report",
        "/memory_recovery",
        "/embedding_rebuild",
        "/bibliothekar_status",
        "/benchmarks",
        "/proactive_review",
    }
)

ProcessRunner = Callable[..., subprocess.CompletedProcess[str]]


def execute_admin_runtime_command(
    *,
    command: str,
    project_root: str | Path,
    instance_name: str,
    process_runner: ProcessRunner | None = None,
) -> str | None:
    normalized_command = str(command or "").strip().casefold()
    if normalized_command not in ADMIN_RUNTIME_COMMANDS:
        return None
    root = Path(project_root)
    argv = _admin_command_argv(normalized_command, root, str(instance_name or "").strip())
    timeout = 900 if normalized_command in {"/benchmarks", "/embedding_rebuild"} else 120
    try:
        result = (process_runner or subprocess.run)(
            argv,
            cwd=root,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        return f"Adminbefehl nach {timeout}s abgebrochen."
    except OSError as exc:
        return f"Adminbefehl konnte nicht gestartet werden: {type(exc).__name__}: {exc}"
    output = _process_output(result.stdout, result.stderr)
    if result.returncode != 0:
        detail = output or "Kein Prozess-Output."
        return _limit_output(f"Adminbefehl fehlgeschlagen (Exit {result.returncode}):\n{detail}")
    return _limit_output(output or f"{normalized_command[1:]} erfolgreich ausgefuehrt.")


def _admin_command_argv(command: str, root: Path, instance_name: str) -> list[str]:
    python = sys.executable
    instances_dir = str(root / "instances")
    history = [python, "-m", "TeeBotus.admin", "codex-history"]
    if command in {"/dispatch", "/dispatch_dry_run"}:
        return [*history, "dispatch", "--instances-dir", instances_dir, "--instance", instance_name, "--dry-run"]
    if command == "/dispatch_senden":
        return [*history, "dispatch", "--instances-dir", instances_dir, "--instance", instance_name]
    if command == "/codex_report":
        return [*history, "report", "--instances-dir", instances_dir, "--instances", instance_name]
    if command == "/codex_index":
        return [*history, "index", "--instances-dir", instances_dir, "--instance", instance_name]
    if command == "/codex_watch":
        return [
            "systemctl",
            "show",
            CODEX_HISTORY_SERVICE,
            "--property=LoadState,ActiveState,SubState,MainPID,ExecMainStatus",
            "--no-pager",
        ]
    if command == "/codex_restart":
        return ["systemctl", "--no-ask-password", "restart", CODEX_HISTORY_SERVICE]
    if command == "/status_auth_report":
        return [python, "-m", "TeeBotus.admin", "status-auth", "report", "--instances-dir", instances_dir, "--instances", instance_name]
    if command == "/accounts_report":
        return [python, "-m", "TeeBotus.admin", "accounts", "report", "--instances-dir", instances_dir, "--instances", instance_name]
    if command == "/memory_recovery":
        return [python, "-m", "TeeBotus.admin", "memory-recovery", "--instances-dir", instances_dir, "--instances", instance_name]
    if command == "/embedding_rebuild":
        return [python, "-m", "TeeBotus.embedding.cli", "--instances-dir", instances_dir, "--instance", instance_name, "memory-rebuild"]
    if command == "/bibliothekar_status":
        return [python, "-m", "TeeBotus.bibliothekar.cli", "--instances-dir", instances_dir, "--instance", instance_name, "status"]
    if command == "/benchmarks":
        return [python, str(root / "scripts" / "run_benchmarks.py"), "--quick"]
    return [python, "-m", "TeeBotus.proactive_review", "--instances-dir", instances_dir, "list", "--instance", instance_name]


def _process_output(stdout: str | None, stderr: str | None) -> str:
    return "\n".join(part.strip() for part in (stdout or "", stderr or "") if part.strip())


def _limit_output(output: str, limit: int = ADMIN_COMMAND_OUTPUT_LIMIT) -> str:
    text = str(output or "").strip()
    if len(text) <= limit:
        return text
    marker = "\n\n... Output gekuerzt ...\n\n"
    remaining = max(0, limit - len(marker))
    head = remaining * 2 // 3
    return f"{text[:head]}{marker}{text[-(remaining - head):]}"


__all__: Sequence[str] = ("ADMIN_RUNTIME_COMMANDS", "execute_admin_runtime_command")
