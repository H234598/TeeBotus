from __future__ import annotations

import importlib
import json
import urllib.error
import urllib.request

import pytest

from TeeBotus.benchmarks import suite as benchmark_suite
from TeeBotus.benchmarks.core import result
from TeeBotus.benchmarks.reporting import render_markdown
from scripts import run_benchmarks as benchmark_cli


def _ollama_module():
    return importlib.import_module("TeeBotus.benchmarks.ollama")


def test_ollama_cost_per_million_uses_hourly_power_and_fixed_cost() -> None:
    ollama = _ollama_module()

    costs = ollama.calculate_ollama_costs(tokens_per_hour=720_000, power_watts=100)

    assert costs["hourly_cost_eur"] == pytest.approx(0.224)
    assert costs["cost_per_million_output_tokens_eur"] == pytest.approx(0.224 / 0.72)


def test_live_ollama_benchmark_uses_provider_eval_metrics(monkeypatch) -> None:
    ollama = _ollama_module()
    requests = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, size: int) -> bytes:
            assert size == ollama.MAX_OLLAMA_RESPONSE_BYTES + 1
            return json.dumps(
                {
                    "response": "Messung",
                    "eval_count": 120,
                    "eval_duration": 2_000_000_000,
                }
            ).encode("utf-8")

    def fake_open(request, *, timeout_seconds):  # noqa: ANN001
        requests.append((request, timeout_seconds))
        return Response()

    monkeypatch.setattr(ollama, "_open_ollama_request", fake_open)

    measured = ollama.benchmark_ollama_live(model="llama3.2:3b", power_watts=100)

    assert measured["ok"] is True
    assert measured["mode"] == "live_ollama"
    assert measured["details"]["output_tokens"] == 120
    assert measured["details"]["tokens_per_second"] == pytest.approx(60.0)
    assert measured["details"]["tokens_per_hour"] == pytest.approx(216_000.0)
    assert measured["details"]["hourly_cost_eur"] == pytest.approx(0.224)
    assert measured["details"]["cost_per_million_output_tokens_eur"] == pytest.approx(0.224 / 0.216)
    assert measured["details"]["power_source"] == "manual_input"
    assert measured["details"]["network_calls"] == 1
    assert measured["details"]["remote_calls"] == 0
    assert len(requests) == 1
    request, timeout = requests[0]
    assert request.full_url == "http://127.0.0.1:11434/api/generate"
    assert timeout == 120.0
    assert json.loads(request.data) == {
        "model": "llama3.2:3b",
        "options": {"num_predict": 128, "temperature": 0},
        "prompt": ollama.OLLAMA_BENCHMARK_PROMPT,
        "stream": False,
    }


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"model": "", "power_watts": 100}, "model is required"),
        ({"model": "llama3.2:3b", "power_watts": 0}, "power_watts must be > 0"),
        (
            {"model": "llama3.2:3b", "power_watts": 100, "base_url": "https://ollama.example"},
            "host must be loopback",
        ),
    ],
)
def test_live_ollama_benchmark_skips_invalid_configuration_without_request(monkeypatch, kwargs, reason) -> None:
    ollama = _ollama_module()

    def fail_open(*_args, **_kwargs):
        raise AssertionError("Ollama request must not run")

    monkeypatch.setattr(ollama, "_open_ollama_request", fail_open)

    measured = ollama.benchmark_ollama_live(**kwargs)

    assert measured["skipped"] is True
    assert reason in measured["reason"]
    assert measured["details"]["network_calls"] == 0


def test_live_ollama_benchmark_rejects_oversized_response(monkeypatch) -> None:
    ollama = _ollama_module()

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, size: int) -> bytes:
            assert size == ollama.MAX_OLLAMA_RESPONSE_BYTES + 1
            return b"x" * size

    monkeypatch.setattr(ollama, "_open_ollama_request", lambda *_args, **_kwargs: Response())

    measured = ollama.benchmark_ollama_live(model="llama3.2:3b", power_watts=100)

    assert measured["ok"] is False
    assert measured["errors"] == 1
    assert measured["reason"] == "Ollama response exceeds 1048576 bytes"


def test_ollama_live_opener_rejects_redirects() -> None:
    ollama = _ollama_module()
    request = urllib.request.Request("http://127.0.0.1:11434/api/generate")

    with pytest.raises(urllib.error.HTTPError, match="redirects are disabled"):
        ollama._NoRedirectHandler().redirect_request(
            request,
            None,
            302,
            "redirect",
            {},
            "https://example.test/steal",
        )


def test_ollama_url_normalization_preserves_ipv6_brackets() -> None:
    ollama = _ollama_module()

    assert ollama._normalize_ollama_base_url("http://[::1]:11434") == "http://[::1]:11434"


def test_suite_runs_ollama_only_for_explicit_non_quick_live_mode(monkeypatch) -> None:
    calls = []

    def fake_ollama_live(**kwargs):
        calls.append(kwargs)
        return result(
            name="ollama_generation_live",
            category="ollama",
            iterations=1,
            total_ms=1.0,
            mode="live_ollama",
            details={"network_calls": 1, "provider_calls": 1, "remote_calls": 0, "llm_calls": 1},
        )

    monkeypatch.setattr(benchmark_suite, "_benchmark_ollama_live", fake_ollama_live, raising=False)

    quick = benchmark_suite.run_benchmarks(
        entries=1,
        iterations=1,
        quick=True,
        live_ollama=True,
        ollama_model="llama3.2:3b",
        ollama_base_url="http://user:secret@127.0.0.1:11434",
        ollama_power_watts=100,
    )
    live = benchmark_suite.run_benchmarks(
        entries=1,
        iterations=1,
        quick=False,
        live_ollama=True,
        ollama_model="llama3.2:3b",
        ollama_power_watts=100,
    )

    assert calls == [
        {
            "base_url": "http://127.0.0.1:11434",
            "electricity_eur_per_kwh": 0.24,
            "fixed_eur_per_hour": 0.2,
            "model": "llama3.2:3b",
            "power_watts": 100,
        }
    ]
    assert quick["live_ollama"] is False
    assert quick["ollama"]["target"] == "127.0.0.1:11434"
    assert "secret" not in json.dumps(quick["ollama"])
    assert "ollama_generation_live" not in {entry["name"] for entry in quick["results"]}
    assert live["live_ollama"] is True
    assert live["include_live"] is True
    assert live["ollama"] == {
        "electricity_eur_per_kwh": 0.24,
        "fixed_eur_per_hour": 0.2,
        "model": "llama3.2:3b",
        "power_watts": 100.0,
        "target": "127.0.0.1:11434",
    }
    assert "ollama_generation_live" in {entry["name"] for entry in live["results"]}
    assert "- live_ollama: True" in render_markdown(live)


def test_cli_forwards_explicit_ollama_live_configuration(monkeypatch) -> None:
    captured = {}

    def fake_run_benchmarks(**kwargs):
        captured.update(kwargs)
        return {"ok": True, "quick": False, "results": []}

    monkeypatch.setattr(benchmark_cli, "run_benchmarks", fake_run_benchmarks)
    monkeypatch.setattr(benchmark_cli, "render_markdown", lambda _suite: "# benchmark\n")

    exit_code = benchmark_cli.main(
        [
            "--live-ollama",
            "--ollama-model",
            "llama3.2:3b",
            "--ollama-power-watts",
            "100",
            "--ollama-electricity-eur-per-kwh",
            "0.30",
            "--ollama-fixed-eur-per-hour",
            "0.10",
            "--no-obsidian",
            "--no-admin-notify",
        ]
    )

    assert exit_code == 0
    assert captured["live_ollama"] is True
    assert captured["ollama_model"] == "llama3.2:3b"
    assert captured["ollama_power_watts"] == 100.0
    assert captured["ollama_electricity_eur_per_kwh"] == 0.30
    assert captured["ollama_fixed_eur_per_hour"] == 0.10
