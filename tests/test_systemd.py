from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from TeeBotus.systemd import main, render_teebotus_systemd_unit


def _write_private_env(repo_root: Path) -> Path:
    path = repo_root / ".env"
    path.write_text("KEY=value\n", encoding="utf-8")
    path.chmod(0o600)
    return path


def test_render_teebotus_systemd_unit_matches_plan2_shape(tmp_path: Path) -> None:
    unit = render_teebotus_systemd_unit(repo_root=tmp_path)
    python = Path(shutil.which("python3") or "")

    assert unit.service_name == "teebotus.service"
    assert "Description=TeeBotus multi-channel bot" in unit.service_text
    assert "PartOf=graphical-session.target" in unit.service_text
    assert "After=graphical-session.target network-online.target" in unit.service_text
    assert "StartLimitIntervalSec=0" in unit.service_text
    assert "StartLimitBurst=" not in unit.service_text
    assert f"WorkingDirectory={tmp_path.resolve()}" in unit.service_text
    assert f"EnvironmentFile={tmp_path.resolve() / '.env'}" in unit.service_text
    assert "EnvironmentFile=-" not in unit.service_text
    assert "ExecCondition=" not in unit.service_text
    assert f"ExecStartPre={python} -m TeeBotus.systemd --check-env-file {tmp_path.resolve() / '.env'}" in unit.service_text
    assert f"ExecStartPre={python} -m TeeBotus.runtime.preflight --instances-dir {tmp_path.resolve() / 'instances'} --channels telegram,signal --env-file {tmp_path.resolve() / '.env'}" in unit.service_text
    assert f"ExecStart={python} -m TeeBotus --all --channels telegram,signal" in unit.service_text
    assert "--channels telegram,signal,matrix" not in unit.service_text
    assert "Restart=on-failure" in unit.service_text
    assert "RestartPreventExitStatus=78" in unit.service_text
    assert "RestartSec=60s" in unit.service_text
    assert "RestartSteps=5" in unit.service_text
    assert "RestartMaxDelaySec=15min" in unit.service_text
    assert "NoNewPrivileges=true" in unit.service_text
    assert "PrivateTmp=true" in unit.service_text
    assert "WantedBy=graphical-session.target" in unit.service_text
    assert "WantedBy=default.target" not in unit.service_text


def test_render_teebotus_systemd_unit_uses_venv_python_when_present(tmp_path: Path) -> None:
    venv_python = tmp_path / ".venv" / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_text("#!/bin/sh\n", encoding="utf-8")
    venv_python.chmod(0o755)

    unit = render_teebotus_systemd_unit(repo_root=tmp_path)

    assert f"ExecStart={venv_python.resolve()} -m TeeBotus --all --channels telegram,signal" in unit.service_text
    assert f"ExecStartPre={venv_python.resolve()} -m TeeBotus.systemd --check-env-file {tmp_path.resolve() / '.env'}" in unit.service_text


def test_render_teebotus_systemd_unit_prefers_python313_venv_when_present(tmp_path: Path) -> None:
    legacy_venv_python = tmp_path / ".venv" / "bin" / "python"
    legacy_venv_python.parent.mkdir(parents=True)
    legacy_venv_python.write_text("#!/bin/sh\n", encoding="utf-8")
    legacy_venv_python.chmod(0o755)
    py313_venv_python = tmp_path / ".venv-py313" / "bin" / "python"
    py313_venv_python.parent.mkdir(parents=True)
    py313_venv_python.write_text("#!/bin/sh\n", encoding="utf-8")
    py313_venv_python.chmod(0o755)

    unit = render_teebotus_systemd_unit(repo_root=tmp_path)

    assert f"ExecStart={py313_venv_python.resolve()} -m TeeBotus --all --channels telegram,signal" in unit.service_text
    assert f"ExecStartPre={py313_venv_python.resolve()} -m TeeBotus.systemd --check-env-file {tmp_path.resolve() / '.env'}" in unit.service_text
    assert str(legacy_venv_python.resolve()) not in unit.service_text


def test_render_teebotus_systemd_unit_skips_nonexecutable_python313_venv(tmp_path: Path) -> None:
    legacy_venv_python = tmp_path / ".venv" / "bin" / "python"
    legacy_venv_python.parent.mkdir(parents=True)
    legacy_venv_python.write_text("#!/bin/sh\n", encoding="utf-8")
    legacy_venv_python.chmod(0o755)
    py313_venv_python = tmp_path / ".venv-py313" / "bin" / "python"
    py313_venv_python.parent.mkdir(parents=True)
    py313_venv_python.write_text("#!/bin/sh\n", encoding="utf-8")
    py313_venv_python.chmod(0o644)

    unit = render_teebotus_systemd_unit(repo_root=tmp_path)

    assert f"ExecStart={legacy_venv_python.resolve()} -m TeeBotus" in unit.service_text
    assert str(py313_venv_python.resolve()) not in unit.service_text


def test_render_teebotus_systemd_unit_rejects_nonexecutable_explicit_python(tmp_path: Path) -> None:
    python = tmp_path / "bin" / "python"
    python.parent.mkdir()
    python.write_text("#!/bin/sh\n", encoding="utf-8")
    python.chmod(0o644)

    try:
        render_teebotus_systemd_unit(repo_root=tmp_path, python_executable=str(python))
    except ValueError as exc:
        assert "not found or not executable" in str(exc)
    else:
        raise AssertionError("expected unusable explicit Python executable rejection")


def test_render_teebotus_systemd_unit_resolves_bare_python_executable_on_path(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr("TeeBotus.systemd.shutil.which", lambda _name: "/opt/python/bin/python3")

    unit = render_teebotus_systemd_unit(repo_root=tmp_path, python_executable="python3")

    assert "ExecStart=/opt/python/bin/python3 -m TeeBotus --all --channels telegram,signal" in unit.service_text
    assert f"ExecStart={tmp_path.resolve() / 'python3'}" not in unit.service_text
    assert "ExecStartPre=/opt/python/bin/python3 -m TeeBotus.systemd" in unit.service_text


def test_render_teebotus_systemd_unit_rejects_missing_bare_python(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr("TeeBotus.systemd.shutil.which", lambda _name: None)

    try:
        render_teebotus_systemd_unit(repo_root=tmp_path, python_executable="missing-python")
    except ValueError as exc:
        assert "not found or not executable" in str(exc)
    else:
        raise AssertionError("expected missing bare Python executable rejection")


def test_render_teebotus_systemd_unit_resolves_relative_python_paths(tmp_path: Path) -> None:
    python = tmp_path / "bin" / "python"
    python.parent.mkdir()
    python.write_text("#!/bin/sh\n", encoding="utf-8")
    python.chmod(0o755)

    unit = render_teebotus_systemd_unit(repo_root=tmp_path, python_executable="bin/python")

    assert f"ExecStart={tmp_path.resolve() / 'bin' / 'python'} -m TeeBotus" in unit.service_text
    assert f"ExecStartPre={tmp_path.resolve() / 'bin' / 'python'} -m TeeBotus.systemd" in unit.service_text


def test_render_teebotus_systemd_unit_rejects_bare_python_execstart_prefixes(tmp_path: Path) -> None:
    for python_executable in ("-python", "@python", ":python", "+python", "!python", "|python"):
        try:
            render_teebotus_systemd_unit(repo_root=tmp_path, python_executable=python_executable)
        except ValueError as exc:
            assert "special ExecStart prefix" in str(exc)
        else:
            raise AssertionError(f"expected python executable rejection for {python_executable!r}")


def test_render_teebotus_systemd_unit_allows_prefixed_python_path_basename(tmp_path: Path) -> None:
    python = tmp_path / "bin" / "-python"
    python.parent.mkdir()
    python.write_text("#!/bin/sh\n", encoding="utf-8")
    python.chmod(0o755)

    unit = render_teebotus_systemd_unit(repo_root=tmp_path, python_executable="bin/-python")

    assert f"ExecStart={tmp_path.resolve() / 'bin' / '-python'} -m TeeBotus" in unit.service_text


def test_render_teebotus_systemd_unit_can_limit_channels_and_no_all(tmp_path: Path) -> None:
    unit = render_teebotus_systemd_unit(
        repo_root=tmp_path,
        python_executable="/usr/bin/python3",
        service_name="teebotus-demo",
        channels="telegram, signal",
        all_instances=False,
    )

    assert unit.service_name == "teebotus-demo.service"
    assert "ExecStart=/usr/bin/python3 -m TeeBotus --channels telegram,signal" in unit.service_text
    assert "--all" not in unit.service_text


def test_render_teebotus_systemd_unit_allows_instance_service_name(tmp_path: Path) -> None:
    unit = render_teebotus_systemd_unit(repo_root=tmp_path, service_name="teebotus@Depressionsbot")

    assert unit.service_name == "teebotus@Depressionsbot.service"


def test_render_teebotus_systemd_unit_rejects_unsafe_service_names(tmp_path: Path) -> None:
    for service_name in ("-bad", "--force", ".", "..", "@bad", "_hidden"):
        try:
            render_teebotus_systemd_unit(repo_root=tmp_path, service_name=service_name)
        except ValueError as exc:
            assert "must start with an ASCII letter or digit" in str(exc)
        else:
            raise AssertionError(f"expected unsafe service name rejection for {service_name!r}")


def test_render_teebotus_systemd_unit_rejects_unknown_channel(tmp_path: Path) -> None:
    try:
        render_teebotus_systemd_unit(repo_root=tmp_path, channels="telegram,irc")
    except ValueError as exc:
        assert "unsupported channel(s): irc" in str(exc)
    else:
        raise AssertionError("expected unknown channel to fail")


def test_render_teebotus_systemd_unit_rejects_duplicate_channels(tmp_path: Path) -> None:
    try:
        render_teebotus_systemd_unit(repo_root=tmp_path, channels="telegram,telegram")
    except ValueError as exc:
        assert "duplicate values" in str(exc)
    else:
        raise AssertionError("expected duplicate channels to fail")


def test_render_teebotus_systemd_unit_rejects_control_characters(tmp_path: Path) -> None:
    cases = [
        {"repo_root": Path("/tmp/TeeBotus\nExecStart=/bin/false")},
        {"repo_root": tmp_path, "env_file": ".env\nExecStart=/bin/false"},
        {"repo_root": tmp_path, "python_executable": "python3\nExecStart=/bin/false"},
    ]
    for kwargs in cases:
        try:
            render_teebotus_systemd_unit(**kwargs)
        except ValueError as exc:
            assert "invalid control characters" in str(exc)
        else:
            raise AssertionError(f"expected control character rejection for {kwargs}")


def test_render_teebotus_systemd_unit_rejects_missing_repo_root(tmp_path: Path) -> None:
    missing = tmp_path / "missing"

    try:
        render_teebotus_systemd_unit(repo_root=missing)
    except ValueError as exc:
        assert "repo root must be an existing directory" in str(exc)
    else:
        raise AssertionError("expected missing repo root rejection")


def test_render_teebotus_systemd_unit_escapes_systemd_percent_specifiers(tmp_path: Path) -> None:
    repo_root = tmp_path / "TeeBotus%x%h"
    repo_root.mkdir()
    python = tmp_path / "python3%x"
    python.write_text("#!/bin/sh\n", encoding="utf-8")
    python.chmod(0o755)
    unit = render_teebotus_systemd_unit(
        repo_root=repo_root,
        python_executable=str(python),
        env_file=".env%h",
    )

    assert f"WorkingDirectory={repo_root.resolve()}".replace("%", "%%") in unit.service_text
    assert f"EnvironmentFile={repo_root.resolve() / '.env%h'}".replace("%", "%%") in unit.service_text
    escaped_python = str(python).replace("%", "%%")
    assert f"ExecStartPre={escaped_python} -m TeeBotus.systemd" in unit.service_text
    assert f"ExecStart={escaped_python} -m TeeBotus --all --channels telegram,signal" in unit.service_text


def test_render_teebotus_systemd_unit_preserves_env_symlink_path(tmp_path: Path) -> None:
    old_env = tmp_path / "secrets-v1.env"
    old_env.write_text("KEY=old\n", encoding="utf-8")
    env_link = tmp_path / ".env"
    env_link.symlink_to(old_env.name)

    unit = render_teebotus_systemd_unit(
        repo_root=tmp_path,
        python_executable="/usr/bin/python3",
    )

    assert f"EnvironmentFile={env_link}" in unit.service_text
    assert f"--check-env-file {env_link}" in unit.service_text
    assert str(old_env) not in unit.service_text


def test_teebotus_systemd_print_mode_outputs_service(tmp_path: Path, capsys) -> None:
    result = main(["--repo-root", str(tmp_path), "--print"])
    python = Path(shutil.which("python3") or "")

    captured = capsys.readouterr()
    assert result == 0
    assert "# teebotus.service" in captured.out
    assert f"ExecStart={python} -m TeeBotus --all --channels telegram,signal" in captured.out


def test_teebotus_systemd_default_repo_root_is_project_root(tmp_path: Path, monkeypatch, capsys) -> None:
    import TeeBotus.systemd as systemd_module

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(systemd_module, "PROJECT_ROOT", tmp_path)

    result = main(["--print"])

    captured = capsys.readouterr()
    assert result == 0
    assert f"WorkingDirectory={tmp_path.resolve()}" in captured.out


def test_teebotus_systemd_cli_reports_invalid_render_options_without_traceback(tmp_path: Path, capsys) -> None:
    try:
        main(["--repo-root", str(tmp_path), "--channels", "telegram,irc", "--print"])
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("expected invalid channels to exit with argparse error")

    captured = capsys.readouterr()
    assert "unsupported channel(s): irc" in captured.err
    assert "Traceback" not in captured.err


def test_teebotus_systemd_install_refuses_missing_env_file(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr("TeeBotus.systemd.Path.home", lambda: tmp_path)

    assert main(["--repo-root", str(tmp_path)]) == 1
    assert not (tmp_path / ".config" / "systemd" / "user" / "teebotus.service").exists()


def test_teebotus_systemd_env_file_permission_check(tmp_path: Path, capsys) -> None:
    env_file = tmp_path / ".env"

    assert main(["--check-env-file", str(env_file)]) == 1
    captured = capsys.readouterr()
    assert "does not exist" in captured.err

    env_file.write_text("OPENAI_API_KEY=test\n", encoding="utf-8")
    env_file.chmod(0o000)
    assert main(["--check-env-file", str(env_file)]) == 1
    captured = capsys.readouterr()
    assert "file is not readable" in captured.err

    env_file.chmod(0o600)
    assert main(["--check-env-file", str(env_file)]) == 0

    env_file.chmod(0o644)
    assert main(["--check-env-file", str(env_file)]) == 1
    captured = capsys.readouterr()
    assert "mode=644 expected=600-or-stricter" in captured.err

    env_file.unlink()
    env_file.mkdir(mode=0o700)
    assert main(["--check-env-file", str(env_file)]) == 1
    captured = capsys.readouterr()
    assert "regular file required" in captured.err


def test_teebotus_systemd_enable_runs_user_systemctl(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []
    _write_private_env(tmp_path)

    def fake_run(command, check=False, **_kwargs):
        calls.append(list(command))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr("TeeBotus.systemd.Path.home", lambda: tmp_path)
    monkeypatch.setattr("TeeBotus.systemd.subprocess.run", fake_run)

    result = main(["--repo-root", str(tmp_path), "--enable"])

    assert result == 0
    assert (tmp_path / ".config" / "systemd" / "user" / "teebotus.service").exists()
    assert calls == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "teebotus.service"],
        ["systemctl", "--user", "restart", "teebotus.service"],
    ]


def test_teebotus_systemd_install_replaces_target_symlink_without_following_it(monkeypatch, tmp_path: Path) -> None:
    _write_private_env(tmp_path)
    user_dir = tmp_path / ".config" / "systemd" / "user"
    user_dir.mkdir(parents=True)
    victim = tmp_path / "victim.txt"
    victim.write_text("keep\n", encoding="utf-8")
    target = user_dir / "teebotus.service"
    target.symlink_to(victim)
    monkeypatch.setattr("TeeBotus.systemd.Path.home", lambda: tmp_path)

    result = main(["--repo-root", str(tmp_path)])

    assert result == 0
    assert victim.read_text(encoding="utf-8") == "keep\n"
    assert target.is_file()
    assert not target.is_symlink()
    assert "ExecStart=" in target.read_text(encoding="utf-8")


def test_teebotus_systemd_install_keeps_previous_unit_when_replace_fails(monkeypatch, tmp_path: Path) -> None:
    _write_private_env(tmp_path)
    user_dir = tmp_path / ".config" / "systemd" / "user"
    user_dir.mkdir(parents=True)
    target = user_dir / "teebotus.service"
    target.write_text("old-unit\n", encoding="utf-8")
    monkeypatch.setattr("TeeBotus.systemd.Path.home", lambda: tmp_path)

    def fail_replace(_source, _target):
        raise OSError("replace failed")

    monkeypatch.setattr("TeeBotus.systemd.os.replace", fail_replace)

    try:
        main(["--repo-root", str(tmp_path)])
    except OSError as exc:
        assert "replace failed" in str(exc)
    else:
        raise AssertionError("expected atomic replace failure")

    assert target.read_text(encoding="utf-8") == "old-unit\n"
    assert list(user_dir.glob(".teebotus.service.*.tmp")) == []
