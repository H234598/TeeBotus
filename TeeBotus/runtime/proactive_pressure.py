"""Tiny local pressure sampler for the proactive scheduler."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import time
from collections import deque
from pathlib import Path
from typing import Callable

from TeeBotus.runtime.proactive_scheduler import (
    PressureSample,
    SchedulerConfig,
    default_pressure_state_path,
    parse_cpu_times,
    parse_io_pressure,
)


class CpuPressureWindow:
    """Calculate selected-CPU busy percentage over a bounded rolling window."""

    def __init__(self, *, window_seconds: int) -> None:
        self.window_seconds = max(1, int(window_seconds))
        self._samples: deque[tuple[float, dict[int, tuple[int, ...]]]] = deque()

    def update(self, observed_at: float, counters: dict[int, tuple[int, ...]]) -> float | None:
        current = {int(cpu): tuple(values) for cpu, values in counters.items()}
        self._samples.append((float(observed_at), current))
        cutoff = float(observed_at) - self.window_seconds
        while len(self._samples) > 1 and self._samples[1][0] <= cutoff:
            self._samples.popleft()
        if len(self._samples) < 2:
            return None
        _, first = self._samples[0]
        _, last = self._samples[-1]
        total_delta = 0
        idle_delta = 0
        for cpu in set(first) & set(last):
            before = first[cpu]
            after = last[cpu]
            if len(before) != len(after) or any(new < old for old, new in zip(before, after, strict=True)):
                continue
            total = sum(new - old for old, new in zip(before, after, strict=True))
            if total <= 0:
                continue
            total_delta += total
            idle_delta += (after[3] - before[3]) + (after[4] - before[4] if len(after) > 4 else 0)
        if total_delta <= 0:
            return None
        return max(0.0, min(100.0, (total_delta - idle_delta) * 100.0 / total_delta))


def write_pressure_state(path: Path | str, sample: PressureSample) -> None:
    state_path = Path(path).expanduser().absolute()
    _assert_safe_path(state_path)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {
            "schema_version": 1,
            "cpu_percent": sample.cpu_percent,
            "io_full_avg60": sample.io_full_avg60,
            "observed_at": sample.observed_at,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=state_path.parent, delete=False) as handle:
            temporary_path = Path(handle.name)
            os.fchmod(handle.fileno(), 0o600)
            handle.write(payload)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, state_path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def sample_pressure(
    *,
    config: SchedulerConfig,
    window: CpuPressureWindow,
    now: float,
    stat_reader: Callable[[], str] = lambda: Path("/proc/stat").read_text(encoding="ascii"),
    io_reader: Callable[[], str] = lambda: Path("/proc/pressure/io").read_text(encoding="ascii"),
) -> PressureSample:
    counters = parse_cpu_times(stat_reader(), cpus=config.cpu_affinity)
    cpu_percent = window.update(now, counters)
    try:
        io_full_avg60 = parse_io_pressure(io_reader())
    except OSError:
        io_full_avg60 = None
    return PressureSample(cpu_percent, io_full_avg60, now)


def run_sampler(*, config: SchedulerConfig, state_path: Path, iterations: int | None = None) -> None:
    window = CpuPressureWindow(window_seconds=config.pressure_window_seconds)
    count = 0
    while iterations is None or count < iterations:
        now = time.time()
        try:
            sample = sample_pressure(config=config, window=window, now=now)
        except (OSError, UnicodeError, ValueError):
            sample = PressureSample(None, None, now)
        write_pressure_state(state_path, sample)
        count += 1
        if iterations is None:
            time.sleep(config.pressure_sample_interval_seconds)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sample local Linux CPU and I/O pressure for TeeBotus.")
    parser.add_argument("--config", default=None)
    parser.add_argument("--state-path", default=None)
    args = parser.parse_args(argv)
    from TeeBotus.runtime.proactive_scheduler import load_scheduler_config

    config = load_scheduler_config(args.config)
    run_sampler(config=config, state_path=Path(args.state_path).expanduser() if args.state_path else default_pressure_state_path())
    return 0


def _assert_safe_path(path: Path) -> None:
    if path.is_symlink():
        raise ValueError("pressure state must not be a symlink")
    current = Path(path.anchor)
    for part in path.parent.parts:
        if part == path.anchor:
            continue
        current /= part
        if current.is_symlink():
            raise ValueError(f"pressure state parent must not be a symlink: {current}")


if __name__ == "__main__":
    raise SystemExit(main())
