from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from TeeBotus.history_dispatcher_bridge import HistoryDispatcherClient
from TeeBotus.history_dispatcher_migration import migrate_codex_history_to_dispatcher
from TeeBotus.runtime.accounts import AccountStore, InstanceSecretProvider, runtime_secret_provider


CANONICAL_INSTANCE = "TeeBotus_Logger"


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--instances-dir", default="instances")
    parser.add_argument("--instance", required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--format", choices=("text", "json"), default="text")


def run_migration(args: argparse.Namespace, *, provider: InstanceSecretProvider | None = None) -> dict[str, Any]:
    instances_dir = _safe_instances_dir(Path(args.instances_dir))
    instance = _canonical_instance(args.instance)
    instance_dir = instances_dir / instance
    if not instance_dir.is_dir():
        raise ValueError(f"canonical instance not found: {instance}")
    limit = int(args.limit or 0)
    if limit < 0:
        raise ValueError("migration limit must be >= 0")
    store = AccountStore(
        instance_dir / "data" / "accounts",
        instance,
        secret_provider=provider or runtime_secret_provider(),
        create_dirs=False,
    )
    if bool(args.dry_run):
        client: Any = _DryRunClient()
    else:
        from TeeBotus.admin.codex_history import history_dispatcher_socket_path

        client = HistoryDispatcherClient(history_dispatcher_socket_path(), timeout_seconds=10)
    return migrate_codex_history_to_dispatcher(store, client, dry_run=bool(args.dry_run), limit=limit)


def main(argv: list[str] | None = None, *, provider: InstanceSecretProvider | None = None) -> int:
    parser = argparse.ArgumentParser(description="Migrate the canonical TeeBotus Codex-History outbox to History-Dispatcher.")
    add_arguments(parser)
    args = parser.parse_args(argv)
    try:
        payload = run_migration(args, provider=provider)
    except (OSError, ValueError) as exc:
        print(f"migrate-to-dispatcher failed: {exc}", file=sys.stderr)
        return 2
    if args.format == "json":
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(_render_text(payload), end="")
    return 0 if payload.get("ok") else 1


def _canonical_instance(value: str) -> str:
    text = str(value or "").strip()
    if not text or text in {".", ".."} or "/" in text or "\\" in text:
        raise ValueError("migration instance must be a single path segment")
    if text != CANONICAL_INSTANCE:
        raise ValueError(f"migration requires explicit canonical instance {CANONICAL_INSTANCE}")
    return text


def _safe_instances_dir(value: Path) -> Path:
    path = value.expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    resolved = path.resolve()
    if not resolved.is_dir():
        raise ValueError(f"instances directory not found: {resolved}")
    return resolved


def _render_text(payload: dict[str, Any]) -> str:
    return (
        f"ok={bool(payload.get('ok'))} dry_run={bool(payload.get('dry_run'))} "
        f"total={int(payload.get('total') or 0)} imported={int(payload.get('imported') or 0)} "
        f"deduplicated={int(payload.get('deduplicated') or 0)} "
        f"failures={len(payload.get('failures') or [])} source_digest={payload.get('source_digest', '')}\n"
    )


class _DryRunClient:
    def request(self, _operation: str, _body: dict[str, Any]) -> dict[str, Any]:
        raise AssertionError("dry-run migration must not contact History-Dispatcher")
