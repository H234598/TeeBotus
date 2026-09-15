from __future__ import annotations

import json
import tempfile
import time
import tracemalloc
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from TeeBotus.admin import codex_history as codex_history_module
from TeeBotus.admin.codex_history import import_codex_session_roots, watch_codex_session_roots
from TeeBotus.benchmarks.core import BenchmarkResult, result
from TeeBotus.codex_history_systemd import render_codex_history_collector_timer_units
from TeeBotus.runtime.accounts import (
    CODEX_HISTORY_OUTBOX_FILENAME,
    INSTANCE_STATE_ACCOUNT_ID,
    AccountStore,
    StaticSecretProvider,
)


def benchmark_codex_history_collector_timer_render(*, iterations: int) -> BenchmarkResult:
    render_count = max(1, int(iterations or 0))
    with tempfile.TemporaryDirectory(prefix="teebotus-bench-codex-timer-") as tmp:
        root = Path(tmp)
        repo_root = root / "repo"
        repo_root.mkdir()
        latest: Any = None

        def _render() -> None:
            nonlocal latest
            for _ in range(render_count):
                latest = render_codex_history_collector_timer_units(
                    repo_root=repo_root,
                    user_unit=True,
                    sessions_roots=(root / "sessions",),
                    interval="5min",
                    event_mode="snapshot",
                    poll_interval_seconds=0,
                )

        elapsed_ms = _timed_ms(_render)
        service_text = getattr(latest, "service_text", "")
        timer_text = getattr(latest, "timer_text", "")
        ok = (
            "Type=oneshot" in service_text
            and "--once" in service_text
            and "Restart=" not in service_text
            and "OnUnitActiveSec=5min" in timer_text
        )
        return result(
            name="codex_history_collector_timer_render",
            category="codex_history",
            iterations=render_count,
            total_ms=elapsed_ms,
            ok=bool(ok),
            errors=0 if ok else 1,
            payload_bytes=len(service_text) + len(timer_text),
            index_bytes=0,
            note="systemd collector timer render",
            details={
                "timer_name": getattr(latest, "timer_name", ""),
                "service_name": getattr(latest, "service_name", ""),
                "interval": "5min",
                "event_mode": "snapshot",
                "network_calls": 0,
            },
        )


def benchmark_codex_history_session_importer(*, iterations: int) -> BenchmarkResult:
    session_count = max(1, int(iterations or 0))
    with tempfile.TemporaryDirectory(prefix="teebotus-bench-codex-import-") as tmp:
        root = Path(tmp)
        repo_root = _setup_benchmark_repo(root / "repo")
        sessions_root = root / "sessions"
        payload_bytes = 0
        for index in range(session_count):
            path = _write_codex_session_file(
                sessions_root / f"session-{index:06d}.jsonl",
                repo_root=repo_root,
                session_id=f"bench-import-{index:06d}",
                turn_id=f"turn-import-{index:06d}",
                final_text=f"Codex benchmark import {index}\n- pytest tests/test_codex_history.py\n- Ergebnis: Benchmark Import",
            )
            payload_bytes += path.stat().st_size
        store = AccountStore(root / "accounts", "Bench", StaticSecretProvider(b"i" * 32))
        report: dict[str, Any] = {}

        def _import() -> None:
            report.update(import_codex_session_roots(store, (sessions_root,), limit=session_count))

        elapsed_ms = _timed_ms(_import)
        status_counts = report.get("status_counts", {})
        outbox_path = store.account_dir(INSTANCE_STATE_ACCOUNT_ID) / CODEX_HISTORY_OUTBOX_FILENAME
        outbox_rows = store.read_codex_history_outbox(INSTANCE_STATE_ACCOUNT_ID)
        outbox_size = outbox_path.stat().st_size if outbox_path.exists() else _json_payload_size(outbox_rows)
        imported = int(status_counts.get("imported", 0))
        ok = imported == session_count and len(outbox_rows) >= session_count
        return result(
            name="codex_history_session_importer",
            category="codex_history",
            iterations=session_count,
            total_ms=elapsed_ms,
            ok=bool(ok),
            errors=0 if ok else 1,
            payload_bytes=payload_bytes,
            index_bytes=outbox_size,
            note="import_codex_session_roots batch",
            details={
                "session_count": session_count,
                "status_counts": status_counts,
                "limit": session_count,
                "watch_mode": "import",
                "repo_root": str(repo_root),
                "sessions_root": str(sessions_root),
                "import_calls": 1,
            },
        )


def benchmark_codex_history_watcher_poll_loop(*, iterations: int) -> BenchmarkResult:
    session_count = max(1, int(iterations or 0))
    with tempfile.TemporaryDirectory(prefix="teebotus-bench-codex-watch-") as tmp:
        root = Path(tmp)
        repo_root = _setup_benchmark_repo(root / "repo")
        sessions_root = root / "sessions"
        poll_interval_seconds = 0.001
        session_file = sessions_root / "session.jsonl"
        _write_codex_session_file(
            session_file,
            repo_root=repo_root,
            session_id="bench-watch-000000",
            turn_id="turn-watch-000000",
            final_text="Codex benchmark watch\n- Erstlauf",
        )

        store = AccountStore(root / "accounts", "Bench", StaticSecretProvider(b"w" * 32))
        wrote = {"count": 1}

        def _refresh_session_file(_: float) -> None:
            if wrote["count"] >= session_count:
                return
            index = wrote["count"]
            _write_codex_session_file(
                session_file,
                repo_root=repo_root,
                session_id=f"bench-watch-{index:06d}",
                turn_id=f"turn-watch-{index:06d}",
                final_text=f"Codex benchmark watch\n- Lauf {index}",
            )
            wrote["count"] += 1

        watch_status_counts: dict[str, int] = {}

        def _accumulate_status_counts(scan_report: Mapping[str, Any]) -> None:
            current_counts = scan_report.get("status_counts")
            if not isinstance(current_counts, Mapping):
                return
            for key, value in current_counts.items():
                if isinstance(value, int):
                    watch_status_counts[str(key)] = watch_status_counts.get(str(key), 0) + int(value)

        elapsed_ms = _timed_ms(
            lambda: watch_codex_session_roots(
                store,
                (sessions_root,),
                poll_interval_seconds=poll_interval_seconds,
                max_iterations=session_count,
                follow=False,
                event_mode="snapshot",
                limit=session_count,
                sleep=_refresh_session_file,
                post_scan=_accumulate_status_counts,
            )
        )
        payload_bytes = sum(path.stat().st_size for path in sessions_root.glob("*.jsonl") if path.is_file())
        outbox_path = store.account_dir(INSTANCE_STATE_ACCOUNT_ID) / CODEX_HISTORY_OUTBOX_FILENAME
        outbox_rows = store.read_codex_history_outbox(INSTANCE_STATE_ACCOUNT_ID)
        status_counts = dict(watch_status_counts)
        outbox_size = outbox_path.stat().st_size if outbox_path.exists() else _json_payload_size(outbox_rows)
        imported = int(status_counts.get("imported", 0))
        ok = imported == wrote["count"] and len(outbox_rows) >= wrote["count"]
        return result(
            name="codex_history_watcher_poll_loop",
            category="codex_history",
            iterations=session_count,
            total_ms=elapsed_ms,
            ok=bool(ok),
            errors=0 if ok else 1,
            payload_bytes=payload_bytes,
            index_bytes=outbox_size,
            note="watch_codex_session_roots snapshot",
            details={
                "session_count": session_count,
                "status_counts": status_counts,
                "limit": session_count,
                "event_mode": "snapshot",
                "repo_root": str(repo_root),
                "sessions_root": str(sessions_root),
                "poll_interval_seconds": poll_interval_seconds,
                "iterations_requested": session_count,
                "files_written": wrote["count"],
            },
        )


def benchmark_codex_history_large_session_reader(
    *,
    iterations: int,
    file_sizes: tuple[int, ...] = (16 * 1024 * 1024 + 1, 100 * 1024 * 1024, 1024 * 1024 * 1024),
) -> BenchmarkResult:
    repetitions = max(1, int(iterations or 0))
    cases: list[dict[str, Any]] = []
    total_ms = 0.0
    total_payload_bytes = 0
    all_ok = True
    with tempfile.TemporaryDirectory(prefix="teebotus-bench-codex-large-") as tmp:
        root = Path(tmp)
        repo_root = _setup_benchmark_repo(root / "repo")
        for requested_size in file_sizes:
            path = _write_sparse_codex_session_file(
                root / "sessions" / f"session-{requested_size}.jsonl",
                repo_root=repo_root,
                file_size=max(1, int(requested_size)),
            )
            total_payload_bytes += path.stat().st_size
            case_wall_ms = 0.0
            case_cpu_ms = 0.0
            case_peak_bytes = 0
            case_bytes_read = 0
            parsed: dict[str, Any] = {}
            for _ in range(repetitions):
                tracemalloc.start()
                cpu_started = time.process_time()
                wall_started = time.perf_counter()
                parsed = codex_history_module._parse_codex_session_file(path)
                wall_ms = (time.perf_counter() - wall_started) * 1000.0
                cpu_ms = (time.process_time() - cpu_started) * 1000.0
                _current_bytes, peak_bytes = tracemalloc.get_traced_memory()
                tracemalloc.stop()
                case_wall_ms += wall_ms
                case_cpu_ms += cpu_ms
                case_peak_bytes = max(case_peak_bytes, peak_bytes)
                read_stats = parsed.get("read_stats", {})
                if isinstance(read_stats, Mapping):
                    case_bytes_read += int(read_stats.get("bytes_read", 0) or 0)
            final_messages = parsed.get("final_messages", ())
            latest_final = final_messages[-1] if isinstance(final_messages, list) and final_messages else {}
            intermediate = latest_final.get("intermediate_messages", ()) if isinstance(latest_final, Mapping) else ()
            actual_size = path.stat().st_size
            average_bytes_read = case_bytes_read // repetitions
            case_ok = (
                len(final_messages) == 1
                and isinstance(intermediate, Sequence)
                and len(intermediate) == 12
                and 0 < average_bytes_read < actual_size
            )
            all_ok = all_ok and case_ok
            total_ms += case_wall_ms
            cases.append(
                {
                    "file_size": actual_size,
                    "bytes_read": average_bytes_read,
                    "read_ratio": average_bytes_read / actual_size,
                    "wall_ms": case_wall_ms / repetitions,
                    "process_cpu_ms": case_cpu_ms / repetitions,
                    "peak_python_bytes": case_peak_bytes,
                    "final_messages": len(final_messages),
                    "commentary_messages": len(intermediate) if isinstance(intermediate, Sequence) else 0,
                    "mode": str(parsed.get("read_stats", {}).get("mode") or ""),
                    "ok": case_ok,
                }
            )
    return result(
        name="codex_history_large_session_reader",
        category="codex_history",
        iterations=len(file_sizes) * repetitions,
        total_ms=total_ms,
        ok=all_ok,
        errors=0 if all_ok else 1,
        payload_bytes=total_payload_bytes,
        index_bytes=0,
        note="bounded sparse JSONL backscan",
        details={
            "cases": cases,
            "file_sizes": list(file_sizes),
            "repetitions": repetitions,
            "network_calls": 0,
        },
    )


def _write_codex_session_file(
    path: Path,
    *,
    repo_root: Path,
    session_id: str,
    turn_id: str,
    final_text: str,
) -> Path:
    rows: list[dict[str, Any]] = [
        {"type": "session_meta", "payload": {"id": session_id, "cwd": str(repo_root)}},
        {"type": "turn_context", "payload": {"turn_id": turn_id}},
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": final_text}],
            },
        },
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    return path


def _write_sparse_codex_session_file(path: Path, *, repo_root: Path, file_size: int) -> Path:
    commentary = [f"Benchmark commentary {index}: " + (str(index) * 120) for index in range(12)]
    rows: list[dict[str, Any]] = [
        {"type": "turn_context", "payload": {"turn_id": "turn-large-benchmark"}},
        *[
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "phase": "commentary",
                    "content": [{"type": "output_text", "text": text}],
                },
            }
            for text in commentary
        ],
    ]
    filler = {
        "type": "response_item",
        "payload": {"type": "function_call_output", "output": "x" * 384},
    }
    filler_line = (json.dumps(filler, ensure_ascii=False) + "\n").encode("utf-8")
    tail = b"".join((json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8") for row in rows)
    filler_bytes = max(0, 1200 * 1024 - len(tail))
    tail += filler_line * ((filler_bytes + len(filler_line) - 1) // len(filler_line))
    final_row = {
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": "assistant",
            "phase": "final_answer",
            "content": [{"type": "output_text", "text": "Sparse large-session benchmark complete."}],
        },
    }
    tail += (json.dumps(final_row, ensure_ascii=False) + "\n").encode("utf-8")
    session_meta = (
        json.dumps(
            {"type": "session_meta", "payload": {"id": f"bench-large-{file_size}", "cwd": str(repo_root)}},
            ensure_ascii=False,
        )
        + "\n"
    ).encode("utf-8")
    tail_start = file_size - len(tail)
    if tail_start <= len(session_meta):
        raise ValueError(f"file_size must exceed {len(session_meta) + len(tail)} bytes")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        handle.write(session_meta)
        marker_offset = 512 * 1024
        while marker_offset < tail_start:
            handle.seek(marker_offset)
            handle.write(b"\n")
            marker_offset += 512 * 1024
        handle.seek(tail_start - 1)
        handle.write(b"\n")
        handle.seek(tail_start)
        handle.write(tail)
    return path


def _setup_benchmark_repo(repo_root: Path) -> Path:
    repo_root.mkdir(parents=True, exist_ok=True)
    (repo_root / "pyproject.toml").write_text(
        "\n".join(
            [
                "[project]",
                'name = "codex-history-benchmark"',
                'version = "3.0.0"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    return repo_root


def _timed_ms(func: Callable[[], Any]) -> float:
    start = time.perf_counter()
    func()
    return (time.perf_counter() - start) * 1000


def _json_payload_size(rows: list[dict[str, Any]]) -> int:
    if not rows:
        return 0
    return len(json.dumps(rows, ensure_ascii=False, sort_keys=True).encode("utf-8"))


__all__ = [
    "benchmark_codex_history_collector_timer_render",
    "benchmark_codex_history_session_importer",
    "benchmark_codex_history_watcher_poll_loop",
]
