from __future__ import annotations

import subprocess
from pathlib import Path

import scripts.setup_python313_runtime as setup_python313


def test_python313_runtime_setup_reports_missing_python(monkeypatch, capsys) -> None:
    monkeypatch.setattr(setup_python313.shutil, "which", lambda _name: None)

    result = setup_python313.main([])

    captured = capsys.readouterr()
    assert result == 2
    assert "sudo dnf install -y python3.13 python3.13-devel" in captured.err


def test_python313_runtime_setup_rejects_nonexecutable_python(capsys, tmp_path: Path) -> None:
    python = tmp_path / "python3.13"
    python.write_text("#!/bin/sh\n", encoding="utf-8")
    python.chmod(0o644)

    result = setup_python313.main(["--python", str(python)])

    captured = capsys.readouterr()
    assert result == 2
    assert "not found or not executable" in captured.err


def test_python313_runtime_setup_rejects_wrong_python(monkeypatch, capsys) -> None:
    monkeypatch.setattr(setup_python313.shutil, "which", lambda _name: "/usr/bin/python3")

    def runner(command, **_kwargs):
        assert command[:2] == ["/usr/bin/python3", "-c"]
        return subprocess.CompletedProcess(command, 0, stdout="3.14.5\n", stderr="")

    result = setup_python313.main([], runner=runner)

    captured = capsys.readouterr()
    assert result == 2
    assert "must be Python 3.13" in captured.err


def test_python313_runtime_setup_reports_failed_version_probe(monkeypatch, capsys) -> None:
    monkeypatch.setattr(setup_python313.shutil, "which", lambda _name: "/usr/bin/python3.13")

    def runner(command, **_kwargs):
        raise subprocess.CalledProcessError(1, command)

    result = setup_python313.main([], runner=runner)

    captured = capsys.readouterr()
    assert result == 2
    assert "Could not run Python version check" in captured.err
    assert "Traceback" not in captured.err


def test_python313_runtime_setup_dry_run_prints_safe_commands(monkeypatch, capsys, tmp_path: Path) -> None:
    monkeypatch.setattr(setup_python313.shutil, "which", lambda _name: "/usr/bin/python3.13")

    def runner(command, **_kwargs):
        assert command[:2] == ["/usr/bin/python3.13", "-c"]
        return subprocess.CompletedProcess(command, 0, stdout="3.13.13\n", stderr="")

    result = setup_python313.main(["--dry-run", "--venv", str(tmp_path / "venv")], runner=runner)

    captured = capsys.readouterr()
    assert result == 0
    assert f"/usr/bin/python3.13 -m venv {tmp_path / 'venv'}" in captured.out
    assert f"{tmp_path / 'venv' / 'bin' / 'python'} -m pip install --upgrade pip" in captured.out
    assert f"{tmp_path / 'venv' / 'bin' / 'python'} -m pip install --upgrade packaging" in captured.out
    assert f"{tmp_path / 'venv' / 'bin' / 'python'} -m pip install -r {setup_python313.REPO_ROOT / 'requirements.txt'}" in captured.out
    assert "--python-only" in captured.out
    assert "--no-user" in captured.out
    assert "--skip-post-check" in captured.out
    assert "--dry-run" in captured.out
    assert any("install_adapter_deps.py" in line for line in captured.out.splitlines())
    assert any("check_adapter_deps.py" in line for line in captured.out.splitlines())
    assert not (tmp_path / "venv").exists()
    assert "python313_runtime=dry_run" in captured.out
    assert "python313_runtime=ready" not in captured.out


def test_python313_runtime_setup_rejects_repo_as_venv_target(monkeypatch, capsys) -> None:
    monkeypatch.setattr(setup_python313.shutil, "which", lambda _name: "/usr/bin/python3.13")

    def runner(command, **_kwargs):
        assert command[:2] == ["/usr/bin/python3.13", "-c"]
        return subprocess.CompletedProcess(command, 0, stdout="3.13.13\n", stderr="")

    result = setup_python313.main(["--dry-run", "--venv", str(setup_python313.REPO_ROOT)], runner=runner)

    captured = capsys.readouterr()
    assert result == 2
    assert "venv target must not be the repository or one of its parents" in captured.err
    assert " -m venv " not in captured.out


def test_python313_runtime_setup_rejects_nonempty_nonvenv_target(monkeypatch, capsys, tmp_path: Path) -> None:
    monkeypatch.setattr(setup_python313.shutil, "which", lambda _name: "/usr/bin/python3.13")
    target = tmp_path / "documents"
    target.mkdir()
    sentinel = target / "keep.txt"
    sentinel.write_text("keep\n", encoding="utf-8")

    def runner(command, **_kwargs):
        assert command[:2] == ["/usr/bin/python3.13", "-c"]
        return subprocess.CompletedProcess(command, 0, stdout="3.13.13\n", stderr="")

    result = setup_python313.main(["--dry-run", "--venv", str(target)], runner=runner)

    captured = capsys.readouterr()
    assert result == 2
    assert "existing non-empty target is not a Python venv" in captured.err
    assert " -m venv " not in captured.out
    assert sentinel.read_text(encoding="utf-8") == "keep\n"


def test_python313_runtime_setup_rejects_enable_without_install(monkeypatch, capsys) -> None:
    monkeypatch.setattr(setup_python313.shutil, "which", lambda _name: "/usr/bin/python3.13")

    def runner(_command, **_kwargs):
        raise AssertionError("static option validation must not invoke Python")

    result = setup_python313.main(["--enable-systemd"], runner=runner)

    captured = capsys.readouterr()
    assert result == 2
    assert "--enable-systemd requires --install-systemd" in captured.err


def test_python313_runtime_setup_dry_run_can_print_systemd_install(monkeypatch, capsys, tmp_path: Path) -> None:
    monkeypatch.setattr(setup_python313.shutil, "which", lambda _name: "/usr/bin/python3.13")

    def runner(command, **_kwargs):
        assert command[:2] == ["/usr/bin/python3.13", "-c"]
        return subprocess.CompletedProcess(command, 0, stdout="3.13.13\n", stderr="")

    result = setup_python313.main(
        [
            "--dry-run",
            "--venv",
            str(tmp_path / "venv"),
            "--install-systemd",
            "--enable-systemd",
            "--channels",
            "telegram,signal",
        ],
        runner=runner,
    )

    captured = capsys.readouterr()
    assert result == 0
    assert "-m TeeBotus.systemd" in captured.out
    assert f"--python {tmp_path / 'venv' / 'bin' / 'python'}" in captured.out
    assert "--channels telegram,signal" in captured.out
    assert "--enable" in captured.out


def test_python313_runtime_setup_validates_systemd_options_before_setup(monkeypatch, capsys, tmp_path: Path) -> None:
    monkeypatch.setattr(setup_python313.shutil, "which", lambda _name: "/usr/bin/python3.13")

    def runner(_command, **_kwargs):
        raise AssertionError("static systemd validation must not invoke Python")

    result = setup_python313.main(
        ["--dry-run", "--venv", str(tmp_path / "venv"), "--install-systemd", "--channels", "telegram,irc"],
        runner=runner,
    )

    captured = capsys.readouterr()
    assert result == 2
    assert "unsupported channel(s): irc" in captured.err
    assert " -m venv " not in captured.out


def test_python313_runtime_setup_runs_expected_commands(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(setup_python313.shutil, "which", lambda _name: "/usr/bin/python3.13")
    calls: list[list[str]] = []

    def runner(command, **_kwargs):
        calls.append(list(command))
        if command[:2] == ["/usr/bin/python3.13", "-c"]:
            return subprocess.CompletedProcess(command, 0, stdout="3.13.13\n", stderr="")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    result = setup_python313.main(["--venv", str(tmp_path / "venv")], runner=runner)

    assert result == 0
    assert calls[1] == ["/usr/bin/python3.13", "-m", "venv", str(tmp_path / "venv")]
    assert calls[2] == [str(tmp_path / "venv" / "bin" / "python"), "-c", setup_python313.PYTHON313_RUNTIME_CHECK]
    assert calls[3][:5] == [str(tmp_path / "venv" / "bin" / "python"), "-m", "pip", "install", "--upgrade"]
    assert calls[4] == [str(tmp_path / "venv" / "bin" / "python"), "-m", "pip", "install", "--upgrade", "packaging"]
    assert calls[5] == [
        str(tmp_path / "venv" / "bin" / "python"),
        "-m",
        "pip",
        "install",
        "-r",
        str(setup_python313.REPO_ROOT / "requirements.txt"),
    ]
    assert calls[6][:5] == [str(tmp_path / "venv" / "bin" / "python"), "-m", "pip", "install", "--no-deps"]
    assert calls[7][:2] == [str(tmp_path / "venv" / "bin" / "python"), str(setup_python313.REPO_ROOT / "scripts" / "install_adapter_deps.py")]
    assert "--skip-post-check" in calls[7]


def test_python313_runtime_setup_contains_setup_command_failure(monkeypatch, capsys, tmp_path: Path) -> None:
    monkeypatch.setattr(setup_python313.shutil, "which", lambda _name: "/usr/bin/python3.13")

    def runner(command, **_kwargs):
        if command[:2] == ["/usr/bin/python3.13", "-c"]:
            return subprocess.CompletedProcess(command, 0, stdout="3.13.13\n", stderr="")
        raise subprocess.CalledProcessError(1, command)

    result = setup_python313.main(["--venv", str(tmp_path / "venv")], runner=runner)

    captured = capsys.readouterr()
    assert result == 1
    assert "Python 3.13 runtime setup command failed" in captured.err
    assert "python313_runtime=ready" not in captured.out
    assert "Traceback" not in captured.err


def test_python313_runtime_setup_stops_when_venv_interpreter_is_not_python313(monkeypatch, capsys, tmp_path: Path) -> None:
    monkeypatch.setattr(setup_python313.shutil, "which", lambda _name: "/usr/bin/python3.13")
    venv_python = str(tmp_path / "venv" / "bin" / "python")
    calls: list[list[str]] = []

    def runner(command, **_kwargs):
        calls.append(list(command))
        if command[:2] == ["/usr/bin/python3.13", "-c"]:
            return subprocess.CompletedProcess(command, 0, stdout="3.13.13\n", stderr="")
        if command[:2] == [venv_python, "-c"]:
            raise subprocess.CalledProcessError(1, command)
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    result = setup_python313.main(["--venv", str(tmp_path / "venv")], runner=runner)

    captured = capsys.readouterr()
    assert result == 1
    assert any(command[:2] == [venv_python, "-c"] for command in calls)
    assert not any(command[:3] == [venv_python, "-m", "pip"] for command in calls)
    assert "python313_runtime=ready" not in captured.out


def test_python313_runtime_setup_can_skip_requirements(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(setup_python313.shutil, "which", lambda _name: "/usr/bin/python3.13")
    calls: list[list[str]] = []

    def runner(command, **_kwargs):
        calls.append(list(command))
        if command[:2] == ["/usr/bin/python3.13", "-c"]:
            return subprocess.CompletedProcess(command, 0, stdout="3.13.13\n", stderr="")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    result = setup_python313.main(["--venv", str(tmp_path / "venv"), "--skip-requirements"], runner=runner)

    assert result == 0
    assert not any(str(setup_python313.REPO_ROOT / "requirements.txt") in command for command in calls)


def test_python313_runtime_setup_skip_adapter_deps_skips_adapter_steps(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(setup_python313.shutil, "which", lambda _name: "/usr/bin/python3.13")
    calls: list[list[str]] = []

    def runner(command, **_kwargs):
        calls.append(list(command))
        if command[:2] == ["/usr/bin/python3.13", "-c"]:
            return subprocess.CompletedProcess(command, 0, stdout="3.13.13\n", stderr="")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    result = setup_python313.main(
        ["--venv", str(tmp_path / "venv"), "--skip-adapter-deps"],
        runner=runner,
    )

    assert result == 0
    assert not any("install_adapter_deps.py" in " ".join(command) for command in calls)
    assert not any("check_adapter_deps.py" in " ".join(command) for command in calls)


def test_python313_runtime_setup_dry_run_skip_adapter_deps_prints_no_adapter_commands(monkeypatch, capsys, tmp_path: Path) -> None:
    monkeypatch.setattr(setup_python313.shutil, "which", lambda _name: "/usr/bin/python3.13")

    def runner(command, **_kwargs):
        assert command[:2] == ["/usr/bin/python3.13", "-c"]
        return subprocess.CompletedProcess(command, 0, stdout="3.13.13\n", stderr="")

    result = setup_python313.main(
        [
            "--dry-run",
            "--venv",
            str(tmp_path / "venv"),
            "--skip-adapter-deps",
        ],
        runner=runner,
    )

    captured = capsys.readouterr()
    assert result == 0
    assert "install_adapter_deps.py" not in captured.out
    assert "check_adapter_deps.py" not in captured.out


def test_python313_runtime_setup_runs_systemd_install_after_dependency_setup(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(setup_python313.shutil, "which", lambda _name: "/usr/bin/python3.13")
    calls: list[list[str]] = []

    def runner(command, **_kwargs):
        calls.append(list(command))
        if command[:2] == ["/usr/bin/python3.13", "-c"]:
            return subprocess.CompletedProcess(command, 0, stdout="3.13.13\n", stderr="")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    result = setup_python313.main(
        [
            "--venv",
            str(tmp_path / "venv"),
            "--install-systemd",
            "--service-name",
            "teebotus-test.service",
            "--channels",
            "telegram,signal",
        ],
        runner=runner,
    )

    assert result == 0
    assert calls[-1] == [
        str(tmp_path / "venv" / "bin" / "python"),
        "-m",
        "TeeBotus.systemd",
        "--repo-root",
        str(setup_python313.REPO_ROOT),
        "--python",
        str(tmp_path / "venv" / "bin" / "python"),
        "--service-name",
        "teebotus-test.service",
        "--channels",
        "telegram,signal",
    ]


def test_python313_runtime_setup_systemd_default_excludes_matrix(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(setup_python313.shutil, "which", lambda _name: "/usr/bin/python3.13")
    calls: list[list[str]] = []

    def runner(command, **_kwargs):
        calls.append(list(command))
        if command[:2] == ["/usr/bin/python3.13", "-c"]:
            return subprocess.CompletedProcess(command, 0, stdout="3.13.13\n", stderr="")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    result = setup_python313.main(
        ["--venv", str(tmp_path / "venv"), "--install-systemd"],
        runner=runner,
    )

    assert result == 0
    assert calls[-1][calls[-1].index("--channels") + 1] == "telegram,signal"
