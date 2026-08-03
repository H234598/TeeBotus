from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import signal
import stat
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Mapping, Sequence

from TeeBotus.features.wirtelprimpf.config import WirtelprimpfConfig
from TeeBotus.features.wirtelprimpf.models import (
    GeneratorCapabilities,
    GeneratorModelError,
    GeneratorRequest,
    GeneratorResult,
)
from TeeBotus.llm.hf_pool.redaction import redact_hf_secrets


MAX_ARTIFACT_BYTES = 80 * 1024 * 1024
_ENV_FILE_LIMIT_BYTES = 1024 * 1024
_REQUEST_FILE_LIMIT_BYTES = 64 * 1024
_RESULT_FILE_LIMIT_BYTES = 1024 * 1024
_OUTPUT_CAPTURE_LIMIT_BYTES = 64 * 1024
_ERROR_STREAM_LIMIT_BYTES = 3072
_TERMINATION_GRACE_SECONDS = 5
_KEY_RE = re.compile(r"[A-Z][A-Z0-9_]*")
_TOKEN_RE = re.compile(
    r"\b(?:sk-|xox[baprs]-|gh[pousr]_|github_pat_|glpat-|hf_|gsk_)[A-Za-z0-9_=-]{8,}\b"
)
_BASE_ENV_KEYS = frozenset({"HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR"})
_FIXED_ENV = {"PATH": os.defpath, "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
_STORY_ARTIFACT_KINDS = frozenset({"image", "prompt", "story"})
_SECRET_AGENT_ARTIFACT_KINDS = frozenset({"image", "prompt"})


class GeneratorClientError(RuntimeError):
    """Base error for the isolated Wirtelprimpf generator boundary."""


class GeneratorEnvironmentError(GeneratorClientError):
    """Raised when the private generator environment is unsafe."""


class GeneratorProcessError(GeneratorClientError):
    """Raised when the generator exits unsuccessfully."""


class GeneratorTimeoutError(GeneratorProcessError):
    """Raised after terminating a timed-out generator process group."""


class GeneratorContractError(GeneratorClientError):
    """Raised when generator capabilities, files, or JSON violate the contract."""


@dataclass(frozen=True, slots=True)
class _RuntimePaths:
    python: Path
    script: Path
    env_file: Path
    source_repo: Path


@dataclass(frozen=True, slots=True)
class _ProcessResult:
    returncode: int
    stdout: str
    stderr: str
    stdout_truncated: bool
    stderr_truncated: bool


class _ActiveProcessRegistry:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._generation = 0
        self._active: set[subprocess.Popen[str]] = set()
        self._cancelling_pids: set[int] = set()

    def begin_call(self) -> int:
        with self._lock:
            return self._generation

    def register(self, process: subprocess.Popen[str], generation: int) -> None:
        with self._lock:
            self._active.add(process)
            cancelled = generation != self._generation
        if cancelled:
            self._schedule_cancel(process)

    def unregister(self, process: subprocess.Popen[str]) -> None:
        with self._lock:
            self._active.discard(process)

    def cancel(self) -> None:
        with self._lock:
            self._generation += 1
            active = tuple(self._active)
        for process in active:
            self._schedule_cancel(process)

    def _schedule_cancel(self, process: subprocess.Popen[str]) -> None:
        with self._lock:
            if process.returncode is not None or process.pid in self._cancelling_pids:
                return
            self._cancelling_pids.add(process.pid)
        _signal_process_group(process, signal.SIGTERM)
        threading.Thread(
            target=self._escalate_cancel,
            args=(process,),
            name=f"wirtelprimpf-generator-cancel-{process.pid}",
            daemon=True,
        ).start()

    def _escalate_cancel(self, process: subprocess.Popen[str]) -> None:
        try:
            threading.Event().wait(_TERMINATION_GRACE_SECONDS)
            if process.poll() is None:
                _signal_process_group(process, signal.SIGKILL)
        finally:
            with self._lock:
                self._cancelling_pids.discard(process.pid)


class WirtelprimpfGeneratorClient:
    def __init__(self, config: WirtelprimpfConfig) -> None:
        self._config = config
        self._processes = _ActiveProcessRegistry()
        self._last_capabilities: GeneratorCapabilities | None = None

    def peek_capabilities(self) -> GeneratorCapabilities | None:
        """Return last verified capability result without starting a subprocess."""

        return self._last_capabilities

    def capabilities(self) -> GeneratorCapabilities:
        paths = _runtime_paths(self._config)
        clean_env = _load_generator_environment(paths.env_file)
        return self._capabilities(paths, clean_env, self._processes.begin_call())

    def cancel(self) -> None:
        """Request cancellation of every subprocess active for this client."""

        self._processes.cancel()

    def run(self, request: GeneratorRequest, job_dir: Path) -> GeneratorResult:
        generation = self._processes.begin_call()
        paths = _runtime_paths(self._config)
        checked_request = _checked_generator_request(request)
        private_job = _prepare_job_directory(Path(job_dir))
        request_path = private_job / "request.json"
        _write_or_validate_private_request(request_path, checked_request)
        clean_env = _load_generator_environment(paths.env_file)
        capabilities = self._capabilities(paths, clean_env, generation)

        result_path = private_job / "result.json"
        argv = [
            str(paths.python),
            str(paths.script),
            "--request-file",
            str(request_path),
            "--result-file",
            str(result_path),
        ]
        process_result = _execute_generator(
            argv,
            cwd=paths.source_repo,
            clean_env=clean_env,
            timeout_seconds=self._config.generator_timeout_seconds,
            process_registry=self._processes,
            generation=generation,
        )
        if process_result.returncode != 0 and not os.path.lexists(result_path):
            raise _process_failure(process_result, clean_env)

        validated = self._validate_result(
            _read_generator_result(result_path),
            request=checked_request,
            capabilities=capabilities,
            paths=paths,
            clean_env=clean_env,
        )
        if process_result.returncode != 0 and validated.status != "succeeded_publish_pending":
            raise _process_failure(process_result, clean_env)
        return validated

    def recover(self, request: GeneratorRequest, job_dir: Path) -> GeneratorResult | None:
        """Validate an existing result without starting a generation request."""

        requested_job = Path(job_dir)
        if not os.path.lexists(requested_job):
            return None
        private_job = _existing_job_directory(requested_job)
        result_path = private_job / "result.json"
        if not os.path.lexists(result_path):
            return None
        generation = self._processes.begin_call()
        paths = _runtime_paths(self._config)
        clean_env = _load_generator_environment(paths.env_file)
        capabilities = self._capabilities(paths, clean_env, generation)
        validated = self._validate_result(
            _read_generator_result(result_path),
            request=_checked_generator_request(request),
            capabilities=capabilities,
            paths=paths,
            clean_env=clean_env,
        )
        if not validated.is_deliverable:
            raise GeneratorContractError("recovered generator result is not deliverable")
        return validated

    @staticmethod
    def _validate_result(
        result: GeneratorResult,
        *,
        request: GeneratorRequest,
        capabilities: GeneratorCapabilities,
        paths: _RuntimePaths,
        clean_env: Mapping[str, str],
    ) -> GeneratorResult:
        if result.operation != request.operation:
            raise GeneratorContractError("generator result operation does not match request operation")
        if result.cat_identity != request.secret_agent_cat:
            raise GeneratorContractError("generator result cat_identity does not match request")
        if result.generator_version != capabilities.generator_version:
            raise GeneratorContractError("generator result version does not match capability version")
        allowed_local_root, allowed_repo_root = _artifact_roots(clean_env, paths.source_repo)
        validated = validate_generator_result(
            result,
            expected_request_id=request.request_id,
            allowed_local_root=allowed_local_root,
            allowed_repo_root=allowed_repo_root,
        )
        if (
            request.operation == "secret_agent"
            and not request.publish
            and (
                any(artifact.repo_path is not None for artifact in validated.artifacts)
                or validated.publication.repository_updated
                or bool(validated.publication.commit_sha)
                or validated.publication.push_status != "not_requested"
            )
        ):
            raise GeneratorContractError(
                "private secret-agent result must not contain repository publication"
            )
        return validated

    def _capabilities(
        self,
        paths: _RuntimePaths,
        clean_env: Mapping[str, str],
        generation: int,
    ) -> GeneratorCapabilities:
        argv = [str(paths.python), str(paths.script), "--contract-capabilities", "--json"]
        process_result = _execute_generator(
            argv,
            cwd=paths.source_repo,
            clean_env=clean_env,
            timeout_seconds=self._config.generator_timeout_seconds,
            process_registry=self._processes,
            generation=generation,
        )
        if process_result.returncode != 0:
            raise _process_failure(process_result, clean_env)
        if process_result.stdout_truncated:
            raise GeneratorContractError("generator capabilities output exceeds size limit")
        try:
            payload = json.loads(process_result.stdout)
            if not isinstance(payload, Mapping):
                raise GeneratorModelError("generator capabilities must be an object")
            capabilities = GeneratorCapabilities.from_mapping(payload)
        except (json.JSONDecodeError, GeneratorModelError) as exc:
            raise GeneratorContractError(f"invalid generator capabilities: {exc}") from exc
        if (
            1 not in capabilities.contract_schema_versions
            or not {"story", "secret_agent"}.issubset(capabilities.operations)
            or not {"morticia", "gomez"}.issubset(capabilities.cats)
        ):
            raise GeneratorContractError("generator capabilities are incompatible with contract schema 1")
        self._last_capabilities = capabilities
        return capabilities


def _checked_generator_request(request: GeneratorRequest) -> GeneratorRequest:
    try:
        return GeneratorRequest.from_mapping(request.to_mapping())
    except (AttributeError, GeneratorModelError) as exc:
        raise GeneratorContractError(f"invalid generator request: {exc}") from exc


def validate_generator_result(
    result: GeneratorResult,
    *,
    expected_request_id: str,
    allowed_local_root: Path,
    allowed_repo_root: Path,
) -> GeneratorResult:
    try:
        checked = GeneratorResult.from_mapping(result.to_mapping())
    except (AttributeError, GeneratorModelError) as exc:
        raise GeneratorContractError(f"invalid generator result: {exc}") from exc
    if checked.request_id != expected_request_id:
        raise GeneratorContractError("generator result request_id does not match request")

    local_root = _resolve_artifact_root(Path(allowed_local_root), "local artifact root")
    repo_root = _resolve_artifact_root(Path(allowed_repo_root), "repository artifact root")
    allowed_kinds = (
        _STORY_ARTIFACT_KINDS if checked.operation == "story" else _SECRET_AGENT_ARTIFACT_KINDS
    )
    seen_local_paths: set[Path] = set()
    for artifact in checked.artifacts:
        if artifact.kind not in allowed_kinds:
            raise GeneratorContractError(
                f"artifact kind {artifact.kind!r} is invalid for operation {checked.operation!r}"
            )
        local_path = _resolve_artifact_file(
            artifact.local_path,
            root=local_root,
            label="local artifact",
            require_relative=False,
        )
        if (
            checked.operation == "secret_agent"
            and local_path.parent != local_root / "secret-agents"
        ):
            raise GeneratorContractError(
                "secret-agent artifact is outside the dedicated secret-agent root"
            )
        if local_path in seen_local_paths:
            raise GeneratorContractError("generator result contains duplicate local artifact paths")
        seen_local_paths.add(local_path)
        _validate_artifact_content(local_path, artifact.bytes, artifact.sha256, "local artifact")
        if artifact.repo_path is not None:
            portable_repo_path = _portable_repository_artifact_path(artifact.repo_path)
            repo_path = _resolve_artifact_file(
                portable_repo_path,
                root=repo_root,
                label="repository artifact",
                require_relative=True,
            )
            _validate_artifact_content(repo_path, artifact.bytes, artifact.sha256, "repository artifact")

    if checked.status in {"succeeded", "succeeded_publish_pending"} and not checked.is_deliverable:
        raise GeneratorContractError("successful generator result has no deliverable image artifact")
    if checked.status == "failed_publish" and checked.is_deliverable:
        raise GeneratorContractError("failed_publish must be succeeded_publish_pending when artifacts are deliverable")
    return checked


def _runtime_paths(config: WirtelprimpfConfig) -> _RuntimePaths:
    try:
        config.validate_runtime_paths()
    except ValueError as exc:
        raise GeneratorClientError("invalid Wirtelprimpf generator runtime configuration") from exc
    if not config.enabled:
        raise GeneratorClientError("Wirtelprimpf generator is disabled")
    if (
        config.generator_python is None
        or config.generator_script is None
        or config.generator_env_file is None
        or config.repo_path is None
    ):
        raise GeneratorClientError("Wirtelprimpf generator runtime paths are incomplete")
    return _RuntimePaths(
        python=config.generator_python,
        script=config.generator_script,
        env_file=config.generator_env_file,
        source_repo=config.repo_path,
    )


def _load_generator_environment(path: Path) -> dict[str, str]:
    raw = _read_private_file(
        path,
        maximum_bytes=_ENV_FILE_LIMIT_BYTES,
        label="generator environment file",
        error_type=GeneratorEnvironmentError,
        allowed_modes=frozenset({0o400, 0o600}),
    )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GeneratorEnvironmentError("generator environment file must be UTF-8") from exc
    if "\r" in text or "\x00" in text:
        raise GeneratorEnvironmentError("generator environment file contains control characters")

    parsed: dict[str, str] = {}
    seen: set[str] = set()
    for line_number, line in enumerate(text.split("\n"), start=1):
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if not separator or _KEY_RE.fullmatch(key) is None:
            raise GeneratorEnvironmentError(f"invalid generator environment line {line_number}")
        if key in seen:
            raise GeneratorEnvironmentError(f"duplicate generator environment key on line {line_number}")
        seen.add(key)
        if any(character in value for character in ("$", "`")) or any(
            ord(character) < 0x20 or ord(character) == 0x7F for character in value
        ):
            raise GeneratorEnvironmentError(f"unsafe generator environment value on line {line_number}")
        if _is_stripped_environment_key(key):
            continue
        if not _is_allowed_environment_key(key):
            raise GeneratorEnvironmentError(f"generator environment key is not allowed on line {line_number}")
        if key not in _FIXED_ENV:
            parsed[key] = value

    clean = {key: os.environ[key] for key in _BASE_ENV_KEYS if key in os.environ}
    clean.update(parsed)
    clean.update(_FIXED_ENV)
    return clean


def _is_allowed_environment_key(key: str) -> bool:
    return key == "OPENAI_API_KEY" or key.startswith("WIRTELPRIMPF_") or key in _BASE_ENV_KEYS | _FIXED_ENV.keys()


def _is_stripped_environment_key(key: str) -> bool:
    return key.startswith(("GIT_", "PYTHON", "LD_", "DYLD_"))


def _prepare_job_directory(job_dir: Path) -> Path:
    job_dir = _private_job_directory(job_dir, create=True)
    if os.path.lexists(job_dir / "result.json"):
        raise GeneratorContractError("generator job result.json must not already exist")
    return job_dir


def _existing_job_directory(job_dir: Path) -> Path:
    return _private_job_directory(job_dir, create=False)


def _private_job_directory(job_dir: Path, *, create: bool) -> Path:
    if not job_dir.is_absolute() or ".." in job_dir.parts:
        raise GeneratorContractError("generator job directory must be an absolute normalized path")
    _reject_symlink_components(job_dir, "generator job directory")
    try:
        job_stat = job_dir.stat(follow_symlinks=False)
    except FileNotFoundError:
        if not create:
            raise GeneratorContractError("generator job directory does not exist") from None
        try:
            job_dir.mkdir(mode=0o700)
        except OSError as exc:
            raise GeneratorContractError("cannot create private generator job directory") from exc
        job_stat = job_dir.stat(follow_symlinks=False)
    except OSError as exc:
        raise GeneratorContractError("cannot inspect generator job directory") from exc
    if not stat.S_ISDIR(job_stat.st_mode) or stat.S_IMODE(job_stat.st_mode) != 0o700:
        raise GeneratorContractError("generator job directory must be a regular 0700 directory")
    return job_dir


def _write_private_json_atomically(path: Path, value: Mapping[str, object]) -> None:
    encoded = (json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    temporary = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = -1
    try:
        descriptor = os.open(temporary, flags, 0o600)
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb", closefd=True) as handle:
            descriptor = -1
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except OSError as exc:
        raise GeneratorContractError("cannot write private generator request") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _write_or_validate_private_request(path: Path, request: GeneratorRequest) -> None:
    expected_mapping = request.to_mapping()
    expected_bytes = (json.dumps(expected_mapping, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    if not os.path.lexists(path):
        _write_private_json_atomically(path, expected_mapping)
        return
    raw = _read_private_file(
        path,
        maximum_bytes=_REQUEST_FILE_LIMIT_BYTES,
        label="existing generator request",
        error_type=GeneratorContractError,
        allowed_modes=frozenset({0o600}),
    )
    try:
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, Mapping):
            raise GeneratorModelError("generator request must be an object")
        existing = GeneratorRequest.from_mapping(payload)
    except (UnicodeDecodeError, json.JSONDecodeError, GeneratorModelError) as exc:
        raise GeneratorContractError("existing generator request violates contract") from exc
    if raw != expected_bytes or existing.to_mapping() != expected_mapping:
        raise GeneratorContractError("existing generator request does not match retry request")


def _execute_generator(
    argv: Sequence[str],
    *,
    cwd: Path,
    clean_env: Mapping[str, str],
    timeout_seconds: float,
    process_registry: _ActiveProcessRegistry,
    generation: int,
) -> _ProcessResult:
    try:
        process = subprocess.Popen(
            list(argv),
            cwd=cwd,
            env=dict(clean_env),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
            shell=False,
        )
    except OSError as exc:
        raise GeneratorProcessError("generator process could not be started") from exc

    process_registry.register(process, generation)
    try:
        assert process.stdout is not None
        assert process.stderr is not None
        stdout_buffer = bytearray()
        stderr_buffer = bytearray()
        stdout_truncated = [False]
        stderr_truncated = [False]
        readers = [
            threading.Thread(
                target=_drain_bounded_output,
                args=(process.stdout, stdout_buffer, stdout_truncated),
                daemon=True,
            ),
            threading.Thread(
                target=_drain_bounded_output,
                args=(process.stderr, stderr_buffer, stderr_truncated),
                daemon=True,
            ),
        ]
        for reader in readers:
            reader.start()
        try:
            process.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired as exc:
            _terminate_process_group(process)
            _join_output_readers(readers)
            raise GeneratorTimeoutError("generator process timed out and its process group was terminated") from exc
        _join_output_readers(readers)
        return _ProcessResult(
            returncode=process.returncode or 0,
            stdout=stdout_buffer.decode("utf-8", errors="replace"),
            stderr=stderr_buffer.decode("utf-8", errors="replace"),
            stdout_truncated=stdout_truncated[0],
            stderr_truncated=stderr_truncated[0],
        )
    finally:
        process_registry.unregister(process)


def _drain_bounded_output(stream: IO[str], output: bytearray, truncated: list[bool]) -> None:
    try:
        while chunk := stream.read(8192):
            encoded = chunk.encode("utf-8", errors="replace")
            remaining = _OUTPUT_CAPTURE_LIMIT_BYTES - len(output)
            if remaining > 0:
                output.extend(encoded[:remaining])
            if len(encoded) > remaining:
                truncated[0] = True
    except (OSError, ValueError):
        truncated[0] = True


def _join_output_readers(readers: Sequence[threading.Thread]) -> None:
    for reader in readers:
        reader.join(timeout=2)


def _terminate_process_group(process: subprocess.Popen[str]) -> None:
    _signal_process_group(process, signal.SIGTERM)
    try:
        process.wait(timeout=_TERMINATION_GRACE_SECONDS)
        return
    except subprocess.TimeoutExpired:
        pass
    _signal_process_group(process, signal.SIGKILL)
    try:
        process.wait(timeout=_TERMINATION_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        pass


def _signal_process_group(process: subprocess.Popen[str], sent_signal: signal.Signals) -> None:
    try:
        os.killpg(process.pid, sent_signal)
    except (ProcessLookupError, PermissionError):
        pass


def _process_failure(result: _ProcessResult, clean_env: Mapping[str, str]) -> GeneratorProcessError:
    stdout = _redacted_output(result.stdout, clean_env, result.stdout_truncated)
    stderr = _redacted_output(result.stderr, clean_env, result.stderr_truncated)
    return GeneratorProcessError(
        f"generator process failed with exit code {result.returncode}; stdout={stdout!r}; stderr={stderr!r}"
    )


def _redacted_output(text: str, clean_env: Mapping[str, str], truncated: bool) -> str:
    redacted = text
    for key, value in sorted(clean_env.items(), key=lambda item: len(item[1]), reverse=True):
        if value and _is_secret_environment_key(key):
            redacted = redacted.replace(value, "<redacted>")
    redacted = redact_hf_secrets(redacted)
    redacted = _TOKEN_RE.sub("<redacted>", redacted)
    redacted = redacted.replace("\r", " ").replace("\n", " ").strip()
    encoded = redacted.encode("utf-8")
    if len(encoded) > _ERROR_STREAM_LIMIT_BYTES:
        encoded = encoded[:_ERROR_STREAM_LIMIT_BYTES]
        redacted = encoded.decode("utf-8", errors="ignore")
        truncated = True
    if truncated:
        redacted += " …<truncated>"
    return redacted


def _is_secret_environment_key(key: str) -> bool:
    normalized = key.upper()
    return any(part in normalized for part in ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL"))


def _read_generator_result(path: Path) -> GeneratorResult:
    if not os.path.lexists(path):
        raise GeneratorContractError("generator result file is missing")
    raw = _read_private_file(
        path,
        maximum_bytes=_RESULT_FILE_LIMIT_BYTES,
        label="generator result file",
        error_type=GeneratorContractError,
        allowed_modes=frozenset({0o600}),
    )
    try:
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, Mapping):
            raise GeneratorModelError("generation result must be an object")
        return GeneratorResult.from_mapping(payload)
    except (UnicodeDecodeError, json.JSONDecodeError, GeneratorModelError) as exc:
        raise GeneratorContractError(f"invalid generator result: {exc}") from exc


def _read_private_file(
    path: Path,
    *,
    maximum_bytes: int,
    label: str,
    error_type: type[GeneratorClientError],
    allowed_modes: frozenset[int],
) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise error_type(f"{label} must be a readable regular non-symlink file") from exc
    try:
        file_stat = os.fstat(descriptor)
        mode = stat.S_IMODE(file_stat.st_mode)
        if not stat.S_ISREG(file_stat.st_mode) or mode not in allowed_modes:
            raise error_type(f"{label} must be a private regular file")
        if file_stat.st_size > maximum_bytes:
            raise error_type(f"{label} exceeds size limit")
        chunks: list[bytes] = []
        remaining = maximum_bytes + 1
        while remaining > 0:
            chunk = os.read(descriptor, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        value = b"".join(chunks)
        if len(value) > maximum_bytes:
            raise error_type(f"{label} exceeds size limit")
        return value
    finally:
        os.close(descriptor)


def _artifact_roots(clean_env: Mapping[str, str], source_repo: Path) -> tuple[Path, Path]:
    home = Path(clean_env.get("HOME", str(Path.home())))
    local_value = clean_env.get("WIRTELPRIMPF_LOCAL_OUTDIR", str(home / "Hintergrundbilder"))
    repo_value = clean_env.get("WIRTELPRIMPF_REPO_PATH", str(source_repo))
    return _expand_private_path(local_value, home), _expand_private_path(repo_value, home)


def _expand_private_path(value: str, home: Path) -> Path:
    if value == "~":
        candidate = home
    elif value.startswith("~/"):
        candidate = home / value[2:]
    elif value.startswith("~"):
        raise GeneratorContractError("generator artifact root uses an unsupported home expansion")
    else:
        candidate = Path(value)
    if not candidate.is_absolute() or ".." in candidate.parts:
        raise GeneratorContractError("generator artifact root must be an absolute normalized path")
    return candidate


def _resolve_artifact_root(path: Path, label: str) -> Path:
    if not path.is_absolute() or ".." in path.parts:
        raise GeneratorContractError(f"{label} must be an absolute normalized path")
    _reject_symlink_components(path, label)
    try:
        root_stat = path.stat(follow_symlinks=False)
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise GeneratorContractError(f"{label} must exist") from exc
    if not stat.S_ISDIR(root_stat.st_mode):
        raise GeneratorContractError(f"{label} must be a directory")
    return resolved


def _resolve_artifact_file(
    value: str,
    *,
    root: Path,
    label: str,
    require_relative: bool,
) -> Path:
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in value):
        raise GeneratorContractError(f"{label} path contains control characters")
    raw_path = Path(value)
    if ".." in raw_path.parts or (require_relative and raw_path.is_absolute()):
        raise GeneratorContractError(f"{label} path escapes artifact root")
    candidate = root / raw_path if not raw_path.is_absolute() else raw_path
    _reject_symlink_components(candidate, label)
    try:
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(root)
        file_stat = candidate.stat(follow_symlinks=False)
    except (OSError, ValueError) as exc:
        raise GeneratorContractError(f"{label} path is outside its allowed artifact root") from exc
    if not stat.S_ISREG(file_stat.st_mode):
        raise GeneratorContractError(f"{label} must be a regular file")
    return resolved


def _portable_repository_artifact_path(value: str) -> str:
    parts = value.split("/")
    if (
        "\\" in value
        or len(parts) < 2
        or parts[0] != "Wirtelprimpf"
        or any(not part or part in {".", ".."} for part in parts)
        or any(ord(character) < 0x20 or ord(character) == 0x7F for character in value)
    ):
        raise GeneratorContractError("repository artifact path violates contract schema 1")
    return value


def _validate_artifact_content(path: Path, expected_size: int, expected_hash: str, label: str) -> None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise GeneratorContractError(f"{label} cannot be read safely") from exc
    try:
        file_stat = os.fstat(descriptor)
        if not stat.S_ISREG(file_stat.st_mode):
            raise GeneratorContractError(f"{label} must be a regular file")
        if file_stat.st_size > MAX_ARTIFACT_BYTES or expected_size > MAX_ARTIFACT_BYTES:
            raise GeneratorContractError(f"{label} exceeds the 80 MiB limit")
        if file_stat.st_size != expected_size:
            raise GeneratorContractError(f"{label} size does not match generator result")
        digest = hashlib.sha256()
        bytes_read = 0
        while chunk := os.read(descriptor, 1024 * 1024):
            bytes_read += len(chunk)
            if bytes_read > MAX_ARTIFACT_BYTES:
                raise GeneratorContractError(f"{label} exceeds the 80 MiB limit")
            digest.update(chunk)
        if digest.hexdigest() != expected_hash:
            raise GeneratorContractError(f"{label} hash does not match generator result")
    finally:
        os.close(descriptor)


def _reject_symlink_components(path: Path, label: str) -> None:
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        try:
            component_stat = current.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise GeneratorContractError(f"cannot inspect {label}") from exc
        if stat.S_ISLNK(component_stat.st_mode):
            raise GeneratorContractError(f"{label} must not contain a symlink")
