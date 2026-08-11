from __future__ import annotations

from pathlib import Path

import pytest

from TeeBotus.history_dispatcher_provider_v2_systemd import (
    CANONICAL_INSTANCE,
    main,
    render_provider_v2_systemd_units,
)


def test_provider_v2_unit_runs_dispatch_not_watch(tmp_path: Path) -> None:
    units = render_provider_v2_systemd_units(repo_root=tmp_path)

    assert units.service_name == "teebotus-history-provider-v2.service"
    assert units.timer_name == "teebotus-history-provider-v2.timer"
    assert "Type=oneshot" in units.service_text
    assert "codex-history dispatch" in units.service_text
    assert "codex-history watch" not in units.service_text
    assert "TEEBOTUS_HISTORY_DISPATCHER_MODE=provider_v2" in units.service_text
    assert "MemoryHigh=256M" in units.service_text
    assert "MemoryMax=512M" in units.service_text


def test_provider_v2_unit_targets_only_canonical_logger_instance(tmp_path: Path) -> None:
    units = render_provider_v2_systemd_units(repo_root=tmp_path, instance=CANONICAL_INSTANCE, limit=20)

    assert "--instance TeeBotus_Logger" in units.service_text
    assert "--limit 20" in units.service_text
    with pytest.raises(ValueError, match="canonical instance"):
        render_provider_v2_systemd_units(repo_root=tmp_path, instance="TBL")


def test_provider_v2_unit_is_oneshot_and_low_priority(tmp_path: Path) -> None:
    units = render_provider_v2_systemd_units(repo_root=tmp_path, interval="60s")

    assert "Nice=10" in units.service_text
    assert "CPUWeight=10" in units.service_text
    assert "IOWeight=10" in units.service_text
    assert "OnBootSec=2min" in units.timer_text
    assert "OnUnitActiveSec=60s" in units.timer_text
    assert "RandomizedDelaySec=10s" in units.timer_text
    assert "Persistent=true" in units.timer_text


def test_provider_v2_timer_is_not_enabled_without_explicit_flag(monkeypatch, tmp_path: Path, capsys) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr("TeeBotus.history_dispatcher_provider_v2_systemd.Path.home", lambda: tmp_path / "home")
    monkeypatch.setattr(
        "TeeBotus.history_dispatcher_provider_v2_systemd.subprocess.run",
        lambda command, **_kwargs: calls.append(list(command)),
    )

    assert main(["--repo-root", str(tmp_path)]) == 0
    assert calls == []
    assert "wrote" in capsys.readouterr().out
    assert (tmp_path / "home" / ".config" / "systemd" / "user" / "teebotus-history-provider-v2.timer").is_file()


def test_provider_v2_unit_does_not_reference_sessions_roots(tmp_path: Path) -> None:
    units = render_provider_v2_systemd_units(repo_root=tmp_path)

    assert "sessions-root" not in units.service_text
    assert ".codex" not in units.service_text


def test_provider_v2_enable_requires_existing_canonical_instance(monkeypatch, tmp_path: Path, capsys) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(
        "TeeBotus.history_dispatcher_provider_v2_systemd.subprocess.run",
        lambda command, **_kwargs: calls.append(list(command)),
    )

    result = main(["--repo-root", str(tmp_path), "--enable"])

    assert result == 2
    assert "canonical instance" in capsys.readouterr().err
    assert calls == []


def test_provider_v2_enable_targets_timer_after_validation(monkeypatch, tmp_path: Path) -> None:
    instances = tmp_path / "instances"
    (instances / CANONICAL_INSTANCE).mkdir(parents=True)
    home = tmp_path / "home"
    calls: list[list[str]] = []
    monkeypatch.setattr("TeeBotus.history_dispatcher_provider_v2_systemd.Path.home", lambda: home)
    monkeypatch.setattr(
        "TeeBotus.history_dispatcher_provider_v2_systemd.subprocess.run",
        lambda command, **_kwargs: calls.append(list(command)),
    )

    assert main(["--repo-root", str(tmp_path), "--enable"]) == 0
    assert calls == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "--now", "teebotus-history-provider-v2.timer"],
    ]
