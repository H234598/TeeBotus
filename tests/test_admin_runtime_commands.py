from __future__ import annotations

import subprocess
import sys

import pytest

from TeeBotus.runtime.admin_commands import ADMIN_RUNTIME_COMMANDS, execute_admin_runtime_command


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("/dispatch", ("{python}", "-m", "TeeBotus.admin", "codex-history", "dispatch", "--instances-dir", "{instances}", "--instance", "Demo", "--dry-run")),
        ("/dispatch_dry_run", ("{python}", "-m", "TeeBotus.admin", "codex-history", "dispatch", "--instances-dir", "{instances}", "--instance", "Demo", "--dry-run")),
        ("/dispatch_senden", ("{python}", "-m", "TeeBotus.admin", "codex-history", "dispatch", "--instances-dir", "{instances}", "--instance", "Demo")),
        ("/codex_report", ("{python}", "-m", "TeeBotus.admin", "codex-history", "report", "--instances-dir", "{instances}", "--instances", "Demo")),
        ("/codex_watch", ("systemctl", "show", "teebotus-codex-history-collector.service", "--property=LoadState,ActiveState,SubState,MainPID,ExecMainStatus", "--no-pager")),
        ("/codex_restart", ("systemctl", "--no-ask-password", "restart", "teebotus-codex-history-collector.service")),
        ("/codex_index", ("{python}", "-m", "TeeBotus.admin", "codex-history", "index", "--instances-dir", "{instances}", "--instance", "Demo")),
        ("/status_auth_report", ("{python}", "-m", "TeeBotus.admin", "status-auth", "report", "--instances-dir", "{instances}", "--instances", "Demo")),
        ("/accounts_report", ("{python}", "-m", "TeeBotus.admin", "accounts", "report", "--instances-dir", "{instances}", "--instances", "Demo")),
        ("/memory_recovery", ("{python}", "-m", "TeeBotus.admin", "memory-recovery", "--instances-dir", "{instances}", "--instances", "Demo")),
        ("/embedding_rebuild", ("{python}", "-m", "TeeBotus.embedding.cli", "--instances-dir", "{instances}", "--instance", "Demo", "memory-rebuild")),
        ("/bibliothekar_status", ("{python}", "-m", "TeeBotus.bibliothekar.cli", "--instances-dir", "{instances}", "--instance", "Demo", "status")),
        ("/benchmarks", ("{python}", "{benchmark}", "--quick")),
        ("/proactive_review", ("{python}", "-m", "TeeBotus.proactive_review", "--instances-dir", "{instances}", "list", "--instance", "Demo")),
    ],
)
def test_admin_runtime_command_uses_fixed_argv(tmp_path, command, expected):
    calls = []

    def runner(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, stdout="fertig\n", stderr="")

    output = execute_admin_runtime_command(
        command=command,
        project_root=tmp_path,
        instance_name="Demo",
        process_runner=runner,
    )

    argv, kwargs = calls[0]
    replacements = {
        "{python}": sys.executable,
        "{instances}": str(tmp_path / "instances"),
        "{benchmark}": str(tmp_path / "scripts" / "run_benchmarks.py"),
    }
    assert argv == [replacements.get(token, token) for token in expected]
    assert kwargs["shell"] is False
    assert kwargs["cwd"] == tmp_path
    assert output == "fertig"


def test_admin_runtime_commands_match_help_catalog():
    assert ADMIN_RUNTIME_COMMANDS == {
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


def test_admin_runtime_command_reports_process_failure(tmp_path):
    def runner(argv, **_kwargs):
        return subprocess.CompletedProcess(argv, 3, stdout="", stderr="kaputt\n")

    output = execute_admin_runtime_command(
        command="/accounts_report",
        project_root=tmp_path,
        instance_name="Demo",
        process_runner=runner,
    )

    assert output == "Adminbefehl fehlgeschlagen (Exit 3):\nkaputt"


def test_admin_runtime_command_rejects_unknown_command_without_process(tmp_path):
    def runner(*_args, **_kwargs):
        raise AssertionError("process started")

    assert (
        execute_admin_runtime_command(
            command="/nicht_erlaubt",
            project_root=tmp_path,
            instance_name="Demo",
            process_runner=runner,
        )
        is None
    )
