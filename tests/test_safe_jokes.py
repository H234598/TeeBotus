from __future__ import annotations

from typing import Any

from TeeBotus.instructions import DEFAULT_HELP_LINES
from TeeBotus.runtime.safe_jokes import SafeJokeDecision, build_safe_joke_reply


class PreferenceStore:
    def __init__(self, entries: list[dict[str, Any]]) -> None:
        self.entries = entries
        self.requested_ids: list[str] = []

    def read_memory_index(self, _account_id: str) -> dict[str, Any]:
        ids = [str(entry["id"]) for entry in self.entries]
        return {
            "scope": "account",
            "index": {
                "recent_ids": ids,
                "entries": {
                    str(entry["id"]): {"kind": str(entry.get("kind") or "")}
                    for entry in self.entries
                },
            },
        }

    def read_memory_entries_by_ids(self, _account_id: str, memory_ids: list[str]) -> list[dict[str, Any]]:
        self.requested_ids = list(memory_ids)
        requested = set(memory_ids)
        return [entry for entry in self.entries if str(entry["id"]) in requested]


def _preference(memory_id: str, text: str, *, sensitivity: str | None = "low") -> dict[str, Any]:
    entry = {
        "id": memory_id,
        "kind": "preference",
        "user_text": text,
    }
    if sensitivity is not None:
        entry["structured_decision"] = {"sensitivity": sensitivity}
    return entry


def test_safe_joke_uses_one_typed_selection_for_non_sensitive_preference() -> None:
    store = PreferenceStore([_preference("pref-books", "Ich lese gern Romane.")])
    calls: list[tuple[str, type[Any]]] = []

    def runner(prompt: str, schema: type[Any]) -> dict[str, Any]:
        calls.append((prompt, schema))
        return {
            "joke_id": "books_tension",
            "personalized": True,
            "safe_to_send": True,
            "confidence": 0.95,
            "reason_short": "Positive reading preference",
        }

    reply = build_safe_joke_reply(store, "a" * 128, model_runner=runner, seed="message-1")

    assert reply == "Warum war das Buch im Fitnessstudio? Es wollte mehr Spannung aufbauen."
    assert len(calls) == 1
    assert calls[0][1] is SafeJokeDecision
    assert "Ich lese gern Romane." in calls[0][0]
    assert "a" * 128 not in calls[0][0]
    assert store.requested_ids == ["pref-books"]


def test_safe_joke_skips_sensitive_preferences_without_model_call() -> None:
    store = PreferenceStore(
        [
            _preference("pref-high", "Privates Thema", sensitivity="high"),
            _preference("pref-medium", "Persoenliches Thema", sensitivity="medium"),
        ]
    )

    def runner(_prompt: str, _schema: type[Any]) -> object:
        raise AssertionError("sensitive preferences must not reach model")

    reply = build_safe_joke_reply(store, "a" * 128, model_runner=runner, seed="message-2")

    assert reply
    assert "Privates Thema" not in reply
    assert "Persoenliches Thema" not in reply


def test_safe_joke_skips_preference_without_explicit_low_sensitivity() -> None:
    store = PreferenceStore([_preference("pref-unknown", "Unklassifizierte Vorliebe", sensitivity=None)])
    calls = 0

    def runner(_prompt: str, _schema: type[Any]) -> object:
        nonlocal calls
        calls += 1
        return {}

    reply = build_safe_joke_reply(store, "a" * 128, model_runner=runner, seed="message-unknown")

    assert reply
    assert calls == 0


def test_safe_joke_falls_back_when_selection_is_unsafe_or_invalid() -> None:
    store = PreferenceStore([_preference("pref-books", "Ich lese gern Romane.")])
    unsafe = build_safe_joke_reply(
        store,
        "a" * 128,
        model_runner=lambda _prompt, _schema: {
            "joke_id": "books_tension",
            "personalized": True,
            "safe_to_send": False,
            "confidence": 0.99,
            "reason_short": "Not safe",
        },
        seed="same-seed",
    )
    invalid = build_safe_joke_reply(
        store,
        "a" * 128,
        model_runner=lambda _prompt, _schema: {
            "joke_id": "invented_joke",
            "personalized": True,
            "safe_to_send": True,
            "confidence": 0.99,
            "reason_short": "Unknown id",
        },
        seed="same-seed",
    )

    assert unsafe == invalid
    assert unsafe != "Warum war das Buch im Fitnessstudio? Es wollte mehr Spannung aufbauen."


def test_safe_joke_bounds_preference_reads() -> None:
    store = PreferenceStore([_preference(f"pref-{index}", f"Vorliebe {index}") for index in range(30)])

    build_safe_joke_reply(
        store,
        "a" * 128,
        model_runner=lambda _prompt, _schema: {
            "joke_id": "general_time_travel",
            "personalized": False,
            "safe_to_send": True,
            "confidence": 1.0,
            "reason_short": "General fallback",
        },
        seed="message-3",
    )

    assert len(store.requested_ids) == 8
    assert store.requested_ids == [f"pref-{index}" for index in range(29, 21, -1)]


def test_safe_joke_refuses_unbounded_jsonl_memory_fallback() -> None:
    class JsonFallbackStore(PreferenceStore):
        account_memory_backend = None

        def __init__(self) -> None:
            super().__init__([_preference("pref-books", "Ich lese gern Romane.")])
            self.read_attempted = False

        def read_memory_entries_by_ids(self, _account_id: str, _memory_ids: list[str]) -> list[dict[str, Any]]:
            self.read_attempted = True
            return self.entries

    store = JsonFallbackStore()

    reply = build_safe_joke_reply(
        store,
        "a" * 128,
        model_runner=lambda _prompt, _schema: (_ for _ in ()).throw(AssertionError("model must not run")),
        seed="message-jsonl",
    )

    assert reply
    assert store.read_attempted is False


def test_default_help_lists_safe_joke_command() -> None:
    assert any(line.startswith("/witz ") for line in DEFAULT_HELP_LINES)
