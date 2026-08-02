from __future__ import annotations

import shlex
import shutil
import subprocess
from pathlib import Path

import TeeBotus.codex_history_systemd as codex_history_systemd_module
from TeeBotus.codex_history_systemd import (
    main,
    render_codex_history_collector_timer_units,
    render_codex_history_index_systemd_units,
    render_codex_history_systemd_unit,
)


def _exec_start_args(service_text: str) -> list[str]:
    for line in service_text.splitlines():
        if line.startswith("ExecStart="):
            return shlex.split(line.removeprefix("ExecStart="))
    raise AssertionError("missing ExecStart line")


def _option_values(args: list[str], option: str) -> list[str]:
    values: list[str] = []
    for index, value in enumerate(args[:-1]):
        if value == option:
            values.append(args[index + 1])
    return values


def _default_python() -> Path:
    python = shutil.which("python3")
    assert python is not None
    return Path(python)


def test_render_codex_history_systemd_unit_matches_plan_shape(tmp_path: Path) -> None:
    unit = render_codex_history_systemd_unit(repo_root=tmp_path)

    assert unit.service_name == "teebotus-codex-history-collector.service"
    assert "Description=TeeBotus Codex history collector" in unit.service_text
    assert "User=root" in unit.service_text
    assert f"WorkingDirectory={tmp_path.resolve()}" in unit.service_text
    assert f"EnvironmentFile=-{tmp_path.resolve() / '.env'}" in unit.service_text
    assert f"ExecStart={_default_python()} -m TeeBotus.admin codex-history watch" in unit.service_text
    assert f"--instances-dir {tmp_path.resolve() / 'instances'}" in unit.service_text
    assert "--follow" in unit.service_text
    assert "--event-mode auto" in unit.service_text
    assert "--poll-interval 300" in unit.service_text
    assert "--max-iterations" not in unit.service_text
    assert "--limit 1000" in unit.service_text
    assert "--post-index" in unit.service_text
    assert "--dispatch" in unit.service_text
    assert "--dispatch-limit 0" in unit.service_text
    assert "--post-index-qdrant" not in unit.service_text
    assert "--once" not in unit.service_text
    assert "Restart=on-failure" in unit.service_text
    assert "RestartSec=5s" in unit.service_text
    assert "UMask=0077" in unit.service_text
    assert "NoNewPrivileges=true" in unit.service_text
    assert "PrivateTmp=true" in unit.service_text
    assert "WantedBy=multi-user.target" in unit.service_text


def test_render_codex_history_systemd_unit_root_collector_uses_dynamic_agent_root(
    tmp_path: Path, monkeypatch
) -> None:
    owner_home = tmp_path / "owner"
    (owner_home / ".codex" / "sessions").mkdir(parents=True)
    (owner_home / ".codex-agents" / "a1" / "sessions").mkdir(parents=True)
    (owner_home / ".codex-agents" / "a2" / "sessions").mkdir(parents=True)
    (owner_home / ".codex-agents" / "b90" / "sessions").mkdir(parents=True)
    (owner_home / ".codex-agents" / "without-sessions").mkdir(parents=True)
    monkeypatch.setattr(codex_history_systemd_module, "_home_from_repo_root", lambda _repo: owner_home)

    unit = render_codex_history_systemd_unit(repo_root=tmp_path)
    roots = _option_values(_exec_start_args(unit.service_text), "--sessions-root")

    assert roots == [
        str(owner_home / ".codex" / "sessions"),
        str(owner_home / ".codex-agents"),
    ]


def test_render_codex_history_systemd_unit_can_target_instance_and_session_roots(tmp_path: Path) -> None:
    unit = render_codex_history_systemd_unit(
        repo_root=tmp_path,
        instances_dir="instances",
        instance="Depressionsbot",
        sessions_roots=(tmp_path / "sessions", tmp_path / "agents" / "a1" / ".codex" / "sessions"),
        restart_sec="30s",
        python_executable="/usr/bin/python3",
        limit=250,
        event_mode="snapshot",
        poll_interval_seconds=2.5,
    )

    assert "ExecStart=/usr/bin/python3 -m TeeBotus.admin codex-history watch" in unit.service_text
    assert "--instance=Depressionsbot" in unit.service_text
    assert f"--sessions-root {tmp_path / 'sessions'}" in unit.service_text
    assert f"--sessions-root {tmp_path / 'agents' / 'a1' / '.codex' / 'sessions'}" in unit.service_text
    assert "--event-mode snapshot" in unit.service_text
    assert "--poll-interval 2.5" in unit.service_text
    assert "--limit 250" in unit.service_text
    assert "RestartSec=30s" in unit.service_text


def test_render_codex_history_systemd_unit_deduplicates_session_roots(tmp_path: Path) -> None:
    unit = render_codex_history_systemd_unit(
        repo_root=tmp_path,
        run_user="",
        sessions_roots=("sessions", tmp_path / "sessions", "./sessions"),
    )

    roots = _option_values(_exec_start_args(unit.service_text), "--sessions-root")

    assert roots == [str((tmp_path / "sessions").resolve())]


def test_render_codex_history_systemd_unit_can_disable_post_index(tmp_path: Path) -> None:
    unit = render_codex_history_systemd_unit(repo_root=tmp_path, post_index=False)

    assert "--post-index" not in unit.service_text
    assert "--post-index-qdrant" not in unit.service_text


def test_render_codex_history_systemd_unit_can_enable_qdrant_post_index(tmp_path: Path) -> None:
    unit = render_codex_history_systemd_unit(
        repo_root=tmp_path,
        post_index_qdrant=True,
        post_index_qdrant_url="http://127.0.0.1:6333",
        post_index_qdrant_dry_run=True,
        post_index_qdrant_ensure=True,
    )

    assert "--post-index" in unit.service_text
    assert "--post-index-qdrant" in unit.service_text
    assert "--post-index-qdrant-url http://127.0.0.1:6333" in unit.service_text
    assert "--post-index-qdrant-dry-run" in unit.service_text
    assert "--post-index-qdrant-ensure" in unit.service_text


def test_render_codex_history_index_systemd_units_builds_low_priority_timer(tmp_path: Path) -> None:
    units = render_codex_history_index_systemd_units(
        repo_root=tmp_path,
        python_executable="/usr/bin/python3",
        instances_dir="instances",
        instance="Depressionsbot",
        interval="4h",
        randomized_delay="20min",
        repo="TeeBotus",
        limit=25,
        qdrant_url="http://127.0.0.1:6333",
    )

    assert units.service_name == "teebotus-codex-history-index.service"
    assert units.timer_name == "teebotus-codex-history-index.timer"
    assert "Type=oneshot" in units.service_text
    assert "User=root" in units.service_text
    assert "Nice=10" in units.service_text
    assert "IOSchedulingClass=best-effort" in units.service_text
    assert "IOSchedulingPriority=7" in units.service_text
    assert "CPUWeight=10" in units.service_text
    assert "IOWeight=10" in units.service_text
    assert "ExecStart=/usr/bin/python3 -m TeeBotus.admin codex-history index" in units.service_text
    assert f"--instances-dir {tmp_path.resolve() / 'instances'}" in units.service_text
    assert "--instance=Depressionsbot" in units.service_text
    assert "--qdrant" in units.service_text
    assert "--qdrant-ensure" in units.service_text
    assert "--repo TeeBotus" in units.service_text
    assert "--limit 25" in units.service_text
    assert "--qdrant-url http://127.0.0.1:6333" in units.service_text
    assert "--categorize" not in units.service_text
    assert "OnBootSec=5min" in units.timer_text
    assert "OnUnitActiveSec=4h" in units.timer_text
    assert "RandomizedDelaySec=20min" in units.timer_text
    assert "Persistent=true" in units.timer_text
    assert "Unit=teebotus-codex-history-index.service" in units.timer_text
    assert "WantedBy=timers.target" in units.timer_text


def test_render_codex_history_collector_timer_units_builds_bounded_oneshot(tmp_path: Path) -> None:
    units = render_codex_history_collector_timer_units(
        repo_root=tmp_path,
        python_executable="/usr/bin/python3",
        run_user="",
        sessions_roots=(tmp_path / "sessions",),
        interval="5min",
        event_mode="snapshot",
        poll_interval_seconds=0,
    )

    assert units.service_name == "teebotus-codex-history-collector-scan.service"
    assert units.timer_name == "teebotus-codex-history-collector.timer"
    assert "Type=oneshot" in units.service_text
    assert "User=" not in units.service_text
    assert "ExecStart=/usr/bin/python3 -m TeeBotus.admin codex-history watch" in units.service_text
    assert "--once" in units.service_text
    assert "--follow" not in units.service_text
    assert "--max-iterations" not in units.service_text
    assert "--event-mode snapshot" in units.service_text
    assert "--poll-interval 0" in units.service_text
    assert "--limit 1000" in units.service_text
    assert f"--sessions-root {tmp_path / 'sessions'}" in units.service_text
    assert "--dispatch" in units.service_text
    assert "--dispatch-limit 0" in units.service_text
    assert "Restart=" not in units.service_text
    assert "OnUnitActiveSec=5min" in units.timer_text
    assert "RandomizedDelaySec=0" in units.timer_text
    assert "Persistent=true" in units.timer_text
    assert "Unit=teebotus-codex-history-collector-scan.service" in units.timer_text


def test_render_codex_history_collector_timer_units_can_disable_dispatch(tmp_path: Path) -> None:
    units = render_codex_history_collector_timer_units(
        repo_root=tmp_path,
        python_executable="/usr/bin/python3",
        run_user="",
        sessions_roots=(tmp_path / "sessions",),
        collector_dispatch=False,
        collector_dispatch_limit=7,
        collector_dispatch_dry_run=True,
    )

    assert "--once" in units.service_text
    assert "--dispatch" not in units.service_text
    assert "--dispatch-limit" not in units.service_text
    assert "--dispatch-dry-run" not in units.service_text


def test_render_codex_history_index_systemd_units_can_enable_local_categorization(tmp_path: Path) -> None:
    units = render_codex_history_index_systemd_units(
        repo_root=tmp_path,
        graph=True,
        graph_svg=True,
        graph_svg_engine="auto",
        graph_queue_svg=True,
        categorize=True,
        categorize_profile="local_ollama",
        categorize_dry_run=True,
        strategic_analysis=True,
        strategic_analysis_profile="local_ollama",
        strategic_analysis_allow_remote=True,
        strategic_analysis_force=True,
        strategic_analysis_dry_run=True,
        dispatch=True,
        dispatch_limit=7,
        dispatch_dry_run=True,
    )

    assert "--graph" in units.service_text
    assert "--graph-svg" in units.service_text
    assert "--graph-svg-engine auto" in units.service_text
    assert "--graph-queue-svg" in units.service_text
    assert "--categorize" in units.service_text
    assert "--categorize-profile local_ollama" in units.service_text
    assert "--categorize-dry-run" in units.service_text
    assert "--strategic-analysis" in units.service_text
    assert "--strategic-analysis-profile local_ollama" in units.service_text
    assert "--strategic-analysis-allow-remote" in units.service_text
    assert "--strategic-analysis-force" in units.service_text
    assert "--strategic-analysis-dry-run" in units.service_text
    assert "ExecStartPost=" in units.service_text
    assert "codex-history dispatch" in units.service_text
    assert "--limit 7" in units.service_text
    assert "--dry-run" in units.service_text


def test_render_codex_history_index_systemd_units_uses_unlimited_default_dispatch_limit(tmp_path: Path) -> None:
    units = render_codex_history_index_systemd_units(
        repo_root=tmp_path,
        python_executable="/usr/bin/python3",
        dispatch=True,
    )

    assert "codex-history dispatch" in units.service_text
    assert "--limit 0" in units.service_text


def test_render_codex_history_index_systemd_units_rejects_unsafe_timer_name(tmp_path: Path) -> None:
    try:
        render_codex_history_index_systemd_units(repo_root=tmp_path, timer_name="../bad.timer")
    except ValueError as exc:
        assert "timer name" in str(exc)
    else:
        raise AssertionError("expected unsafe timer name rejection")


def test_render_codex_history_systemd_unit_can_use_legacy_bounded_restart_loop(tmp_path: Path) -> None:
    unit = render_codex_history_systemd_unit(repo_root=tmp_path, follow=False, max_iterations=3)

    assert "--follow" not in unit.service_text
    assert "--max-iterations 3" in unit.service_text
    assert "Restart=always" in unit.service_text


def test_render_codex_history_systemd_unit_prefers_python313_venv_when_present(tmp_path: Path) -> None:
    legacy_python = tmp_path / ".venv" / "bin" / "python"
    legacy_python.parent.mkdir(parents=True)
    legacy_python.write_text("#!/bin/sh\n", encoding="utf-8")
    legacy_python.chmod(0o755)
    py313_python = tmp_path / ".venv-py313" / "bin" / "python"
    py313_python.parent.mkdir(parents=True)
    py313_python.write_text("#!/bin/sh\n", encoding="utf-8")
    py313_python.chmod(0o755)

    unit = render_codex_history_systemd_unit(repo_root=tmp_path)

    assert f"ExecStart={py313_python.resolve()} -m TeeBotus.admin codex-history watch" in unit.service_text
    assert str(legacy_python.resolve()) not in unit.service_text


def test_render_codex_history_systemd_unit_uses_assignment_for_dash_prefixed_instance(tmp_path: Path) -> None:
    unit = render_codex_history_systemd_unit(repo_root=tmp_path, instance="-Depressionsbot")

    assert "--instance=-Depressionsbot" in unit.service_text
    assert "--instance -Depressionsbot" not in unit.service_text


def test_render_codex_history_systemd_unit_rejects_control_characters(tmp_path: Path) -> None:
    cases = [
        {"repo_root": Path("/tmp/TeeBotus\nExecStart=/bin/false")},
        {"repo_root": tmp_path, "instances_dir": "instances\nExecStart=/bin/false"},
        {"repo_root": tmp_path, "instance": "Depressionsbot\nExecStart=/bin/false"},
        {"repo_root": tmp_path, "restart_sec": "5s\nExecStart=/bin/false"},
    ]
    for kwargs in cases:
        try:
            render_codex_history_systemd_unit(**kwargs)
        except ValueError as exc:
            assert "invalid control characters" in str(exc)
        else:
            raise AssertionError(f"expected control character rejection for {kwargs}")


def test_codex_history_renderers_reject_missing_repo_root(tmp_path: Path) -> None:
    missing_repo = tmp_path / "missing"
    renderers = (
        render_codex_history_systemd_unit,
        render_codex_history_collector_timer_units,
        render_codex_history_index_systemd_units,
    )
    for renderer in renderers:
        try:
            renderer(repo_root=missing_repo)
        except ValueError as exc:
            assert "existing directory" in str(exc)
        else:
            raise AssertionError(f"expected missing repo rejection from {renderer.__name__}")


def test_render_codex_history_systemd_unit_rejects_invalid_event_mode(tmp_path: Path) -> None:
    try:
        render_codex_history_systemd_unit(repo_root=tmp_path, event_mode="nonsense")
    except ValueError as exc:
        assert "event mode" in str(exc)
    else:
        raise AssertionError("expected invalid event mode rejection")


def test_render_codex_history_systemd_unit_rejects_nonfinite_poll_interval(tmp_path: Path) -> None:
    for value in (float("nan"), float("inf"), float("-inf")):
        try:
            render_codex_history_systemd_unit(repo_root=tmp_path, poll_interval_seconds=value)
        except ValueError as exc:
            assert "poll interval must be finite and >= 0" in str(exc)
        else:
            raise AssertionError(f"expected non-finite poll interval rejection for {value!r}")


def test_render_codex_history_systemd_unit_rejects_zero_poll_interval_in_follow_mode(tmp_path: Path) -> None:
    try:
        render_codex_history_systemd_unit(repo_root=tmp_path, follow=True, poll_interval_seconds=0)
    except ValueError as exc:
        assert "poll interval must be > 0 in follow mode" in str(exc)
    else:
        raise AssertionError("expected zero poll interval rejection in persistent follow mode")


def test_render_codex_history_systemd_unit_escapes_systemd_percent_specifiers(tmp_path: Path) -> None:
    repo_root = tmp_path / "TeeBotus%x%h"
    repo_root.mkdir()
    python = tmp_path / "python3%x"
    python.write_text("#!/bin/sh\n", encoding="utf-8")
    python.chmod(0o755)
    unit = render_codex_history_systemd_unit(
        repo_root=repo_root,
        python_executable=str(python),
        env_file=".env%h",
        instance="Depressionsbot%h",
    )

    assert f"WorkingDirectory={repo_root.resolve()}".replace("%", "%%") in unit.service_text
    assert f"EnvironmentFile=-{repo_root.resolve() / '.env%h'}".replace("%", "%%") in unit.service_text
    assert f"ExecStart={str(python).replace('%', '%%')} -m TeeBotus.admin codex-history watch" in unit.service_text
    assert "--instance=Depressionsbot%%h" in unit.service_text


def test_render_codex_history_systemd_unit_preserves_env_symlink_path(tmp_path: Path) -> None:
    target = tmp_path / "secrets-v1.env"
    target.write_text("KEY=old\n", encoding="utf-8")
    env_link = tmp_path / ".env"
    env_link.symlink_to(target.name)

    unit = render_codex_history_systemd_unit(repo_root=tmp_path)

    assert f"EnvironmentFile=-{env_link}" in unit.service_text
    assert str(target) not in unit.service_text


def test_codex_history_systemd_print_mode_outputs_service(tmp_path: Path, capsys) -> None:
    result = main(["--repo-root", str(tmp_path), "--print"])

    captured = capsys.readouterr()
    assert result == 0
    assert "# teebotus-codex-history-collector.service" in captured.out
    assert f"ExecStart={_default_python()} -m TeeBotus.admin codex-history watch" in captured.out


def test_codex_history_systemd_print_mode_can_output_index_timer(tmp_path: Path, capsys) -> None:
    result = main(["--repo-root", str(tmp_path), "--index-timer", "--print"])

    captured = capsys.readouterr()
    assert result == 0
    assert "# teebotus-codex-history-collector.service" in captured.out
    assert "# teebotus-codex-history-index.service" in captured.out
    assert "# teebotus-codex-history-index.timer" in captured.out
    assert f"ExecStart={_default_python()} -m TeeBotus.admin codex-history index" in captured.out


def test_codex_history_systemd_print_mode_can_output_collector_timer(tmp_path: Path, capsys) -> None:
    result = main(
        [
            "--repo-root",
            str(tmp_path),
            "--collector-timer",
            "--user-unit",
            "--sessions-root",
            "sessions",
            "--sessions-root",
            str(tmp_path / "sessions"),
            "--print",
        ]
    )

    captured = capsys.readouterr()
    assert result == 0
    assert "# teebotus-codex-history-collector-scan.service" in captured.out
    assert "# teebotus-codex-history-collector.timer" in captured.out
    assert "Type=oneshot" in captured.out
    assert "--once" in captured.out
    assert captured.out.count("--sessions-root") == 1
    assert f"--sessions-root {tmp_path / 'sessions'}" in captured.out
    assert "--limit 1000" in captured.out
    assert "--dispatch-limit 0" in captured.out
    assert "OnUnitActiveSec=24h" in captured.out


def test_codex_history_systemd_enable_runs_system_systemctl(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def fake_run(command, check=False, **_kwargs):
        calls.append(list(command))
        if "is-active" in command:
            return subprocess.CompletedProcess(command, 3)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr("TeeBotus.codex_history_systemd.subprocess.run", fake_run)
    system_dir = tmp_path / "system"

    result = main(["--repo-root", str(tmp_path), "--system-dir", str(system_dir), "--enable"])

    assert result == 0
    assert (system_dir / "teebotus-codex-history-collector.service").exists()
    assert calls == [
        ["systemctl", "daemon-reload"],
        ["systemctl", "is-active", "--quiet", "teebotus-codex-history-collector.timer"],
        ["systemctl", "is-enabled", "--quiet", "teebotus-codex-history-collector.timer"],
        ["systemctl", "disable", "--now", "teebotus-codex-history-collector.timer"],
        ["systemctl", "enable", "teebotus-codex-history-collector.service"],
        ["systemctl", "restart", "teebotus-codex-history-collector.service"],
    ]


def test_codex_history_systemd_timer_mode_disables_persistent_collector(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def fake_run(command, check=False, **_kwargs):
        calls.append(list(command))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr("TeeBotus.codex_history_systemd.subprocess.run", fake_run)
    system_dir = tmp_path / "system"

    result = main(["--repo-root", str(tmp_path), "--system-dir", str(system_dir), "--collector-timer", "--enable"])

    assert result == 0
    assert calls == [
        ["systemctl", "daemon-reload"],
        ["systemctl", "is-active", "--quiet", "teebotus-codex-history-collector.service"],
        ["systemctl", "disable", "--now", "teebotus-codex-history-collector.service"],
        ["systemctl", "enable", "teebotus-codex-history-collector.timer"],
        ["systemctl", "restart", "teebotus-codex-history-collector.timer"],
    ]


def test_codex_history_systemd_user_unit_keeps_legacy_user_manager_mode(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def fake_run(command, check=False, **_kwargs):
        calls.append(list(command))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr("TeeBotus.codex_history_systemd.Path.home", lambda: tmp_path)
    monkeypatch.setattr("TeeBotus.codex_history_systemd.subprocess.run", fake_run)

    result = main(["--repo-root", str(tmp_path), "--user-unit", "--service-name", "teebotus-codex-history.service", "--enable"])

    assert result == 0
    user_service = tmp_path / ".config" / "systemd" / "user" / "teebotus-codex-history.service"
    assert user_service.exists()
    assert "User=root" not in user_service.read_text(encoding="utf-8")
    assert calls == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "is-active", "--quiet", "teebotus-codex-history-collector.timer"],
        ["systemctl", "--user", "disable", "--now", "teebotus-codex-history-collector.timer"],
        ["systemctl", "--user", "enable", "teebotus-codex-history.service"],
        ["systemctl", "--user", "restart", "teebotus-codex-history.service"],
    ]


def test_codex_history_systemd_install_replaces_target_symlink_without_following_it(monkeypatch, tmp_path: Path) -> None:
    user_dir = tmp_path / ".config" / "systemd" / "user"
    user_dir.mkdir(parents=True)
    victim = tmp_path / "victim.txt"
    victim.write_text("keep\n", encoding="utf-8")
    target = user_dir / "teebotus-codex-history-collector.service"
    target.symlink_to(victim)
    monkeypatch.setattr("TeeBotus.codex_history_systemd.Path.home", lambda: tmp_path)

    result = main(["--repo-root", str(tmp_path), "--user-unit"])

    assert result == 0
    assert victim.read_text(encoding="utf-8") == "keep\n"
    assert target.is_file()
    assert not target.is_symlink()
    assert "ExecStart=" in target.read_text(encoding="utf-8")


def test_codex_history_systemd_enable_with_index_timer_writes_and_enables_timer(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def fake_run(command, check=False, **_kwargs):
        calls.append(list(command))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr("TeeBotus.codex_history_systemd.subprocess.run", fake_run)
    system_dir = tmp_path / "system"

    result = main(["--repo-root", str(tmp_path), "--system-dir", str(system_dir), "--index-timer", "--enable"])

    assert result == 0
    assert (system_dir / "teebotus-codex-history-collector.service").exists()
    assert (system_dir / "teebotus-codex-history-index.service").exists()
    assert (system_dir / "teebotus-codex-history-index.timer").exists()
    assert calls == [
        ["systemctl", "daemon-reload"],
        ["systemctl", "is-active", "--quiet", "teebotus-codex-history-collector.timer"],
        ["systemctl", "disable", "--now", "teebotus-codex-history-collector.timer"],
        ["systemctl", "enable", "teebotus-codex-history-collector.service"],
        ["systemctl", "restart", "teebotus-codex-history-collector.service"],
        ["systemctl", "enable", "teebotus-codex-history-index.timer"],
        ["systemctl", "restart", "teebotus-codex-history-index.timer"],
    ]


def test_codex_history_systemd_default_repo_root_is_project_root(tmp_path: Path, monkeypatch, capsys) -> None:
    import TeeBotus.codex_history_systemd as codex_history_systemd

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(codex_history_systemd, "PROJECT_ROOT", tmp_path)

    result = main(["--print"])

    captured = capsys.readouterr()
    assert result == 0
    assert f"WorkingDirectory={tmp_path.resolve()}" in captured.out
