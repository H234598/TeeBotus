from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import os
import secrets
import stat
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, TextIO

from TeeBotus.admin.accounts_report import DEFAULT_INSTANCES_DIR, discover_instances
from TeeBotus.admin.codex_history import (
    history_dispatcher_socket_path,
    proactive_sender_for_channel,
    resolve_private_telegram_admin_route,
    send_provider_v2_canary_claim,
)
from TeeBotus.history_dispatcher_bridge import (
    PROVIDER_CALLBACK_SPOOL_PURPOSE,
    WP070_CANARY_SUITE,
    validate_wp070_canary,
)
from TeeBotus.history_dispatcher_provider_v2_worker import (
    CanarySendCallback,
    ProviderBridge,
    RequestIdFactory,
    dispatch_provider_v2_canary,
)
from TeeBotus.history_dispatcher_provider_v2_codex import build_provider_v2_bridge
from TeeBotus.proactive import runtime_sender_factory
from TeeBotus.runtime.accounts import (
    AccountStore,
    InstanceSecretProvider,
    runtime_secret_provider,
)
from TeeBotus.runtime.config import build_runtime_config
from TeeBotus.runtime.dotenv import load_project_dotenv_for_instances
from TeeBotus.runtime.status_auth import (
    status_auth_state_admin_opted_out,
    status_auth_state_authorized,
)


AUTHORIZATION_DOMAIN = b"wp070-telegram-canary-authorization-v1"
SENDER_CREDENTIAL_DOMAIN = b"wp070-telegram-sender-credential-v1"
AUTHORIZATION_SCHEMA_VERSION = 1
AUTHORIZATION_TTL = timedelta(minutes=5)
MAX_FUTURE_SKEW = timedelta(seconds=30)
MAX_AUTHORIZATION_BYTES = 64 * 1024
_DIGEST_PREFIX = "sha256:"
_SIGNATURE_PREFIX = "hmac-sha256:"
_AUTHORIZATION_FIELDS = frozenset(
    {
        "schema_version",
        "suite",
        "authorization_receipt_hash",
        "receipt",
        "signature",
    }
)
_RECEIPT_FIELDS = frozenset(
    {
        "schema_version",
        "suite",
        "authorization",
        "instance",
        "provider_id",
        "target",
        "canary_id",
        "recipient_id_hash",
        "route_fingerprint",
        "issued_at",
        "expires_at",
        "nonce_hash",
    }
)


class WP070CanaryError(RuntimeError):
    pass


@dataclass(frozen=True)
class CanaryRoute:
    account_id: str = field(repr=False)
    route: Mapping[str, Any] = field(repr=False)
    sender_credential_identity: str = field(repr=False)
    sender: object | None = field(default=None, repr=False, compare=False)


RouteLoader = Callable[[bool], Sequence[CanaryRoute]]
BridgeFactory = Callable[[], ProviderBridge]
SendFactory = Callable[[CanaryRoute], CanarySendCallback]


def _instance_store(
    instances_dir: Path,
    instance_name: str,
    provider: InstanceSecretProvider,
) -> AccountStore:
    normalized = str(instance_name or "").strip()
    if discover_instances(instances_dir, (normalized,)) != (normalized,):
        raise WP070CanaryError("instance is invalid")
    instance_dir = instances_dir / normalized
    if instance_dir.is_symlink() or not instance_dir.is_dir():
        raise WP070CanaryError("instance is invalid")
    return AccountStore(
        instance_dir / "data" / "accounts",
        normalized,
        secret_provider=provider,
        create_dirs=False,
        memory_backend_enabled=False,
    )


def _configured_telegram_slots(
    instances_dir: Path,
    env: Mapping[str, str],
    *,
    auth_key: bytes,
) -> dict[tuple[str, int], str]:
    try:
        config = build_runtime_config(
            {**env, "TEEBOTUS_INSTANCES_DIR": str(instances_dir)}
        )
    except Exception as exc:
        raise WP070CanaryError("sender configuration is unavailable") from exc
    return {
        (instance.instance_name, account.slot): _sender_credential_identity(
            auth_key,
            account.telegram_token,
        )
        for instance in config.instances
        for account in instance.accounts
        if account.channel == "telegram" and account.telegram_token
    }


def _sender_credential_identity(auth_key: bytes, token: str) -> str:
    normalized = str(token or "").strip()
    if not normalized:
        raise WP070CanaryError("sender configuration is unavailable")
    digest = hmac.new(
        auth_key,
        SENDER_CREDENTIAL_DOMAIN + b"\x00" + normalized.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return _SIGNATURE_PREFIX + digest


def load_eligible_canary_routes(
    *,
    instances_dir: str | Path,
    instance_name: str,
    provider: InstanceSecretProvider,
    env: Mapping[str, str],
    include_sender: bool,
) -> tuple[CanaryRoute, ...]:
    root = Path(instances_dir).expanduser()
    normalized_instance = str(instance_name or "").strip()
    store = _instance_store(root, normalized_instance, provider)
    auth_key = _auth_key(provider, normalized_instance)
    configured_slots = _configured_telegram_slots(root, env, auth_key=auth_key)
    sender_builder = (
        runtime_sender_factory(root, env, channels=("telegram",))
        if include_sender
        else None
    )
    senders_by_instance: dict[str, Mapping[str, Any]] = {}
    routes: list[CanaryRoute] = []
    for account_id in store.list_account_ids(include_unresolvable=False):
        if (
            not status_auth_state_authorized(store, account_id)
            or status_auth_state_admin_opted_out(store, account_id)
        ):
            continue
        try:
            route, _reason = resolve_private_telegram_admin_route(
                store,
                account_id,
                instance_name=normalized_instance,
                instances_dir=root,
                secret_provider=provider,
            )
        except Exception:
            continue
        if not isinstance(route, Mapping):
            continue
        normalized_route = dict(route)
        source_instance = str(
            normalized_route.get("route_source_instance") or normalized_instance
        ).strip()
        normalized_route["route_source_instance"] = source_instance
        raw_slot = normalized_route.get("adapter_slot", 1)
        if isinstance(raw_slot, bool):
            continue
        try:
            adapter_slot = int(raw_slot)
        except (TypeError, ValueError):
            continue
        if (
            str(normalized_route.get("channel") or "").strip().casefold()
            != "telegram"
            or str(normalized_route.get("chat_type") or "").strip().casefold()
            != "private"
            or not str(normalized_route.get("chat_id") or "").strip()
            or (source_instance, adapter_slot) not in configured_slots
        ):
            continue
        sender = None
        if sender_builder is not None:
            if source_instance not in senders_by_instance:
                try:
                    senders_by_instance[source_instance] = sender_builder(
                        source_instance, store
                    )
                except Exception:
                    senders_by_instance[source_instance] = {}
            sender = proactive_sender_for_channel(
                senders_by_instance[source_instance], "telegram"
            )
            if sender is None:
                continue
        routes.append(
            CanaryRoute(
                account_id=account_id,
                route=normalized_route,
                sender_credential_identity=configured_slots[
                    (source_instance, adapter_slot)
                ],
                sender=sender,
            )
        )
    return tuple(routes)


def read_authorization_json(
    source: str,
    *,
    stdin: TextIO | None = None,
) -> dict[str, Any]:
    if source == "-":
        stream = sys.stdin if stdin is None else stdin
        raw = stream.read(MAX_AUTHORIZATION_BYTES + 1)
        if len(raw.encode("utf-8")) > MAX_AUTHORIZATION_BYTES:
            raise WP070CanaryError("authorization input is unsafe")
    else:
        path = Path(source).expanduser()
        no_follow = getattr(os, "O_NOFOLLOW", 0)
        if not no_follow:
            raise WP070CanaryError("authorization input is unsafe")
        try:
            descriptor = os.open(
                path,
                os.O_RDONLY | no_follow | getattr(os, "O_CLOEXEC", 0),
            )
        except OSError as exc:
            raise WP070CanaryError("authorization input is unsafe") from exc
        try:
            metadata = os.fstat(descriptor)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.getuid()
                or stat.S_IMODE(metadata.st_mode) & 0o077
                or metadata.st_nlink != 1
                or metadata.st_size > MAX_AUTHORIZATION_BYTES
            ):
                raise WP070CanaryError("authorization input is unsafe")
            data = os.read(descriptor, MAX_AUTHORIZATION_BYTES + 1)
        finally:
            os.close(descriptor)
        if len(data) > MAX_AUTHORIZATION_BYTES:
            raise WP070CanaryError("authorization input is unsafe")
        try:
            raw = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise WP070CanaryError("authorization input is unsafe") from exc
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise WP070CanaryError("authorization input is invalid") from exc
    if not isinstance(value, dict):
        raise WP070CanaryError("authorization input is invalid")
    return value


def _output_path_requirements(path: str | Path) -> tuple[Path, int, int]:
    output_path = Path(path).expanduser()
    if output_path.name in {"", ".", ".."}:
        raise WP070CanaryError("output path is unsafe")
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    directory_flag = getattr(os, "O_DIRECTORY", 0)
    if not no_follow or not directory_flag:
        raise WP070CanaryError("output path is unsafe")
    return output_path, no_follow, directory_flag


def validate_owner_only_output_path(path: str | Path) -> None:
    output_path, no_follow, directory_flag = _output_path_requirements(path)
    try:
        directory_descriptors, directory_components = _open_trusted_directory_chain(
            output_path.parent,
            no_follow=no_follow,
            directory_flag=directory_flag,
        )
    except (OSError, WP070CanaryError) as exc:
        raise WP070CanaryError("output path is unsafe") from exc
    parent_descriptor = directory_descriptors[-1]
    descriptor = -1
    temp_name: str | None = None
    failure: OSError | WP070CanaryError | None = None
    try:
        _revalidate_trusted_directory_chain(
            directory_descriptors,
            directory_components,
        )
        _validate_private_output_parent(parent_descriptor)
        descriptor = _open_owner_only_output(
            parent_descriptor,
            output_path.name,
            no_follow=no_follow,
        )
        if descriptor >= 0:
            os.close(descriptor)
            descriptor = -1
        temp_name, descriptor = _create_owner_only_temp(
            parent_descriptor,
            output_path.name,
            no_follow=no_follow,
        )
        os.close(descriptor)
        descriptor = -1
        os.unlink(temp_name, dir_fd=parent_descriptor)
        temp_name = None
        os.fsync(parent_descriptor)
        _revalidate_trusted_directory_chain(
            directory_descriptors,
            directory_components,
        )
        _validate_private_output_parent(parent_descriptor)
    except (OSError, WP070CanaryError) as exc:
        failure = exc
    finally:
        if descriptor >= 0:
            try:
                os.close(descriptor)
            except OSError as exc:
                failure = failure or exc
        if temp_name is not None:
            try:
                os.unlink(temp_name, dir_fd=parent_descriptor)
            except FileNotFoundError:
                pass
            except OSError as exc:
                failure = failure or exc
        _close_directory_descriptors(directory_descriptors)
    if isinstance(failure, WP070CanaryError):
        raise failure
    if failure is not None:
        raise WP070CanaryError("output path is unsafe") from failure


def write_owner_only_json(path: str | Path, value: Mapping[str, Any]) -> None:
    output_path, no_follow, directory_flag = _output_path_requirements(path)
    try:
        data = (
            json.dumps(
                value,
                ensure_ascii=True,
                sort_keys=True,
                allow_nan=False,
            )
            + "\n"
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise WP070CanaryError("output path is unsafe") from exc
    try:
        directory_descriptors, directory_components = _open_trusted_directory_chain(
            output_path.parent,
            no_follow=no_follow,
            directory_flag=directory_flag,
        )
    except (OSError, WP070CanaryError) as exc:
        raise WP070CanaryError("output path is unsafe") from exc
    parent_descriptor = directory_descriptors[-1]
    descriptor = -1
    original_descriptor = -1
    temp_name: str | None = None
    failure: OSError | WP070CanaryError | None = None
    try:
        _revalidate_trusted_directory_chain(
            directory_descriptors,
            directory_components,
        )
        _validate_private_output_parent(parent_descriptor)
        original_descriptor = _open_owner_only_output(
            parent_descriptor,
            output_path.name,
            no_follow=no_follow,
        )
        if original_descriptor >= 0:
            original_metadata = os.fstat(original_descriptor)
            original_identity = (
                original_metadata.st_dev,
                original_metadata.st_ino,
            )
        else:
            original_identity = None
        temp_name, descriptor = _create_owner_only_temp(
            parent_descriptor,
            output_path.name,
            no_follow=no_follow,
        )
        _write_all(descriptor, data)
        os.fsync(descriptor)
        temp_identity = _output_file_identity(os.fstat(descriptor))
        if (
            _owner_only_output_identity(
                parent_descriptor,
                output_path.name,
                no_follow=no_follow,
            )
            != original_identity
        ):
            raise WP070CanaryError("output path is unsafe")
        _revalidate_trusted_directory_chain(
            directory_descriptors,
            directory_components,
        )
        _validate_private_output_parent(parent_descriptor)
        _assert_output_path_matches_data(
            parent_descriptor,
            temp_name,
            no_follow=no_follow,
            expected_identity=temp_identity,
            expected_data=data,
        )
        os.replace(
            temp_name,
            output_path.name,
            src_dir_fd=parent_descriptor,
            dst_dir_fd=parent_descriptor,
        )
        temp_name = None
        try:
            _assert_output_path_matches_data(
                parent_descriptor,
                output_path.name,
                no_follow=no_follow,
                expected_identity=temp_identity,
                expected_data=data,
            )
            _revalidate_trusted_directory_chain(
                directory_descriptors,
                directory_components,
            )
            _validate_private_output_parent(parent_descriptor)
        except (OSError, WP070CanaryError) as exc:
            _restore_previous_output(
                parent_descriptor,
                output_path.name,
                original_descriptor=original_descriptor,
                no_follow=no_follow,
            )
            raise WP070CanaryError("output path is unsafe") from exc
        os.fsync(parent_descriptor)
    except (OSError, WP070CanaryError) as exc:
        failure = exc
    finally:
        if descriptor >= 0:
            try:
                os.close(descriptor)
            except OSError as exc:
                failure = failure or exc
        if original_descriptor >= 0:
            try:
                os.close(original_descriptor)
            except OSError as exc:
                failure = failure or exc
        if temp_name is not None:
            try:
                os.unlink(temp_name, dir_fd=parent_descriptor)
            except FileNotFoundError:
                pass
            except OSError as exc:
                failure = failure or exc
        _close_directory_descriptors(directory_descriptors)
    if isinstance(failure, WP070CanaryError):
        raise failure
    if failure is not None:
        raise WP070CanaryError("output path is unsafe") from failure


def _validate_trusted_output_directory(metadata: os.stat_result) -> None:
    mode = stat.S_IMODE(metadata.st_mode)
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid not in {0, os.getuid()}
        or (
            mode & 0o022
            and not (metadata.st_uid == 0 and mode & stat.S_ISVTX)
        )
    ):
        raise WP070CanaryError("output path is unsafe")


def _validate_private_output_parent(parent_descriptor: int) -> None:
    metadata = os.fstat(parent_descriptor)
    if (
        metadata.st_uid != os.getuid()
        or stat.S_IMODE(metadata.st_mode) & 0o022
    ):
        raise WP070CanaryError("output path is unsafe")


def _open_owner_only_output(
    parent_descriptor: int,
    name: str,
    *,
    no_follow: int,
) -> int:
    descriptor = -1
    try:
        descriptor = os.open(
            name,
            os.O_RDONLY
            | os.O_NONBLOCK
            | no_follow
            | getattr(os, "O_CLOEXEC", 0),
            dir_fd=parent_descriptor,
        )
    except FileNotFoundError:
        return -1
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or metadata.st_nlink != 1
            or stat.S_IMODE(metadata.st_mode) & 0o077
        ):
            raise WP070CanaryError("output path is unsafe")
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _output_file_identity(metadata: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_uid,
        stat.S_IMODE(metadata.st_mode),
        metadata.st_nlink,
        metadata.st_size,
    )


def _owner_only_output_identity(
    parent_descriptor: int,
    name: str,
    *,
    no_follow: int,
) -> tuple[int, int] | None:
    descriptor = _open_owner_only_output(
        parent_descriptor,
        name,
        no_follow=no_follow,
    )
    if descriptor < 0:
        return None
    try:
        metadata = os.fstat(descriptor)
    finally:
        os.close(descriptor)
    return metadata.st_dev, metadata.st_ino


def _assert_output_path_matches_data(
    parent_descriptor: int,
    name: str,
    *,
    no_follow: int,
    expected_identity: tuple[int, int, int, int, int, int],
    expected_data: bytes,
) -> None:
    descriptor = _open_owner_only_output(
        parent_descriptor,
        name,
        no_follow=no_follow,
    )
    if descriptor < 0:
        raise WP070CanaryError("output path is unsafe")
    try:
        if (
            _output_file_identity(os.fstat(descriptor)) != expected_identity
            or not _descriptor_matches_data(descriptor, expected_data)
        ):
            raise WP070CanaryError("output path is unsafe")
    finally:
        os.close(descriptor)


def _descriptor_matches_data(descriptor: int, expected: bytes) -> bool:
    metadata = os.fstat(descriptor)
    if metadata.st_size != len(expected):
        return False
    offset = 0
    while offset < len(expected):
        try:
            chunk = os.pread(descriptor, min(64 * 1024, len(expected) - offset), offset)
        except InterruptedError:
            continue
        if not chunk or chunk != expected[offset : offset + len(chunk)]:
            return False
        offset += len(chunk)
    return True


def _restore_previous_output(
    parent_descriptor: int,
    output_name: str,
    *,
    original_descriptor: int,
    no_follow: int,
) -> None:
    recovery_name: str | None = None
    recovery_descriptor = -1
    try:
        if original_descriptor < 0:
            try:
                os.unlink(output_name, dir_fd=parent_descriptor)
            except FileNotFoundError:
                pass
            os.fsync(parent_descriptor)
            return
        recovery_name, recovery_descriptor = _create_owner_only_temp(
            parent_descriptor,
            output_name,
            no_follow=no_follow,
        )
        _copy_descriptor(original_descriptor, recovery_descriptor)
        os.fsync(recovery_descriptor)
        recovery_identity = _output_file_identity(os.fstat(recovery_descriptor))
        _assert_output_path_matches_descriptor(
            parent_descriptor,
            recovery_name,
            no_follow=no_follow,
            expected_identity=recovery_identity,
            expected_descriptor=original_descriptor,
        )
        os.replace(
            recovery_name,
            output_name,
            src_dir_fd=parent_descriptor,
            dst_dir_fd=parent_descriptor,
        )
        recovery_name = None
        _assert_output_path_matches_descriptor(
            parent_descriptor,
            output_name,
            no_follow=no_follow,
            expected_identity=recovery_identity,
            expected_descriptor=original_descriptor,
        )
        os.fsync(parent_descriptor)
    except BaseException:
        try:
            os.unlink(output_name, dir_fd=parent_descriptor)
        except FileNotFoundError:
            pass
        try:
            os.fsync(parent_descriptor)
        except OSError:
            pass
        raise
    finally:
        if recovery_descriptor >= 0:
            os.close(recovery_descriptor)
        if recovery_name is not None:
            try:
                os.unlink(recovery_name, dir_fd=parent_descriptor)
            except FileNotFoundError:
                pass


def _copy_descriptor(source: int, destination: int) -> None:
    size = os.fstat(source).st_size
    offset = 0
    while offset < size:
        try:
            chunk = os.pread(source, min(64 * 1024, size - offset), offset)
        except InterruptedError:
            continue
        if not chunk:
            raise OSError("incomplete output recovery read")
        _write_all(destination, chunk)
        offset += len(chunk)


def _assert_output_path_matches_descriptor(
    parent_descriptor: int,
    name: str,
    *,
    no_follow: int,
    expected_identity: tuple[int, int, int, int, int, int],
    expected_descriptor: int,
) -> None:
    descriptor = _open_owner_only_output(
        parent_descriptor,
        name,
        no_follow=no_follow,
    )
    if descriptor < 0:
        raise WP070CanaryError("output path is unsafe")
    try:
        if (
            _output_file_identity(os.fstat(descriptor)) != expected_identity
            or not _descriptors_have_same_content(descriptor, expected_descriptor)
        ):
            raise WP070CanaryError("output path is unsafe")
    finally:
        os.close(descriptor)


def _descriptors_have_same_content(left: int, right: int) -> bool:
    left_size = os.fstat(left).st_size
    if left_size != os.fstat(right).st_size:
        return False
    offset = 0
    while offset < left_size:
        length = min(64 * 1024, left_size - offset)
        try:
            left_chunk = os.pread(left, length, offset)
            right_chunk = os.pread(right, length, offset)
        except InterruptedError:
            continue
        if not left_chunk or left_chunk != right_chunk:
            return False
        offset += len(left_chunk)
    return True


def _create_owner_only_temp(
    parent_descriptor: int,
    output_name: str,
    *,
    no_follow: int,
) -> tuple[str, int]:
    flags = (
        os.O_RDWR
        | os.O_CREAT
        | os.O_EXCL
        | no_follow
        | getattr(os, "O_CLOEXEC", 0)
    )
    for _attempt in range(16):
        temp_name = f".{output_name}.{secrets.token_hex(16)}.tmp"
        descriptor = -1
        try:
            descriptor = os.open(
                temp_name,
                flags,
                0o600,
                dir_fd=parent_descriptor,
            )
        except FileExistsError:
            continue
        try:
            os.fchmod(descriptor, 0o600)
            metadata = os.fstat(descriptor)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.getuid()
                or metadata.st_nlink != 1
                or stat.S_IMODE(metadata.st_mode) != 0o600
            ):
                raise WP070CanaryError("output path is unsafe")
            return temp_name, descriptor
        except BaseException:
            try:
                if descriptor >= 0:
                    os.close(descriptor)
            finally:
                try:
                    os.unlink(temp_name, dir_fd=parent_descriptor)
                except FileNotFoundError:
                    pass
            raise
    raise WP070CanaryError("output path is unsafe")


def _write_all(descriptor: int, data: bytes) -> None:
    remaining = memoryview(data)
    while remaining:
        try:
            written = os.write(descriptor, remaining)
        except InterruptedError:
            continue
        if written <= 0 or written > len(remaining):
            raise OSError("short output write")
        remaining = remaining[written:]


def _open_trusted_directory_chain(
    path: Path,
    *,
    no_follow: int,
    directory_flag: int,
) -> tuple[tuple[int, ...], tuple[str, ...]]:
    flags = os.O_RDONLY | no_follow | directory_flag | getattr(os, "O_CLOEXEC", 0)
    absolute = Path(os.path.abspath(os.fspath(path)))
    descriptor = os.open(os.sep, flags)
    descriptors = [descriptor]
    components: list[str] = []
    try:
        _validate_trusted_output_directory(os.fstat(descriptor))
        for component in absolute.parts[1:]:
            next_descriptor = os.open(component, flags, dir_fd=descriptor)
            try:
                _validate_trusted_output_directory(os.fstat(next_descriptor))
            except BaseException:
                os.close(next_descriptor)
                raise
            descriptors.append(next_descriptor)
            components.append(component)
            descriptor = next_descriptor
        chain = tuple(descriptors)
        path_components = tuple(components)
        _revalidate_trusted_directory_chain(chain, path_components)
        return chain, path_components
    except BaseException:
        _close_directory_descriptors(descriptors)
        raise


def _revalidate_trusted_directory_chain(
    descriptors: Sequence[int],
    components: Sequence[str],
) -> None:
    if not descriptors or len(descriptors) != len(components) + 1:
        raise WP070CanaryError("output path is unsafe")
    root_metadata = os.fstat(descriptors[0])
    root_path_metadata = os.stat(os.sep, follow_symlinks=False)
    _validate_trusted_output_directory(root_metadata)
    if (root_metadata.st_dev, root_metadata.st_ino) != (
        root_path_metadata.st_dev,
        root_path_metadata.st_ino,
    ):
        raise WP070CanaryError("output path is unsafe")
    for parent_descriptor, component, child_descriptor in zip(
        descriptors[:-1],
        components,
        descriptors[1:],
        strict=True,
    ):
        child_metadata = os.fstat(child_descriptor)
        linked_metadata = os.stat(
            component,
            dir_fd=parent_descriptor,
            follow_symlinks=False,
        )
        _validate_trusted_output_directory(child_metadata)
        _validate_trusted_output_directory(linked_metadata)
        if (child_metadata.st_dev, child_metadata.st_ino) != (
            linked_metadata.st_dev,
            linked_metadata.st_ino,
        ):
            raise WP070CanaryError("output path is unsafe")


def _close_directory_descriptors(descriptors: Sequence[int]) -> None:
    for descriptor in reversed(descriptors):
        try:
            os.close(descriptor)
        except OSError:
            pass


def _canonical_json(value: object) -> bytes:
    try:
        return json.dumps(
            value,
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise WP070CanaryError("authorization JSON is invalid") from exc


def _digest(value: bytes) -> str:
    return _DIGEST_PREFIX + hashlib.sha256(value).hexdigest()


def _auth_key(provider: InstanceSecretProvider, instance_name: str) -> bytes:
    try:
        secret = provider.get_secret(instance_name, PROVIDER_CALLBACK_SPOOL_PURPOSE)
    except Exception as exc:
        raise WP070CanaryError("authorization key is unavailable") from exc
    if not isinstance(secret, bytes) or len(secret) < 32:
        raise WP070CanaryError("authorization key is unavailable")
    return hmac.new(secret, AUTHORIZATION_DOMAIN, hashlib.sha256).digest()


def _timestamp(value: datetime) -> str:
    if value.tzinfo is None:
        raise WP070CanaryError("authorization timestamp is invalid")
    return (
        value.astimezone(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _parse_timestamp(value: object) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise WP070CanaryError("authorization timestamp is invalid")
    try:
        parsed = datetime.fromisoformat(value.removesuffix("Z") + "+00:00")
    except ValueError as exc:
        raise WP070CanaryError("authorization timestamp is invalid") from exc
    return parsed.astimezone(timezone.utc)


def _recipient_id_hash(account_id: str) -> str:
    normalized = str(account_id or "").strip().casefold()
    if len(normalized) != 128 or any(character not in "0123456789abcdef" for character in normalized):
        raise WP070CanaryError("route selection failed")
    return _digest(normalized.encode("utf-8"))


def _normalized_route(candidate: CanaryRoute, *, require_sender: bool) -> dict[str, Any]:
    if not isinstance(candidate, CanaryRoute) or not isinstance(candidate.route, Mapping):
        raise WP070CanaryError("route selection failed")
    route = candidate.route
    channel = str(route.get("channel") or "").strip().casefold()
    chat_type = str(route.get("chat_type") or "").strip().casefold()
    chat_id = str(route.get("chat_id") or "").strip()
    raw_slot = route.get("adapter_slot", 1)
    source_instance = str(route.get("route_source_instance") or "").strip()
    sender_credential_identity = str(
        candidate.sender_credential_identity or ""
    ).strip()
    if isinstance(raw_slot, bool):
        raise WP070CanaryError("route selection failed")
    try:
        adapter_slot = int(raw_slot)
    except (TypeError, ValueError) as exc:
        raise WP070CanaryError("route selection failed") from exc
    if (
        channel != "telegram"
        or chat_type != "private"
        or not chat_id
        or adapter_slot < 1
        or not source_instance
        or "/" in source_instance
        or "\\" in source_instance
        or not sender_credential_identity.startswith(_SIGNATURE_PREFIX)
        or len(sender_credential_identity) != len(_SIGNATURE_PREFIX) + 64
        or any(
            character not in "0123456789abcdef"
            for character in sender_credential_identity[len(_SIGNATURE_PREFIX) :]
        )
        or (require_sender and not callable(candidate.sender))
    ):
        raise WP070CanaryError("route selection failed")
    return {
        "account_id": str(candidate.account_id).strip().casefold(),
        "channel": channel,
        "chat_type": chat_type,
        "chat_id": chat_id,
        "adapter_slot": adapter_slot,
        "route_source_instance": source_instance,
        "sender_credential_identity": sender_credential_identity,
    }


def _select_route(
    route_loader: RouteLoader,
    *,
    recipient_id_hash: str,
    require_sender: bool,
) -> tuple[CanaryRoute, dict[str, Any], str]:
    try:
        candidates = list(route_loader(require_sender))
    except Exception as exc:
        raise WP070CanaryError("route selection failed") from exc
    normalized: list[tuple[CanaryRoute, dict[str, Any], str]] = []
    for candidate in candidates:
        route = _normalized_route(candidate, require_sender=require_sender)
        normalized.append(
            (candidate, route, _recipient_id_hash(str(route["account_id"])))
        )
    requested = str(recipient_id_hash or "").strip()
    if requested:
        validate_wp070_canary(
            {
                "schema_version": 1,
                "suite": WP070_CANARY_SUITE,
                "canary_id": _DIGEST_PREFIX + "0" * 64,
                "recipient_id_hash": requested,
                "authorization_receipt_hash": _DIGEST_PREFIX + "0" * 64,
            }
        )
        normalized = [row for row in normalized if hmac.compare_digest(row[2], requested)]
    if len(normalized) != 1:
        raise WP070CanaryError("route selection failed")
    return normalized[0]


def _route_fingerprint(auth_key: bytes, route: Mapping[str, Any]) -> str:
    digest = hmac.new(auth_key, _canonical_json(dict(route)), hashlib.sha256).hexdigest()
    return _SIGNATURE_PREFIX + digest


def preview_wp070_canary(
    *,
    instance_name: str,
    canary_id: str,
    recipient_id_hash: str,
    provider: InstanceSecretProvider,
    route_loader: RouteLoader,
    now: datetime | None = None,
    nonce_factory: Callable[[int], bytes] = secrets.token_bytes,
) -> dict[str, Any]:
    normalized_instance = str(instance_name or "").strip()
    canary = validate_wp070_canary(
        {
            "schema_version": 1,
            "suite": WP070_CANARY_SUITE,
            "canary_id": canary_id,
            "recipient_id_hash": recipient_id_hash or _DIGEST_PREFIX + "0" * 64,
            "authorization_receipt_hash": _DIGEST_PREFIX + "0" * 64,
        }
    )
    selected, route, selected_recipient_hash = _select_route(
        route_loader,
        recipient_id_hash=recipient_id_hash,
        require_sender=False,
    )
    del selected
    issued = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    nonce = nonce_factory(32)
    if not isinstance(nonce, bytes) or len(nonce) < 16:
        raise WP070CanaryError("authorization nonce is unavailable")
    auth_key = _auth_key(provider, normalized_instance)
    receipt = {
        "schema_version": AUTHORIZATION_SCHEMA_VERSION,
        "suite": WP070_CANARY_SUITE,
        "authorization": "explicit_admin_route",
        "instance": normalized_instance,
        "provider_id": "teebotus",
        "target": "telegram",
        "canary_id": canary["canary_id"],
        "recipient_id_hash": selected_recipient_hash,
        "route_fingerprint": _route_fingerprint(auth_key, route),
        "issued_at": _timestamp(issued),
        "expires_at": _timestamp(issued + AUTHORIZATION_TTL),
        "nonce_hash": _digest(nonce),
    }
    receipt_bytes = _canonical_json(receipt)
    return {
        "schema_version": AUTHORIZATION_SCHEMA_VERSION,
        "suite": WP070_CANARY_SUITE,
        "authorization_receipt_hash": _digest(receipt_bytes),
        "receipt": receipt,
        "signature": _SIGNATURE_PREFIX
        + hmac.new(auth_key, receipt_bytes, hashlib.sha256).hexdigest(),
    }


def _validate_authorization(
    authorization: Mapping[str, Any],
    *,
    instance_name: str,
    provider: InstanceSecretProvider,
    now: datetime,
) -> tuple[dict[str, Any], str, bytes]:
    if not isinstance(authorization, Mapping) or set(authorization) != _AUTHORIZATION_FIELDS:
        raise WP070CanaryError("authorization is invalid")
    if (
        type(authorization.get("schema_version")) is not int
        or authorization.get("schema_version") != AUTHORIZATION_SCHEMA_VERSION
        or authorization.get("suite") != WP070_CANARY_SUITE
    ):
        raise WP070CanaryError("authorization is invalid")
    raw_receipt = authorization.get("receipt")
    if not isinstance(raw_receipt, Mapping) or set(raw_receipt) != _RECEIPT_FIELDS:
        raise WP070CanaryError("authorization is invalid")
    receipt = dict(raw_receipt)
    if (
        type(receipt.get("schema_version")) is not int
        or receipt.get("schema_version") != AUTHORIZATION_SCHEMA_VERSION
        or receipt.get("suite") != WP070_CANARY_SUITE
        or receipt.get("authorization") != "explicit_admin_route"
        or receipt.get("instance") != instance_name
        or receipt.get("provider_id") != "teebotus"
        or receipt.get("target") != "telegram"
    ):
        raise WP070CanaryError("authorization is invalid")
    validate_wp070_canary(
        {
            "schema_version": 1,
            "suite": WP070_CANARY_SUITE,
            "canary_id": receipt.get("canary_id"),
            "recipient_id_hash": receipt.get("recipient_id_hash"),
            "authorization_receipt_hash": authorization.get("authorization_receipt_hash"),
        }
    )
    for field_name, prefix in (
        ("route_fingerprint", _SIGNATURE_PREFIX),
        ("nonce_hash", _DIGEST_PREFIX),
    ):
        value = receipt.get(field_name)
        if (
            not isinstance(value, str)
            or not value.startswith(prefix)
            or len(value) != len(prefix) + 64
            or any(character not in "0123456789abcdef" for character in value[len(prefix) :])
        ):
            raise WP070CanaryError("authorization is invalid")
    receipt_bytes = _canonical_json(receipt)
    receipt_hash = _digest(receipt_bytes)
    if not hmac.compare_digest(
        str(authorization.get("authorization_receipt_hash") or ""), receipt_hash
    ):
        raise WP070CanaryError("authorization is invalid")
    auth_key = _auth_key(provider, instance_name)
    expected_signature = _SIGNATURE_PREFIX + hmac.new(
        auth_key, receipt_bytes, hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(
        str(authorization.get("signature") or ""), expected_signature
    ):
        raise WP070CanaryError("authorization is invalid")
    issued_at = _parse_timestamp(receipt.get("issued_at"))
    expires_at = _parse_timestamp(receipt.get("expires_at"))
    if (
        issued_at > now + MAX_FUTURE_SKEW
        or expires_at <= now
        or expires_at <= issued_at
        or expires_at - issued_at > AUTHORIZATION_TTL
    ):
        raise WP070CanaryError("authorization is invalid")
    return receipt, receipt_hash, auth_key


async def apply_wp070_canary(
    *,
    instance_name: str,
    authorization: Mapping[str, Any],
    provider: InstanceSecretProvider,
    route_loader: RouteLoader,
    bridge_factory: BridgeFactory,
    send_factory: SendFactory,
    now: datetime | None = None,
    request_id_factory: RequestIdFactory | None = None,
) -> dict[str, Any]:
    normalized_instance = str(instance_name or "").strip()
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    receipt, receipt_hash, auth_key = _validate_authorization(
        authorization,
        instance_name=normalized_instance,
        provider=provider,
        now=current,
    )
    selected, route, recipient_id_hash = _select_route(
        route_loader,
        recipient_id_hash=str(receipt["recipient_id_hash"]),
        require_sender=True,
    )
    if not hmac.compare_digest(
        str(receipt["route_fingerprint"]), _route_fingerprint(auth_key, route)
    ):
        raise WP070CanaryError("authorization is invalid")
    canary = {
        "schema_version": 1,
        "suite": WP070_CANARY_SUITE,
        "canary_id": str(receipt["canary_id"]),
        "recipient_id_hash": recipient_id_hash,
        "authorization_receipt_hash": receipt_hash,
    }
    try:
        bridge = bridge_factory()
        send = send_factory(selected)
    except Exception as exc:
        raise WP070CanaryError("canary runtime is unavailable") from exc
    result = await dispatch_provider_v2_canary(
        bridge,
        worker_id="teebotus:telegram",
        canary=canary,
        send=send,
        request_id_factory=request_id_factory,
    )
    if result.get("ok") is not True or result.get("delivery_state") != "delivered":
        raise WP070CanaryError("canary delivery was not confirmed")
    return {
        "schema_version": 1,
        "suite": WP070_CANARY_SUITE,
        "target": "telegram",
        "ok": True,
        "canary_id": str(receipt["canary_id"]),
        "unapproved_deliveries": 0,
        "authorization": "explicit_admin_route",
        "authorization_receipt_hash": receipt_hash,
        "provider_id": "teebotus",
        "provider_call": bool(result["provider_call"]),
        "delivery_state": str(result["delivery_state"]),
        "event_id": str(result["event_id"]),
        "target_delivery_id": str(result["target_delivery_id"]),
        "recipient_id_hash": recipient_id_hash,
        "external_message_ref_hash": str(result["external_message_ref_hash"]),
    }


def _runtime_send_factory(selected: CanaryRoute) -> CanarySendCallback:
    async def send(claim: Mapping[str, Any], recipient_id_hash: str) -> object:
        return await send_provider_v2_canary_claim(
            claim,
            route=selected.route,
            sender=selected.sender,  # type: ignore[arg-type]
            recipient_id_hash=recipient_id_hash,
        )

    return send


def main(
    argv: Sequence[str] | None = None,
    *,
    provider: InstanceSecretProvider | None = None,
    bridge_factory: BridgeFactory | None = None,
    send_factory: SendFactory | None = None,
) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m TeeBotus.admin wp070-canary",
        description="Run signed one-recipient Telegram canary authorization.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    def add_common(command: argparse.ArgumentParser) -> None:
        command.add_argument(
            "--instances-dir",
            default=str(DEFAULT_INSTANCES_DIR),
        )
        command.add_argument("--instance", required=True)
        command.add_argument("--format", choices=("json",), default="json")
        command.add_argument("--output", default="")

    preview_parser = commands.add_parser("preview")
    add_common(preview_parser)
    preview_parser.add_argument("--canary-id", required=True)
    preview_parser.add_argument("--recipient-id-hash", default="")

    apply_parser = commands.add_parser("apply")
    add_common(apply_parser)
    apply_parser.add_argument("--authorization-json", required=True)

    args = parser.parse_args(list(argv) if argv is not None else None)
    original_environment = dict(os.environ)
    try:
        output_path = (
            Path(os.path.abspath(os.fspath(Path(args.output).expanduser())))
            if args.output
            else None
        )
        if output_path is not None:
            validate_owner_only_output_path(output_path)
        instances_dir = Path(args.instances_dir).expanduser()
        instance_name = str(args.instance or "").strip()
        load_project_dotenv_for_instances(instances_dir, environ=os.environ)
        resolved_provider = provider or runtime_secret_provider()

        def route_loader(include_sender: bool) -> Sequence[CanaryRoute]:
            return load_eligible_canary_routes(
                instances_dir=instances_dir,
                instance_name=instance_name,
                provider=resolved_provider,
                env=os.environ,
                include_sender=include_sender,
            )
        if args.command == "preview":
            output = preview_wp070_canary(
                instance_name=instance_name,
                canary_id=args.canary_id,
                recipient_id_hash=args.recipient_id_hash,
                provider=resolved_provider,
                route_loader=route_loader,
            )
        else:
            authorization = read_authorization_json(args.authorization_json)
            store = _instance_store(instances_dir, instance_name, resolved_provider)
            resolved_bridge_factory = bridge_factory or (
                lambda: build_provider_v2_bridge(
                    store,
                    instance_name=instance_name,
                    socket_path=history_dispatcher_socket_path(os.environ),
                    secret_provider=resolved_provider,
                )
            )
            output = asyncio.run(
                apply_wp070_canary(
                    instance_name=instance_name,
                    authorization=authorization,
                    provider=resolved_provider,
                    route_loader=route_loader,
                    bridge_factory=resolved_bridge_factory,
                    send_factory=send_factory or _runtime_send_factory,
                )
            )
        if output_path is not None:
            write_owner_only_json(output_path, output)
        else:
            print(json.dumps(output, ensure_ascii=True, sort_keys=True))
        return 0
    except Exception:
        print(
            json.dumps(
                {"ok": False, "error": "wp070_canary_rejected"},
                ensure_ascii=True,
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return 2
    finally:
        os.environ.clear()
        os.environ.update(original_environment)


if __name__ == "__main__":
    raise SystemExit(main())
