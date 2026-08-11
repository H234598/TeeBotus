"""Fixed CLI for validating and applying proactive scheduler settings."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

from TeeBotus.runtime.proactive_scheduler import ConfigError, load_scheduler_config, write_scheduler_config

MAX_JSON_BYTES = 65_536


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate or atomically write TeeBotus scheduler JSON.")
    parser.add_argument("--path", required=True)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--values-json")
    action.add_argument("--show", action="store_true")
    args = parser.parse_args(argv)
    try:
        path = Path(args.path).expanduser()
        if args.show:
            config = load_scheduler_config(path, environ={})
            print(json.dumps(asdict(config), ensure_ascii=False, sort_keys=True))
            return 0
        raw = sys.stdin.read(MAX_JSON_BYTES + 1) if args.values_json == "-" else str(args.values_json)
        values = _strict_json_object(raw)
        config = write_scheduler_config(path, values)
    except (ConfigError, OSError, UnicodeError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(asdict(config), ensure_ascii=False, sort_keys=True))
    return 0


def _strict_json_object(raw: str) -> dict[str, Any]:
    if len(raw.encode("utf-8")) > MAX_JSON_BYTES:
        raise ValueError("scheduler values JSON is too large")

    def reject_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"scheduler values JSON contains duplicate key: {key}")
            result[key] = value
        return result

    def reject_constant(value: str) -> None:
        raise ValueError(f"scheduler values JSON contains invalid constant: {value}")

    value = json.loads(raw, object_pairs_hook=reject_duplicate_pairs, parse_constant=reject_constant)
    if not isinstance(value, dict):
        raise ValueError("scheduler values JSON must be an object")
    return value


if __name__ == "__main__":
    raise SystemExit(main())
