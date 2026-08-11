from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from TeeBotus.runtime.proactive_scheduler import ConfigError, FastPathSignals, PressureSample, SchedulerConfig
from TeeBotus.runtime import proactive_scheduler_runtime as scheduler_runtime
from TeeBotus.runtime.proactive_scheduler_runtime import run_scheduler_once


def test_idle_scheduler_does_not_call_heavy_runner_or_import_proactive(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "instances": {
                    "Depressionsbot": {
                        "source_revision": "same",
                        "last_run_at": 100.0,
                        "next_crawl_at": 1_000.0,
                        "crawl_level": 1,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    calls: list[str] = []
    marker_reader = getattr(scheduler_runtime, "instance_fast_path_signals", None)
    assert callable(marker_reader)

    report = run_scheduler_once(
        instances_dir=tmp_path / "instances",
        config=SchedulerConfig(source="test"),
        state_path=state_path,
        now=200.0,
        revision_provider=lambda _path: "same",
        heavy_runner=lambda instance: calls.append(instance) or 0,
    )

    assert report.ok is True
    assert report.heavy_started is False
    assert report.reasons == ("Depressionsbot:idle",)
    assert calls == []
    assert "TeeBotus.proactive" not in sys.modules


def test_changed_marker_runs_heavy_work_and_resets_crawl_backoff(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "instances": {
                    "Depressionsbot": {
                        "source_revision": "old",
                        "last_run_at": 100.0,
                        "next_crawl_at": 1_000.0,
                        "crawl_level": 4,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    calls: list[str] = []
    config = replace(SchedulerConfig(source="test"), crawl_intervals_seconds=(300, 600, 1_200))

    report = run_scheduler_once(
        instances_dir=tmp_path / "instances",
        config=config,
        state_path=state_path,
        now=200.0,
        revision_provider=lambda _path: "new",
        heavy_runner=lambda instance: calls.append(instance) or 0,
    )

    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    checkpoint = persisted["instances"]["Depressionsbot"]
    assert report.heavy_started is True
    assert report.reasons == ("Depressionsbot:change_marker",)
    assert calls == ["Depressionsbot"]
    assert checkpoint["crawl_level"] == 0
    assert checkpoint["next_crawl_at"] == 500.0


def test_successful_idle_crawl_advances_backoff_and_failure_keeps_checkpoint(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "instances": {
                    "Depressionsbot": {
                        "source_revision": "same",
                        "last_run_at": 100.0,
                        "next_crawl_at": 150.0,
                        "crawl_level": 0,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    config = replace(SchedulerConfig(source="test"), crawl_intervals_seconds=(50, 100, 200))

    success = run_scheduler_once(
        instances_dir=tmp_path / "instances",
        config=config,
        state_path=state_path,
        now=150.0,
        revision_provider=lambda _path: "same",
        heavy_runner=lambda _instance: 0,
    )
    persisted_after_success = json.loads(state_path.read_text(encoding="utf-8"))
    assert success.ok is True
    assert persisted_after_success["instances"]["Depressionsbot"]["crawl_level"] == 1
    assert persisted_after_success["instances"]["Depressionsbot"]["next_crawl_at"] == 250.0

    failure = run_scheduler_once(
        instances_dir=tmp_path / "instances",
        config=config,
        state_path=state_path,
        now=250.0,
        revision_provider=lambda _path: "same",
        heavy_runner=lambda _instance: 1,
    )
    persisted_after_failure = json.loads(state_path.read_text(encoding="utf-8"))
    assert failure.ok is False
    assert persisted_after_failure == persisted_after_success


def test_heavy_runner_exception_is_bounded_and_keeps_checkpoint(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    initial = {
        "schema_version": 1,
        "instances": {
            "Depressionsbot": {
                "source_revision": "same",
                "last_run_at": 100.0,
                "next_crawl_at": 150.0,
                "crawl_level": 0,
            }
        },
    }
    state_path.write_text(json.dumps(initial), encoding="utf-8")

    def raising_runner(_instance: str) -> int:
        raise RuntimeError("provider failure")

    report = run_scheduler_once(
        instances_dir=tmp_path / "instances",
        config=replace(SchedulerConfig(source="test"), crawl_intervals_seconds=(50, 100, 200)),
        state_path=state_path,
        now=150.0,
        revision_provider=lambda _path: "same",
        heavy_runner=raising_runner,
    )

    assert report.ok is False
    assert report.heavy_started is True
    assert report.reasons == ("Depressionsbot:crawl_due:failed",)
    assert json.loads(state_path.read_text(encoding="utf-8")) == initial


def test_scheduler_state_rejects_symlinked_parent(tmp_path: Path) -> None:
    real_state_dir = tmp_path / "real-state"
    real_state_dir.mkdir()
    linked_state_dir = tmp_path / "state"
    linked_state_dir.symlink_to(real_state_dir, target_is_directory=True)

    with pytest.raises(ConfigError, match="parent"):
        run_scheduler_once(
            instances_dir=tmp_path / "instances",
            config=SchedulerConfig(source="test"),
            state_path=linked_state_dir / "scheduler.json",
            now=100.0,
            revision_provider=lambda _path: "same",
            heavy_runner=lambda _instance: 0,
        )


def test_instance_fast_path_signals_detect_due_account_marker(tmp_path: Path) -> None:
    marker_dir = tmp_path / "data" / "runtime" / "proactive-scheduler"
    marker_dir.mkdir(parents=True)
    (marker_dir / "account.json").write_text(
        json.dumps({"schema_version": 1, "next_due_at": 100.0}),
        encoding="utf-8",
    )

    marker_reader = getattr(scheduler_runtime, "instance_fast_path_signals", None)
    assert callable(marker_reader)
    signals = marker_reader(tmp_path, now=200.0)

    assert signals.due_outbox == 1


def test_instance_fast_path_rejects_too_many_markers(tmp_path: Path) -> None:
    marker_dir = tmp_path / "data" / "runtime" / "proactive-scheduler"
    marker_dir.mkdir(parents=True)
    for index in range(scheduler_runtime.MAX_FAST_PATH_MARKERS + 1):
        (marker_dir / f"{index}.json").write_text(
            json.dumps({"schema_version": 1}),
            encoding="utf-8",
        )

    marker_reader = getattr(scheduler_runtime, "instance_fast_path_signals", None)
    assert callable(marker_reader)
    with pytest.raises(ConfigError, match="too many"):
        marker_reader(tmp_path, now=200.0)


def test_instance_fast_path_rejects_symlinked_marker_parent(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    marker_dir = outside / "runtime" / "proactive-scheduler"
    marker_dir.mkdir(parents=True)
    (tmp_path / "data").symlink_to(outside, target_is_directory=True)

    marker_reader = getattr(scheduler_runtime, "instance_fast_path_signals", None)
    assert callable(marker_reader)
    with pytest.raises(ConfigError, match="parent"):
        marker_reader(tmp_path, now=200.0)


def test_instance_source_revision_rejects_symlinked_account_parent(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    accounts = tmp_path / "data" / "accounts"
    accounts.parent.mkdir()
    accounts.symlink_to(outside, target_is_directory=True)

    with pytest.raises(ConfigError, match="must not be a symlink"):
        scheduler_runtime.instance_source_revision(tmp_path)


def test_instance_source_revision_rejects_symlinked_source_file(tmp_path: Path) -> None:
    outside = tmp_path / "outside.sqlite3"
    outside.write_bytes(b"external")
    accounts = tmp_path / "data" / "accounts"
    accounts.mkdir(parents=True)
    (accounts / "Account_Memory.sqlite3").symlink_to(outside)

    with pytest.raises(ConfigError, match="must not be a symlink"):
        scheduler_runtime.instance_source_revision(tmp_path)


def test_due_account_marker_bypasses_crawl_backoff(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "instances": {
                    "Depressionsbot": {
                        "source_revision": "same",
                        "next_crawl_at": 1_000.0,
                        "crawl_level": 4,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    marker_dir = tmp_path / "Depressionsbot" / "data" / "runtime" / "proactive-scheduler"
    marker_dir.mkdir(parents=True)
    (marker_dir / "account.json").write_text(
        json.dumps({"schema_version": 1, "next_due_at": 100.0}),
        encoding="utf-8",
    )
    calls: list[str] = []
    marker_reader = getattr(scheduler_runtime, "instance_fast_path_signals", None)
    assert callable(marker_reader)

    report = run_scheduler_once(
        instances_dir=tmp_path,
        config=SchedulerConfig(source="test"),
        state_path=state_path,
        now=200.0,
        revision_provider=lambda _path: "same",
        heavy_runner=lambda instance: calls.append(instance) or 0,
        fast_path_provider=marker_reader,
    )

    assert report.heavy_started is True
    assert report.reasons == ("Depressionsbot:due_outbox",)
    assert calls == ["Depressionsbot"]


def test_high_pressure_defers_background_crawl_and_persists_defer_start(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "instances": {
                    "Depressionsbot": {
                        "source_revision": "same",
                        "next_crawl_at": 100.0,
                        "crawl_level": 1,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    calls: list[str] = []
    config = replace(SchedulerConfig(source="test"), max_deferral_seconds=1_000)

    report = run_scheduler_once(
        instances_dir=tmp_path,
        config=config,
        state_path=state_path,
        now=200.0,
        revision_provider=lambda _path: "same",
        heavy_runner=lambda instance: calls.append(instance) or 0,
        pressure_provider=lambda: PressureSample(90.0, 90.0, 200.0),
    )

    checkpoint = json.loads(state_path.read_text(encoding="utf-8"))["instances"]["Depressionsbot"]
    assert report.heavy_started is False
    assert report.reasons == ("Depressionsbot:pressure_high",)
    assert checkpoint["pressure_deferred_since"] == 200.0
    assert calls == []


def test_high_pressure_does_not_defer_due_outbox_work(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "instances": {
                    "Depressionsbot": {
                        "source_revision": "same",
                        "next_crawl_at": 1_000.0,
                        "crawl_level": 1,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    marker_dir = tmp_path / "Depressionsbot" / "data" / "runtime" / "proactive-scheduler"
    marker_dir.mkdir(parents=True)
    (marker_dir / "account.json").write_text(
        json.dumps({"schema_version": 1, "next_due_at": 100.0}),
        encoding="utf-8",
    )
    calls: list[str] = []

    report = run_scheduler_once(
        instances_dir=tmp_path,
        config=SchedulerConfig(source="test"),
        state_path=state_path,
        now=200.0,
        revision_provider=lambda _path: "same",
        heavy_runner=lambda instance: calls.append(instance) or 0,
        pressure_provider=lambda: PressureSample(90.0, 90.0, 200.0),
    )

    assert report.heavy_started is True
    assert report.reasons == ("Depressionsbot:due_outbox",)
    assert calls == ["Depressionsbot"]


def test_high_pressure_does_not_defer_checkpoint_recovery(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps({"schema_version": 1, "instances": {"Depressionsbot": {"source_revision": "same", "next_crawl_at": 1_000.0}}}),
        encoding="utf-8",
    )
    calls: list[str] = []

    report = run_scheduler_once(
        instances_dir=tmp_path,
        config=SchedulerConfig(source="test"),
        state_path=state_path,
        now=200.0,
        revision_provider=lambda _path: "same",
        heavy_runner=lambda instance: calls.append(instance) or 0,
        fast_path_provider=lambda _path, _now: FastPathSignals(checkpoint_pending=True),
        pressure_provider=lambda: PressureSample(90.0, 90.0, 200.0),
    )

    assert report.heavy_started is True
    assert report.reasons == ("Depressionsbot:checkpoint_pending",)
    assert calls == ["Depressionsbot"]
