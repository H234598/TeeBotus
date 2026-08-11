from __future__ import annotations

import subprocess
from pathlib import Path

from TeeBotus.runtime import proactive_scheduler_apply


def test_apply_scheduler_config_validates_renders_verifies_and_reloads(tmp_path: Path, monkeypatch) -> None:
    config_path = tmp_path / "scheduler.json"
    unit_dir = tmp_path / "systemd"
    monkeypatch.setattr(proactive_scheduler_apply, "_user_unit_directory", lambda: unit_dir)
    calls: list[list[str]] = []

    def fake_run(argv, **_kwargs):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(proactive_scheduler_apply.subprocess, "run", fake_run)

    config = proactive_scheduler_apply.apply_scheduler_config(
        config_path=config_path,
        values={"schema_version": 1, "enabled_instances": ["Depressionsbot"]},
        repo_root=tmp_path / "repo",
        instances_dir="instances",
        channels="telegram,signal",
    )

    assert config.enabled_instances == ("Depressionsbot",)
    assert config_path.stat().st_mode & 0o777 == 0o600
    assert {path.name for path in unit_dir.iterdir()} == {
        "teebotus-proactive-pressure.service",
        "teebotus-proactive.service",
        "teebotus-proactive.timer",
        "teebotus-proactive-retry.service",
        "teebotus-proactive-retry.timer",
    }
    assert any(argv[:2] == ["systemd-analyze", "verify"] for argv in calls)
    assert ["systemctl", "--user", "daemon-reload"] in calls


def test_apply_scheduler_config_restores_config_and_units_when_reload_fails(tmp_path: Path, monkeypatch) -> None:
    config_path = tmp_path / "scheduler.json"
    unit_dir = tmp_path / "systemd"
    unit_dir.mkdir()
    config_path.write_text('{"schema_version":1,"enabled_instances":["Depressionsbot"]}\n', encoding="utf-8")
    old_unit = unit_dir / "teebotus-proactive.service"
    old_unit.write_text("old-unit\n", encoding="utf-8")
    monkeypatch.setattr(proactive_scheduler_apply, "_user_unit_directory", lambda: unit_dir)
    calls: list[list[str]] = []

    def fake_run(argv, **_kwargs):
        calls.append(list(argv))
        if argv[:3] == ["systemctl", "--user", "daemon-reload"]:
            raise subprocess.CalledProcessError(1, argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(proactive_scheduler_apply.subprocess, "run", fake_run)

    try:
        proactive_scheduler_apply.apply_scheduler_config(
            config_path=config_path,
            values={"schema_version": 1, "enabled_instances": ["OtherBot"]},
            repo_root=tmp_path / "repo",
            instances_dir="instances",
            channels="telegram,signal",
        )
    except subprocess.CalledProcessError:
        pass
    else:
        raise AssertionError("daemon-reload failure must abort apply")

    assert '"Depressionsbot"' in config_path.read_text(encoding="utf-8")
    assert old_unit.read_text(encoding="utf-8") == "old-unit\n"
    assert [path.name for path in unit_dir.iterdir()] == [old_unit.name]
