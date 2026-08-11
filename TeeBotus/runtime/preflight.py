"""Lightweight startup checks used before launching bot loops."""

from __future__ import annotations

import argparse
import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from TeeBotus.runtime.config import RuntimeConfigError, resolve_runtime_config
from TeeBotus.runtime.dotenv import load_dotenv_defaults

EX_CONFIG = 78


@dataclass(frozen=True)
class PreflightResult:
    ok: bool
    exit_code: int
    permanent: bool
    errors: tuple[str, ...] = ()


def run_preflight(
    *,
    instances_dir: Path,
    channels: str | None,
    env_file: Path | None,
    environ: Mapping[str, str] | None = None,
) -> PreflightResult:
    """Validate local startup inputs without importing bot/adaptor modules."""

    errors: list[str] = []
    root = Path(instances_dir).expanduser()
    if root.is_symlink():
        errors.append(f"instances directory must not be a symlink: {root}")
    elif not root.exists():
        errors.append(f"instances directory does not exist: {root}")
    elif not root.is_dir():
        errors.append(f"instances path is not a directory: {root}")

    source = dict(os.environ if environ is None else environ)
    if env_file is not None:
        env_path = Path(env_file).expanduser()
        errors.extend(_env_file_errors(env_path))
        if not errors:
            try:
                load_dotenv_defaults(env_path, environ=source)
            except (OSError, UnicodeError, ValueError) as exc:
                errors.append(f"environment file could not be read: {type(exc).__name__}: {exc}")
    source["TEEBOTUS_INSTANCES_DIR"] = str(root)
    if not errors:
        argv = ["--channels", channels] if channels is not None else []
        try:
            config = resolve_runtime_config(argv, env=source)
        except RuntimeConfigError as exc:
            errors.append(str(exc))
        else:
            if not config.selected_instances:
                errors.append(f"no valid bot instances found below {root}")

    if errors:
        return PreflightResult(False, EX_CONFIG, True, tuple(_safe_error(error) for error in errors))
    return PreflightResult(True, 0, False)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run lightweight TeeBotus startup preflight.")
    parser.add_argument("--instances-dir", required=True)
    parser.add_argument("--channels", default=None)
    parser.add_argument("--env-file", default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    result = run_preflight(
        instances_dir=Path(args.instances_dir),
        channels=args.channels,
        env_file=Path(args.env_file) if args.env_file else None,
    )
    payload = {
        "ok": result.ok,
        "exit_code": result.exit_code,
        "permanent": result.permanent,
        "errors": list(result.errors),
    }
    if args.json:
        print(json.dumps(payload, sort_keys=True))
    else:
        if result.ok:
            print("preflight ok")
        else:
            for error in result.errors:
                print(f"preflight failed: {error}", file=os.sys.stderr)
    return result.exit_code


def _env_file_errors(path: Path) -> list[str]:
    if not path.exists():
        return [f"environment file does not exist: {path}"]
    if not path.is_file():
        return [f"environment file is not a regular file: {path}"]
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError as exc:
        return [f"environment file could not be stat'ed: {type(exc).__name__}: {exc}"]
    errors: list[str] = []
    if mode & 0o077:
        errors.append(f"environment file permissions are too broad: mode={mode:03o}")
    if not mode & 0o400 or not os.access(path, os.R_OK):
        errors.append("environment file is not readable by service user")
    return errors


def _safe_error(value: str) -> str:
    return " ".join(str(value or "").replace("\x00", "").split())[:1_000]


if __name__ == "__main__":
    raise SystemExit(main())
