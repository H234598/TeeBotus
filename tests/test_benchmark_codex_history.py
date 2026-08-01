from __future__ import annotations

from TeeBotus.admin import codex_history as codex_history_module
from TeeBotus.benchmarks.codex_history import benchmark_codex_history_large_session_reader


def test_large_session_reader_benchmark_reports_bounded_io(monkeypatch) -> None:
    monkeypatch.setattr(codex_history_module, "CODEX_SESSION_LARGE_FILE_THRESHOLD_BYTES", 1024 * 1024)

    benchmark = benchmark_codex_history_large_session_reader(
        iterations=1,
        file_sizes=(8 * 1024 * 1024, 12 * 1024 * 1024),
    )

    assert benchmark["ok"] is True
    assert benchmark["mode"] == "local"
    assert benchmark["details"]["network_calls"] == 0
    assert len(benchmark["details"]["cases"]) == 2
    for case in benchmark["details"]["cases"]:
        assert case["final_messages"] == 1
        assert case["commentary_messages"] == 12
        assert 0 < case["bytes_read"] < case["file_size"]
        assert case["process_cpu_ms"] >= 0
        assert case["peak_python_bytes"] > 0
