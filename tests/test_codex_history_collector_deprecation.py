from __future__ import annotations

from pathlib import Path

from TeeBotus.admin.codex_history import _history_dispatcher_mode, main as codex_history_main
from TeeBotus.codex_history_systemd import main as collector_systemd_main
from TeeBotus.runtime.accounts import StaticSecretProvider


def test_old_collector_print_is_inert_and_contains_no_runnable_watch(tmp_path: Path, capsys) -> None:
    result = collector_systemd_main(["--repo-root", str(tmp_path), "--print"])
    output = capsys.readouterr().out

    assert result == 0
    assert "RefuseManualStart=yes" in output
    assert "ConditionPathExists=/run/teebotus/history-dispatcher-collector-disabled" in output
    assert "ExecStart=/usr/bin/false" in output
    assert "# Historical command (disabled): python -m TeeBotus.admin codex-history watch" in output
    assert "ExecStart=/usr/bin/python3 -m TeeBotus.admin codex-history watch" not in output


def test_old_collector_enable_is_refused_before_writing(tmp_path: Path, capsys) -> None:
    system_dir = tmp_path / "system"
    result = collector_systemd_main(["--repo-root", str(tmp_path), "--system-dir", str(system_dir), "--enable"])

    assert result == 2
    assert capsys.readouterr().err.strip() == "collector_moved_to_history_dispatcher"
    assert not system_dir.exists()


def test_follow_watch_is_refused_with_migration_reason(tmp_path: Path, capsys) -> None:
    result = codex_history_main(["watch", "--follow", "--instances-dir", str(tmp_path)])

    assert result == 2
    assert capsys.readouterr().err.strip() == "collector_moved_to_history_dispatcher"


def test_once_watch_is_refused_with_migration_reason(tmp_path: Path, capsys) -> None:
    result = codex_history_main(["watch", "--once", "--instances-dir", str(tmp_path)])

    assert result == 2
    assert capsys.readouterr().err.strip() == "collector_moved_to_history_dispatcher"


def test_bounded_watch_is_refused_with_migration_reason(tmp_path: Path, capsys) -> None:
    result = codex_history_main(["watch", "--max-iterations", "1", "--instances-dir", str(tmp_path)])

    assert result == 2
    assert capsys.readouterr().err.strip() == "collector_moved_to_history_dispatcher"


def test_report_and_dispatch_commands_remain_available(tmp_path: Path, capsys) -> None:
    provider = StaticSecretProvider(b"r" * 32)
    report_result = codex_history_main(["report", "--instances-dir", str(tmp_path), "--format", "json"], provider=provider)
    assert report_result == 0
    capsys.readouterr()
    dispatch_result = codex_history_main(
        ["dispatch", "--instances-dir", str(tmp_path), "--dry-run", "--format", "json"],
        provider=provider,
    )

    assert dispatch_result == 0
    assert '"dry_run": true' in capsys.readouterr().out


def test_deprecated_modes_emit_status_warning(caplog) -> None:
    import logging

    with caplog.at_level(logging.WARNING, logger="TeeBotus.admin.codex_history"):
        for mode in ("legacy", "shadow", "bridge"):
            assert _history_dispatcher_mode({"TEEBOTUS_HISTORY_DISPATCHER_MODE": mode}) == mode

    assert sum("deprecated History-Dispatcher mode" in record.message for record in caplog.records) >= 3
