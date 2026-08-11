from __future__ import annotations

from pathlib import Path

from TeeBotus.runtime.preflight import EX_CONFIG, run_preflight


def _instance_root(tmp_path: Path) -> Path:
    instances = tmp_path / "instances"
    instance = instances / "Demo"
    instance.mkdir(parents=True)
    (instance / "Bot_Verhalten.md").write_text("# Demo\n", encoding="utf-8")
    return instances


def test_preflight_accepts_valid_instance_root_and_config(tmp_path: Path) -> None:
    instances = _instance_root(tmp_path)

    result = run_preflight(
        instances_dir=instances,
        channels="telegram",
        env_file=None,
        environ={"TEEBOTUS_INSTANCES": "Demo"},
    )

    assert result.ok is True
    assert result.exit_code == 0
    assert result.permanent is False
    assert result.errors == ()


def test_preflight_returns_config_exit_code_for_missing_or_symlinked_root(tmp_path: Path) -> None:
    missing = run_preflight(
        instances_dir=tmp_path / "missing",
        channels="telegram",
        env_file=None,
        environ={},
    )
    assert missing.ok is False
    assert missing.exit_code == EX_CONFIG
    assert missing.permanent is True

    real = _instance_root(tmp_path)
    link = tmp_path / "instances-link"
    link.symlink_to(real, target_is_directory=True)
    linked = run_preflight(instances_dir=link, channels="telegram", env_file=None, environ={})
    assert linked.exit_code == EX_CONFIG
    assert any("symlink" in error for error in linked.errors)


def test_preflight_rejects_invalid_channels_without_importing_bot(tmp_path: Path) -> None:
    instances = _instance_root(tmp_path)

    result = run_preflight(
        instances_dir=instances,
        channels="irc",
        env_file=None,
        environ={"TEEBOTUS_INSTANCES": "Demo"},
    )

    assert result.ok is False
    assert result.exit_code == EX_CONFIG
    assert any("unsupported channel" in error for error in result.errors)


def test_preflight_checks_env_permissions(tmp_path: Path) -> None:
    instances = _instance_root(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text("TELEGRAM_BOT_TOKEN_DEMO=x\n", encoding="utf-8")
    env_file.chmod(0o644)

    result = run_preflight(instances_dir=instances, channels="telegram", env_file=env_file, environ={})

    assert result.ok is False
    assert result.exit_code == EX_CONFIG
    assert any("permissions" in error for error in result.errors)
