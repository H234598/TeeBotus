from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from TeeBotus.runtime.proactive_scheduler import (
    ConfigError,
    default_pressure_state_path,
    FastPathSignals,
    PressureSample,
    load_scheduler_config,
    parse_cpu_times,
    parse_io_pressure,
    pressure_decision,
    read_pressure_state,
    fast_path_decision,
    write_scheduler_config,
)
from TeeBotus.runtime.proactive_pressure import CpuPressureWindow, write_pressure_state


def test_missing_scheduler_config_uses_depressionsbot_default(tmp_path: Path) -> None:
    config = load_scheduler_config(tmp_path / "scheduler.json", environ={})

    assert config.source == "default"
    assert config.enabled_instances == ("Depressionsbot",)
    assert config.fast_interval_seconds == 300


def test_environment_compatibility_is_used_without_central_config(tmp_path: Path) -> None:
    config = load_scheduler_config(
        tmp_path / "scheduler.json",
        environ={"TEEBOTUS_PROACTIVE_AGENT_INSTANCES": "BotA,BotB"},
    )

    assert config.source == "environment"
    assert config.enabled_instances == ("BotA", "BotB")


def test_central_config_overrides_environment(tmp_path: Path) -> None:
    path = tmp_path / "scheduler.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "enabled_instances": ["Depressionsbot"],
                "worker_count": 2,
                "fast_interval_seconds": 600,
            }
        ),
        encoding="utf-8",
    )

    config = load_scheduler_config(
        path,
        environ={"TEEBOTUS_PROACTIVE_AGENT_INSTANCES": "OtherBot"},
    )

    assert config.source == "central"
    assert config.enabled_instances == ("Depressionsbot",)
    assert config.worker_count == 2
    assert config.fast_interval_seconds == 600


def test_central_config_rejects_unknown_keys_and_invalid_types(tmp_path: Path) -> None:
    path = tmp_path / "scheduler.json"
    path.write_text(json.dumps({"schema_version": 1, "worker_count": True}), encoding="utf-8")

    with pytest.raises(ConfigError, match="worker_count"):
        load_scheduler_config(path, environ={})

    path.write_text(json.dumps({"schema_version": 1, "not_a_setting": 1}), encoding="utf-8")
    with pytest.raises(ConfigError, match="unknown"):
        load_scheduler_config(path, environ={})


def test_central_config_rejects_symlink_and_oversized_file(tmp_path: Path) -> None:
    target = tmp_path / "real.json"
    target.write_text("{}", encoding="utf-8")
    link = tmp_path / "scheduler.json"
    link.symlink_to(target)

    with pytest.raises(ConfigError, match="symlink"):
        load_scheduler_config(link, environ={})

    link.unlink()
    link.write_text("x" * 65_537, encoding="utf-8")
    with pytest.raises(ConfigError, match="large"):
        load_scheduler_config(link, environ={})


def test_cpu_times_and_io_pressure_are_parsed_without_heavy_runtime_imports() -> None:
    cpu = parse_cpu_times(
        "cpu8 100 5 20 875 2 1 1 0\n"
        "cpu9 50 0 10 940 0 0 0 0\n",
        cpus=(8, 9),
    )
    io = parse_io_pressure("some avg10=1.00 avg60=2.00 avg300=3.00 total=10\nfull avg10=4.00 avg60=5.00 avg300=6.00 total=20\n")

    assert cpu[8] == (100, 5, 20, 875, 2, 1, 1, 0)
    assert cpu[9][3] == 940
    assert io == 5.0


def test_pressure_high_blocks_noncritical_work_until_max_deferral() -> None:
    sample = PressureSample(cpu_percent=75.0, io_full_avg60=10.0, observed_at=100.0)

    blocked = pressure_decision(
        sample,
        now=500.0,
        deferred_since=100.0,
        max_defer_seconds=1_000.0,
        max_age_seconds=2_000.0,
    )
    released = pressure_decision(
        sample,
        now=1_101.0,
        deferred_since=100.0,
        max_defer_seconds=1_000.0,
        max_age_seconds=2_000.0,
    )

    assert blocked.allow_noncritical is False
    assert blocked.reason == "pressure_high"
    assert released.allow_noncritical is True
    assert released.reason == "max_deferral_reached"


def test_unknown_or_stale_pressure_does_not_block_work() -> None:
    unknown = PressureSample(cpu_percent=None, io_full_avg60=None, observed_at=0.0)
    stale = PressureSample(cpu_percent=90.0, io_full_avg60=90.0, observed_at=1.0)

    assert pressure_decision(unknown, now=100.0, deferred_since=None, max_defer_seconds=100).reason == "pressure_unknown"
    assert pressure_decision(stale, now=100.0, deferred_since=None, max_defer_seconds=100, max_age_seconds=10).reason == "pressure_unknown"


def test_cpu_pressure_window_uses_selected_cpus_and_rolling_delta() -> None:
    window = CpuPressureWindow(window_seconds=60)

    assert window.update(100.0, {8: (100, 0, 0, 900), 9: (100, 0, 0, 900)}) is None
    assert window.update(105.0, {8: (100, 0, 100, 900), 9: (100, 0, 0, 1_000)}) == pytest.approx(50.0)
    assert window.update(170.0, {8: (100, 0, 200, 900), 9: (100, 0, 0, 1_100)}) == pytest.approx(50.0)


def test_pressure_state_round_trip_and_symlink_rejection(tmp_path: Path) -> None:
    path = tmp_path / "pressure.json"
    sample = PressureSample(cpu_percent=42.5, io_full_avg60=3.0, observed_at=123.0)
    write_pressure_state(path, sample)

    assert read_pressure_state(path) == sample
    link = tmp_path / "pressure-link.json"
    link.symlink_to(path)
    with pytest.raises(ConfigError, match="symlink"):
        read_pressure_state(link)


def test_default_pressure_state_prefers_volatile_runtime(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))

    assert default_pressure_state_path() == tmp_path / "runtime" / "teebotus" / "proactive-pressure.json"


def test_fast_path_reports_only_workful_signals() -> None:
    empty = fast_path_decision(FastPathSignals())
    due = fast_path_decision(FastPathSignals(due_outbox=1))
    marker = fast_path_decision(FastPathSignals(change_marker_changed=True))

    assert empty.has_work is False
    assert due.has_work is True
    assert "due_outbox" in due.reasons
    assert marker.has_work is True
    assert marker.crawl_due is True


def test_scheduler_config_write_is_validated_atomic_and_owner_only(tmp_path: Path) -> None:
    path = tmp_path / "scheduler.json"
    config = write_scheduler_config(
        path,
        {"schema_version": 1, "enabled_instances": ["Depressionsbot"], "worker_count": 2},
    )

    assert config.worker_count == 2
    assert load_scheduler_config(path, environ={}).worker_count == 2
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not list(tmp_path.glob(".scheduler.json.*.tmp"))


def test_scheduler_config_write_rejects_symlink_and_invalid_update(tmp_path: Path) -> None:
    target = tmp_path / "target.json"
    target.write_text("{}", encoding="utf-8")
    link = tmp_path / "scheduler.json"
    link.symlink_to(target)

    with pytest.raises(ConfigError, match="symlink"):
        write_scheduler_config(link, {})

    path = tmp_path / "valid.json"
    write_scheduler_config(path, {"schema_version": 1, "worker_count": 2})
    before = path.read_text(encoding="utf-8")
    with pytest.raises(ConfigError, match="worker_count"):
        write_scheduler_config(path, {"worker_count": True})
    assert path.read_text(encoding="utf-8") == before
