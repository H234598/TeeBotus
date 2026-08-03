from __future__ import annotations

import hashlib
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, replace
from io import StringIO
from pathlib import Path
from typing import Any

import pytest

from TeeBotus.features.wirtelprimpf.config import WirtelprimpfConfig
from TeeBotus.features.wirtelprimpf.generator_client import (
    MAX_ARTIFACT_BYTES,
    GeneratorClientError,
    GeneratorContractError,
    GeneratorEnvironmentError,
    GeneratorProcessError,
    GeneratorTimeoutError,
    WirtelprimpfGeneratorClient,
    _RuntimePaths,
    validate_generator_result,
)
from TeeBotus.features.wirtelprimpf.models import (
    GeneratorArtifact,
    GeneratorCapabilities,
    GeneratorPublication,
    GeneratorRequest,
    GeneratorResult,
)


REQUEST_ID = "11111111-1111-4111-8111-111111111111"
SECRET = "sk-test-generator-secret-12345678"

FAKE_GENERATOR = r'''#!/usr/bin/env python3
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

OTHER_REQUEST_ID = "22222222-2222-4222-8222-222222222222"


def record(phase):
    path = Path(os.environ["WIRTELPRIMPF_TEST_LOG"])
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "phase": phase,
            "argv": [sys.executable, *sys.argv],
            "env": dict(os.environ),
            "pid": os.getpid(),
        }, sort_keys=True) + "\n")


mode = os.environ.get("WIRTELPRIMPF_TEST_MODE", "success")
if sys.argv[1:] == ["--contract-capabilities", "--json"]:
    record("capabilities")
    operations = ["story"] if mode == "bad_capabilities" else ["story", "secret_agent"]
    cats = ["morticia"] if mode == "bad_capabilities" else ["morticia", "gomez"]
    print(json.dumps({
        "contract_schema_versions": [1],
        "generator_version": "1.0.0",
        "operations": operations,
        "cats": cats,
        "metadata_schema_versions": [1],
        "modes": ["classic", "story", "both"],
    }))
    raise SystemExit(0)

record("run")
if mode == "block_ignore_term":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    child = subprocess.Popen([
        sys.executable,
        "-c",
        "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)",
    ])
    path = Path(os.environ["WIRTELPRIMPF_TEST_LOG"])
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "phase": "blocking",
            "pid": os.getpid(),
            "child_pid": child.pid,
        }, sort_keys=True) + "\n")
    while True:
        time.sleep(1)
if mode == "fail_loud":
    secret = os.environ["OPENAI_API_KEY"]
    sys.stdout.write(
        "password=plain-password Bearer plain-bearer "
        "target=https://user:url-password@example.test/path\n"
    )
    sys.stderr.write(
        "access_token=plain-access-token "
        "target=https://example.test/path?token=plain-query-token\n"
    )
    sys.stdout.write(("stdout " + secret + "\n") * 20000)
    sys.stderr.write(("stderr api_key=" + secret + "\n") * 20000)
    raise SystemExit(7)

request_path = Path(sys.argv[sys.argv.index("--request-file") + 1])
result_path = Path(sys.argv[sys.argv.index("--result-file") + 1])
request = json.loads(request_path.read_text(encoding="utf-8"))
if mode in {"missing_result", "missing_result_exit_2"}:
    raise SystemExit(2 if mode == "missing_result_exit_2" else 0)

local_root = Path(os.environ["WIRTELPRIMPF_LOCAL_OUTDIR"])
artifact_path = local_root / "generated.png"
artifact_bytes = b"fake-image-bytes"
artifact_path.write_bytes(artifact_bytes)
artifact_path.chmod(0o600)
operation = "secret_agent" if mode == "wrong_operation" else request["operation"]
result = {
    "schema_version": 2 if mode == "unknown_schema" else 1,
    "request_id": (
        OTHER_REQUEST_ID
        if mode in {"wrong_request_id", "invalid_pending_exit_2"}
        else request["request_id"]
    ),
    "generator_version": "1.0.0",
    "status": (
        "succeeded_publish_pending"
        if mode in {"publish_pending_exit_2", "invalid_pending_exit_2"}
        else "succeeded"
    ),
    "provider_request_started": True,
    "generation_id": "generation-fixture",
    "operation": operation,
    "cat_identity": "morticia" if operation == "secret_agent" else None,
    "created_at_utc": "2026-08-03T08:00:00+00:00",
    "story_volume": 1 if operation == "story" else None,
    "story_title": "Fixture" if operation == "story" else "",
    "artifacts": [{
        "kind": "image",
        "local_path": str(artifact_path),
        "repo_path": None,
        "sha256": hashlib.sha256(artifact_bytes).hexdigest(),
        "bytes": len(artifact_bytes),
    }],
    "publication": {
        "repository_updated": False,
        "commit_sha": "",
        "push_status": "not_requested",
    },
    "warnings": ["publish failed"] if mode == "publish_pending_exit_2" else [],
}
result_path.write_text(json.dumps(result), encoding="utf-8")
result_path.chmod(0o600)
if mode in {"publish_pending_exit_2", "invalid_pending_exit_2", "succeeded_exit_2"}:
    raise SystemExit(2)
'''


@dataclass(frozen=True)
class GeneratorRuntime:
    config: WirtelprimpfConfig
    env_file: Path
    generator_script: Path
    local_root: Path
    published_root: Path
    log_path: Path


def _run_git(*args: str, cwd: Path | None = None) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=10,
    )


def _write_environment(runtime: GeneratorRuntime, *extra_lines: str) -> None:
    home = runtime.env_file.parent / "home"
    home.mkdir(mode=0o700, exist_ok=True)
    lines = [
        f"OPENAI_API_KEY={SECRET}",
        f"HOME={home}",
        f"WIRTELPRIMPF_LOCAL_OUTDIR={runtime.local_root}",
        f"WIRTELPRIMPF_REPO_PATH={runtime.published_root}",
        f"WIRTELPRIMPF_TEST_LOG={runtime.log_path}",
        *extra_lines,
    ]
    runtime.env_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    runtime.env_file.chmod(0o600)


@pytest.fixture
def generator_runtime(tmp_path: Path) -> GeneratorRuntime:
    generator_repo = tmp_path / "Wirtelprimpf-generator"
    _run_git("init", "--quiet", str(generator_repo))
    generator_script = generator_repo / "Sourcecode" / "fake_generator.py"
    generator_script.parent.mkdir()
    generator_script.write_text(FAKE_GENERATOR, encoding="utf-8")
    generator_script.chmod(0o600)
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    env_file = private / "generator.env"
    local_root = tmp_path / "local-output"
    local_root.mkdir(mode=0o700)
    published_root = tmp_path / "published-output"
    published_root.mkdir(mode=0o700)
    archive_root = private / "archives"
    archive = archive_root / "Wirtelprimpf-0001"
    _run_git("init", "--quiet", str(archive))
    (archive / "archive-manifest.json").write_text(
        json.dumps(
            {
                "archive_index": 1,
                "book_end": 5,
                "book_start": 1,
                "domain": "wirtelprimpf-0001.telacore.org",
                "repository": "Wirtelprimpf-0001",
                "schema_version": "1.0.0",
                "status": "active",
                "stories_per_book": 10,
                "story_end": 50,
                "story_start": 1,
                "volume_end": 50,
                "volume_start": 1,
            }
        ),
        encoding="utf-8",
    )
    _run_git("-C", str(archive), "add", "archive-manifest.json")
    _run_git(
        "-C",
        str(archive),
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "commit.gpgSign=false",
        "commit",
        "--quiet",
        "-m",
        "fixture archive",
    )
    _run_git("-C", str(archive), "update-ref", "refs/remotes/origin/main", "HEAD")
    platform_state = private / "platform-state.json"
    platform_state.write_text(
        json.dumps(
            {
                "active_archive_index": 1,
                "completed_volumes": 1,
                "current_volume": 2,
                "rotation": None,
                "schema_version": "1.0.0",
            }
        ),
        encoding="utf-8",
    )
    platform_state.chmod(0o600)
    runtime = GeneratorRuntime(
        config=WirtelprimpfConfig(
            enabled=True,
            generator_python=Path(sys.executable).resolve(strict=True),
            generator_script=generator_script,
            generator_env_file=env_file,
            repo_path=generator_repo,
            platform_state_path=platform_state,
            archive_root=archive_root,
            generator_timeout_seconds=10,
        ),
        env_file=env_file,
        generator_script=generator_script,
        local_root=local_root,
        published_root=published_root,
        log_path=private / "generator.jsonl",
    )
    _write_environment(runtime)
    runtime.config.validate_runtime_paths()
    return runtime


def _story_request() -> GeneratorRequest:
    return GeneratorRequest(
        schema_version=1,
        request_id=REQUEST_ID,
        operation="story",
        secret_agent_cat=None,
        requested_at_utc="2026-08-03T08:00:00+00:00",
        publish=True,
    )


def _secret_agent_request() -> GeneratorRequest:
    return GeneratorRequest(
        schema_version=1,
        request_id=REQUEST_ID,
        operation="secret_agent",
        secret_agent_cat="gomez",
        requested_at_utc="2026-08-03T08:00:00+00:00",
        publish=True,
    )


def _records(runtime: GeneratorRuntime) -> list[dict[str, Any]]:
    return [json.loads(line) for line in runtime.log_path.read_text(encoding="utf-8").splitlines()]


def _wait_for_record(runtime: GeneratorRuntime, phase: str, timeout: float = 3.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if runtime.log_path.exists():
            for record in _records(runtime):
                if record["phase"] == phase:
                    return record
        time.sleep(0.01)
    raise AssertionError(f"generator phase did not appear: {phase}")


def _process_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _artifact_result(
    artifact: Path,
    *,
    status: str = "succeeded",
    kind: str = "image",
    operation: str = "story",
    repo_path: str | None = None,
) -> GeneratorResult:
    content = artifact.read_bytes() if artifact.is_file() else b""
    return GeneratorResult(
        schema_version=1,
        request_id=REQUEST_ID,
        generator_version="1.0.0",
        status=status,
        provider_request_started=True,
        generation_id="generation-fixture",
        operation=operation,
        cat_identity="morticia" if operation == "secret_agent" else None,
        created_at_utc="2026-08-03T08:00:00+00:00",
        story_volume=1 if operation == "story" else None,
        story_title="Fixture" if operation == "story" else "",
        artifacts=(
            GeneratorArtifact(
                kind=kind,
                local_path=str(artifact),
                repo_path=repo_path,
                sha256=hashlib.sha256(content).hexdigest(),
                bytes=len(content),
            ),
        ),
        publication=GeneratorPublication(
            repository_updated=False,
            commit_sha="",
            push_status="not_requested",
        ),
        warnings=(),
    )


def test_client_uses_fixed_argv_and_reads_result(
    generator_runtime: GeneratorRuntime,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_popen = subprocess.Popen
    popen_calls: list[tuple[list[str], dict[str, Any]]] = []

    def recording_popen(argv: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        popen_calls.append((argv, kwargs))
        return original_popen(argv, **kwargs)

    monkeypatch.setattr("TeeBotus.features.wirtelprimpf.generator_client.subprocess.Popen", recording_popen)
    client = WirtelprimpfGeneratorClient(generator_runtime.config)
    job_dir = tmp_path / "job"

    result = client.run(_story_request(), job_dir)

    assert result.status == "succeeded"
    assert popen_calls[-1][0] == [
        str(generator_runtime.config.generator_python),
        str(generator_runtime.generator_script),
        "--request-file",
        str(job_dir / "request.json"),
        "--result-file",
        str(job_dir / "result.json"),
    ]
    assert json.loads((job_dir / "request.json").read_text(encoding="utf-8")) == _story_request().to_mapping()
    assert stat.S_IMODE(job_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE((job_dir / "request.json").stat().st_mode) == 0o600
    assert stat.S_IMODE((job_dir / "result.json").stat().st_mode) == 0o600


def test_client_never_uses_shell(
    generator_runtime: GeneratorRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_popen = subprocess.Popen
    kwargs_seen: list[dict[str, Any]] = []

    def recording_popen(argv: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        kwargs_seen.append(kwargs)
        return original_popen(argv, **kwargs)

    monkeypatch.setattr("TeeBotus.features.wirtelprimpf.generator_client.subprocess.Popen", recording_popen)

    WirtelprimpfGeneratorClient(generator_runtime.config).capabilities()

    assert kwargs_seen
    assert all(kwargs.get("shell", False) is False for kwargs in kwargs_seen)


def test_environment_allowlists_only_required_keys(
    generator_runtime: GeneratorRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEEBOTUS_LEAK", "must-not-leak")
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "malicious")
    monkeypatch.setenv("PYTHONPATH", "/malicious/python")
    monkeypatch.setenv("LD_PRELOAD", "/malicious/loader.so")
    _write_environment(
        generator_runtime,
        "GIT_DIR=/malicious/git",
        "PYTHONHOME=/malicious/python-home",
        "DYLD_INSERT_LIBRARIES=/malicious/dylib",
    )

    WirtelprimpfGeneratorClient(generator_runtime.config).capabilities()

    child_env = _records(generator_runtime)[0]["env"]
    assert child_env["OPENAI_API_KEY"] == SECRET
    assert child_env["PATH"] == os.defpath
    assert child_env["LANG"] == "C.UTF-8"
    assert child_env["LC_ALL"] == "C.UTF-8"
    assert "TEEBOTUS_LEAK" not in child_env
    assert not any(key.startswith("GIT_") for key in child_env)
    assert not any(key.startswith("PYTHON") for key in child_env)
    assert not any(key.startswith(("LD_", "DYLD_")) for key in child_env)


def test_read_only_private_environment_file_is_accepted(generator_runtime: GeneratorRuntime) -> None:
    generator_runtime.env_file.chmod(0o400)

    capabilities = WirtelprimpfGeneratorClient(generator_runtime.config).capabilities()

    assert capabilities.contract_schema_versions == (1,)


@pytest.mark.parametrize(
    "invalid_lines",
    [
        ("export OPENAI_API_KEY=secret",),
        ("OPENAI_API_KEY=$(id)",),
        ("OPENAI_API_KEY=`id`",),
        ("OPENAI_API_KEY=$HOME",),
        ("OPENAI_API_KEY=first", "OPENAI_API_KEY=second"),
        ("lowercase=value",),
        ("UNRELATED=value",),
        ("OPENAI_API_KEY=first\\", "continued"),
    ],
)
def test_environment_file_rejects_unsafe_or_duplicate_keys(
    generator_runtime: GeneratorRuntime,
    invalid_lines: tuple[str, ...],
) -> None:
    _write_environment(generator_runtime, *invalid_lines)

    with pytest.raises(GeneratorEnvironmentError):
        WirtelprimpfGeneratorClient(generator_runtime.config).capabilities()


def test_timeout_terminates_process_group_then_kills(
    generator_runtime: GeneratorRuntime,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    capabilities_json = json.dumps(
        {
            "contract_schema_versions": [1],
            "generator_version": "1.0.0",
            "operations": ["story", "secret_agent"],
            "cats": ["morticia", "gomez"],
            "metadata_schema_versions": [1],
            "modes": ["classic", "story", "both"],
        }
    )
    wait_timeouts: list[float] = []
    signals: list[int] = []

    class FakeProcess:
        def __init__(self, *, capabilities: bool) -> None:
            self.pid = 4242
            self.returncode: int | None = None
            self.stdout = StringIO(capabilities_json if capabilities else "")
            self.stderr = StringIO()
            self._capabilities = capabilities
            self._wait_calls = 0

        def wait(self, timeout: float) -> int:
            wait_timeouts.append(timeout)
            self._wait_calls += 1
            if self._capabilities:
                self.returncode = 0
                return 0
            if self._wait_calls <= 2:
                raise subprocess.TimeoutExpired("fake-generator", timeout)
            self.returncode = -signal.SIGKILL
            return self.returncode

    popen_calls = 0

    def fake_popen(_argv: list[str], **_kwargs: Any) -> FakeProcess:
        nonlocal popen_calls
        popen_calls += 1
        return FakeProcess(capabilities=popen_calls == 1)

    monkeypatch.setattr(WirtelprimpfConfig, "validate_runtime_paths", lambda _self: None)
    monkeypatch.setattr("TeeBotus.features.wirtelprimpf.generator_client.subprocess.Popen", fake_popen)
    monkeypatch.setattr(
        "TeeBotus.features.wirtelprimpf.generator_client.os.killpg",
        lambda _pid, sent_signal: signals.append(sent_signal),
    )

    with pytest.raises(GeneratorTimeoutError, match="timed out"):
        WirtelprimpfGeneratorClient(generator_runtime.config).run(_story_request(), tmp_path / "job")

    assert signals == [signal.SIGTERM, signal.SIGKILL]
    assert wait_timeouts == [10, 10, 5, 5]


def test_cancel_terminates_active_process_group_without_blocking_caller(
    generator_runtime: GeneratorRuntime,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_environment(generator_runtime, "WIRTELPRIMPF_TEST_MODE=block_ignore_term")
    monkeypatch.setattr(
        "TeeBotus.features.wirtelprimpf.generator_client._TERMINATION_GRACE_SECONDS",
        0.05,
    )
    client = WirtelprimpfGeneratorClient(generator_runtime.config)
    errors: list[BaseException] = []

    def run_client() -> None:
        try:
            client.run(_story_request(), tmp_path / "job")
        except BaseException as exc:  # noqa: BLE001 - assertion captures worker-thread failure.
            errors.append(exc)

    run_thread = threading.Thread(target=run_client, name="real-generator-client")
    run_thread.start()
    blocking = _wait_for_record(generator_runtime, "blocking")

    started = time.monotonic()
    client.cancel()
    cancel_elapsed = time.monotonic() - started
    run_thread.join(timeout=2)

    assert cancel_elapsed < 0.2
    assert not run_thread.is_alive()
    assert errors and isinstance(errors[0], GeneratorProcessError)
    assert not _process_exists(blocking["pid"])
    assert not _process_exists(blocking["child_pid"])


def test_run_reuses_identical_private_request_after_missing_result(
    generator_runtime: GeneratorRuntime,
    tmp_path: Path,
) -> None:
    _write_environment(generator_runtime, "WIRTELPRIMPF_TEST_MODE=missing_result")
    client = WirtelprimpfGeneratorClient(generator_runtime.config)
    request = _story_request()
    job_dir = tmp_path / "job"

    with pytest.raises(GeneratorContractError, match="result"):
        client.run(request, job_dir)
    request_path = job_dir / "request.json"
    original_bytes = request_path.read_bytes()
    original_stat = request_path.stat()

    _write_environment(generator_runtime)
    result = client.run(request, job_dir)

    assert result.status == "succeeded"
    assert request_path.read_bytes() == original_bytes
    assert request_path.stat().st_ino == original_stat.st_ino
    assert request_path.stat().st_mtime_ns == original_stat.st_mtime_ns
    assert [record["phase"] for record in _records(generator_runtime)] == [
        "capabilities",
        "run",
        "capabilities",
        "run",
    ]


@pytest.mark.parametrize("unsafe_case", ["different", "invalid", "mode", "symlink"])
def test_run_rejects_unsafe_or_different_existing_request(
    generator_runtime: GeneratorRuntime,
    tmp_path: Path,
    unsafe_case: str,
) -> None:
    _write_environment(generator_runtime, "WIRTELPRIMPF_TEST_MODE=missing_result")
    client = WirtelprimpfGeneratorClient(generator_runtime.config)
    request = _story_request()
    job_dir = tmp_path / "job"
    with pytest.raises(GeneratorContractError, match="result"):
        client.run(request, job_dir)
    request_path = job_dir / "request.json"
    if unsafe_case == "different":
        changed = request.to_mapping()
        changed["request_id"] = "22222222-2222-4222-8222-222222222222"
        request_path.write_text(json.dumps(changed, sort_keys=True) + "\n", encoding="utf-8")
        request_path.chmod(0o600)
    elif unsafe_case == "invalid":
        request_path.write_text("{invalid", encoding="utf-8")
        request_path.chmod(0o600)
    elif unsafe_case == "mode":
        request_path.chmod(0o644)
    else:
        identical = tmp_path / "linked-request.json"
        identical.write_bytes(request_path.read_bytes())
        identical.chmod(0o600)
        request_path.unlink()
        request_path.symlink_to(identical)
    _write_environment(generator_runtime)

    with pytest.raises(GeneratorContractError, match="request"):
        client.run(request, job_dir)


def test_recover_reuses_strict_validation_and_rejects_outside_root(
    generator_runtime: GeneratorRuntime,
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"outside")
    job_dir = tmp_path / "job"
    job_dir.mkdir(mode=0o700)
    result_path = job_dir / "result.json"
    result_path.write_text(json.dumps(_artifact_result(outside).to_mapping()), encoding="utf-8")
    result_path.chmod(0o600)
    client = WirtelprimpfGeneratorClient(generator_runtime.config)

    with pytest.raises(GeneratorContractError, match="outside.*root"):
        client.recover(_story_request(), job_dir)

    assert [record["phase"] for record in _records(generator_runtime)] == ["capabilities"]


def test_recover_rejects_non_deliverable_result(
    generator_runtime: GeneratorRuntime,
    tmp_path: Path,
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir(mode=0o700)
    failed = replace(
        _artifact_result(generator_runtime.local_root / "missing.png"),
        status="failed_generation",
        artifacts=(),
    )
    result_path = job_dir / "result.json"
    result_path.write_text(json.dumps(failed.to_mapping()), encoding="utf-8")
    result_path.chmod(0o600)

    with pytest.raises(GeneratorContractError, match="deliverable"):
        WirtelprimpfGeneratorClient(generator_runtime.config).recover(_story_request(), job_dir)

    assert [record["phase"] for record in _records(generator_runtime)] == ["capabilities"]


@pytest.mark.parametrize(
    ("mode", "message"),
    [
        ("missing_result", "result"),
        ("wrong_request_id", "request_id"),
        ("unknown_schema", "schema_version"),
        ("wrong_operation", "operation"),
    ],
)
def test_client_rejects_invalid_generator_results(
    generator_runtime: GeneratorRuntime,
    tmp_path: Path,
    mode: str,
    message: str,
) -> None:
    _write_environment(generator_runtime, f"WIRTELPRIMPF_TEST_MODE={mode}")

    with pytest.raises(GeneratorContractError, match=message):
        WirtelprimpfGeneratorClient(generator_runtime.config).run(_story_request(), tmp_path / "job")


def test_client_rejects_secret_agent_cat_mismatch(
    generator_runtime: GeneratorRuntime,
    tmp_path: Path,
) -> None:
    with pytest.raises(GeneratorContractError, match="cat_identity"):
        WirtelprimpfGeneratorClient(generator_runtime.config).run(
            _secret_agent_request(),
            tmp_path / "job",
        )


def test_job_parent_symlink_is_rejected_before_generator_start(
    generator_runtime: GeneratorRuntime,
    tmp_path: Path,
) -> None:
    real_parent = tmp_path / "real-parent"
    real_parent.mkdir()
    linked_parent = tmp_path / "linked-parent"
    linked_parent.symlink_to(real_parent, target_is_directory=True)

    with pytest.raises(GeneratorContractError, match="symlink"):
        WirtelprimpfGeneratorClient(generator_runtime.config).run(
            _story_request(),
            linked_parent / "job",
        )

    assert not generator_runtime.log_path.exists()


@pytest.mark.parametrize("case", ["symlink", "outside", "repo_traversal"])
def test_artifact_symlink_or_outside_root_is_rejected(tmp_path: Path, case: str) -> None:
    local_root = tmp_path / "local"
    local_root.mkdir()
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    target = local_root / "target.png"
    target.write_bytes(b"image")
    artifact = target
    repo_path = None
    if case == "symlink":
        artifact = local_root / "link.png"
        artifact.symlink_to(target)
    elif case == "outside":
        artifact = tmp_path / "outside.png"
        artifact.write_bytes(b"image")
    else:
        repo_path = "../outside.png"
    result = _artifact_result(artifact, repo_path=repo_path)

    with pytest.raises(GeneratorContractError, match="artifact"):
        validate_generator_result(
            result,
            expected_request_id=REQUEST_ID,
            allowed_local_root=local_root,
            allowed_repo_root=repo_root,
        )


@pytest.mark.parametrize("mismatch", ["hash", "size"])
def test_artifact_hash_or_size_mismatch_is_rejected(tmp_path: Path, mismatch: str) -> None:
    local_root = tmp_path / "local"
    local_root.mkdir()
    artifact = local_root / "image.png"
    artifact.write_bytes(b"image")
    result = _artifact_result(artifact)
    original = result.artifacts[0]
    changed = replace(
        original,
        sha256="0" * 64 if mismatch == "hash" else original.sha256,
        bytes=original.bytes + 1 if mismatch == "size" else original.bytes,
    )
    result = replace(result, artifacts=(changed,))

    with pytest.raises(GeneratorContractError, match=mismatch):
        validate_generator_result(
            result,
            expected_request_id=REQUEST_ID,
            allowed_local_root=local_root,
            allowed_repo_root=tmp_path,
        )


def test_artifact_larger_than_80_mib_is_rejected_without_reading_it(tmp_path: Path) -> None:
    local_root = tmp_path / "local"
    local_root.mkdir()
    artifact = local_root / "oversized.png"
    with artifact.open("wb") as handle:
        handle.truncate(MAX_ARTIFACT_BYTES + 1)
    result = GeneratorResult(
        schema_version=1,
        request_id=REQUEST_ID,
        generator_version="1.0.0",
        status="succeeded",
        provider_request_started=True,
        generation_id="generation-fixture",
        operation="story",
        cat_identity=None,
        created_at_utc="2026-08-03T08:00:00+00:00",
        story_volume=1,
        story_title="Fixture",
        artifacts=(
            GeneratorArtifact(
                kind="image",
                local_path=str(artifact),
                repo_path=None,
                sha256="0" * 64,
                bytes=MAX_ARTIFACT_BYTES + 1,
            ),
        ),
        publication=GeneratorPublication(
            repository_updated=False,
            commit_sha="",
            push_status="not_requested",
        ),
        warnings=(),
    )

    with pytest.raises(GeneratorContractError, match="80 MiB"):
        validate_generator_result(
            result,
            expected_request_id=REQUEST_ID,
            allowed_local_root=local_root,
            allowed_repo_root=tmp_path,
        )


def test_artifact_kind_must_match_operation(tmp_path: Path) -> None:
    local_root = tmp_path / "local"
    local_root.mkdir()
    artifact = local_root / "story.md"
    artifact.write_text("story", encoding="utf-8")
    result = _artifact_result(artifact, kind="story", operation="secret_agent")

    with pytest.raises(GeneratorContractError, match="kind"):
        validate_generator_result(
            result,
            expected_request_id=REQUEST_ID,
            allowed_local_root=local_root,
            allowed_repo_root=tmp_path,
        )


def test_secret_agent_artifact_requires_dedicated_local_root(tmp_path: Path) -> None:
    local_root = tmp_path / "local"
    local_root.mkdir()
    artifact = local_root / "agent.png"
    artifact.write_bytes(b"private-agent-image")
    result = _artifact_result(artifact, operation="secret_agent")

    with pytest.raises(GeneratorContractError, match="dedicated secret-agent root"):
        validate_generator_result(
            result,
            expected_request_id=REQUEST_ID,
            allowed_local_root=local_root,
            allowed_repo_root=tmp_path,
        )


def test_private_secret_agent_request_rejects_repository_artifacts(tmp_path: Path) -> None:
    local_root = tmp_path / "local"
    secret_root = local_root / "secret-agents"
    secret_root.mkdir(parents=True)
    artifact = secret_root / "agent.png"
    artifact.write_bytes(b"private-agent-image")
    repo = tmp_path / "repo"
    repo_artifact = repo / "Wirtelprimpf" / "secret-agents" / "agent.png"
    repo_artifact.parent.mkdir(parents=True)
    repo_artifact.write_bytes(artifact.read_bytes())
    result = _artifact_result(
        artifact,
        operation="secret_agent",
        repo_path="Wirtelprimpf/secret-agents/agent.png",
    )
    request = replace(
        _secret_agent_request(),
        secret_agent_cat="morticia",
        publish=False,
    )
    capabilities = GeneratorCapabilities(
        contract_schema_versions=(1,),
        generator_version="1.0.0",
        operations=("story", "secret_agent"),
        cats=("morticia", "gomez"),
        metadata_schema_versions=(1,),
        modes=("classic", "story", "both"),
    )
    paths = _RuntimePaths(
        python=tmp_path / "python",
        script=tmp_path / "generator.py",
        env_file=tmp_path / ".env",
        source_repo=repo,
    )

    with pytest.raises(GeneratorContractError, match="private secret-agent"):
        WirtelprimpfGeneratorClient._validate_result(
            result,
            request=request,
            capabilities=capabilities,
            paths=paths,
            clean_env={
                "HOME": str(tmp_path),
                "WIRTELPRIMPF_LOCAL_OUTDIR": str(local_root),
                "WIRTELPRIMPF_REPO_PATH": str(repo),
            },
        )


def test_private_secret_agent_request_rejects_publication_commit(tmp_path: Path) -> None:
    local_root = tmp_path / "local"
    secret_root = local_root / "secret-agents"
    secret_root.mkdir(parents=True)
    artifact = secret_root / "agent.png"
    artifact.write_bytes(b"private-agent-image")
    result = _artifact_result(artifact, operation="secret_agent")
    result = replace(
        result,
        publication=replace(result.publication, commit_sha="a" * 40),
    )
    repo = tmp_path / "repo"
    repo.mkdir()
    request = replace(
        _secret_agent_request(),
        secret_agent_cat="morticia",
        publish=False,
    )
    capabilities = GeneratorCapabilities(
        contract_schema_versions=(1,),
        generator_version="1.0.0",
        operations=("story", "secret_agent"),
        cats=("morticia", "gomez"),
        metadata_schema_versions=(1,),
        modes=("classic", "story", "both"),
    )
    paths = _RuntimePaths(
        python=tmp_path / "python",
        script=tmp_path / "generator.py",
        env_file=tmp_path / ".env",
        source_repo=repo,
    )

    with pytest.raises(GeneratorContractError, match="private secret-agent"):
        WirtelprimpfGeneratorClient._validate_result(
            result,
            request=request,
            capabilities=capabilities,
            paths=paths,
            clean_env={
                "HOME": str(tmp_path),
                "WIRTELPRIMPF_LOCAL_OUTDIR": str(local_root),
                "WIRTELPRIMPF_REPO_PATH": str(paths.source_repo),
            },
        )


@pytest.mark.parametrize(
    "repo_path",
    [
        ".git/config",
        "README.md",
        "Wirtelprimpf//prompt.txt",
        "Wirtelprimpf\\prompt.txt",
        "Wirtelprimpf/./prompt.txt",
    ],
)
def test_repository_artifact_requires_portable_wirtelprimpf_path(
    tmp_path: Path,
    repo_path: str,
) -> None:
    local_root = tmp_path / "local"
    local_root.mkdir()
    image = local_root / "image.png"
    image.write_bytes(b"image")
    prompt = local_root / "prompt.txt"
    prompt.write_bytes(b"prompt")
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    repo_file = repo_root / repo_path
    repo_file.parent.mkdir(parents=True, exist_ok=True)
    repo_file.write_bytes(b"prompt")
    image_result = _artifact_result(image)
    prompt_artifact = GeneratorArtifact(
        kind="prompt",
        local_path=str(prompt),
        repo_path=repo_path,
        sha256=hashlib.sha256(b"prompt").hexdigest(),
        bytes=len(b"prompt"),
    )
    result = replace(image_result, artifacts=(*image_result.artifacts, prompt_artifact))

    with pytest.raises(GeneratorContractError, match="repository artifact"):
        validate_generator_result(
            result,
            expected_request_id=REQUEST_ID,
            allowed_local_root=local_root,
            allowed_repo_root=repo_root,
        )


def test_repository_artifact_accepts_portable_wirtelprimpf_path(tmp_path: Path) -> None:
    local_root = tmp_path / "local"
    local_root.mkdir()
    image = local_root / "image.png"
    image.write_bytes(b"image")
    prompt = local_root / "prompt.txt"
    prompt.write_bytes(b"prompt")
    repo_root = tmp_path / "repo"
    repo_prompt = repo_root / "Wirtelprimpf" / "prompt.txt"
    repo_prompt.parent.mkdir(parents=True)
    repo_prompt.write_bytes(b"prompt")
    image_result = _artifact_result(image)
    prompt_artifact = GeneratorArtifact(
        kind="prompt",
        local_path=str(prompt),
        repo_path="Wirtelprimpf/prompt.txt",
        sha256=hashlib.sha256(b"prompt").hexdigest(),
        bytes=len(b"prompt"),
    )
    result = replace(image_result, artifacts=(*image_result.artifacts, prompt_artifact))

    validated = validate_generator_result(
        result,
        expected_request_id=REQUEST_ID,
        allowed_local_root=local_root,
        allowed_repo_root=repo_root,
    )

    assert validated.artifacts[-1].repo_path == "Wirtelprimpf/prompt.txt"


def test_publish_pending_result_remains_deliverable(tmp_path: Path) -> None:
    local_root = tmp_path / "local"
    local_root.mkdir()
    artifact = local_root / "image.png"
    artifact.write_bytes(b"image")
    result = _artifact_result(artifact, status="succeeded_publish_pending")

    validated = validate_generator_result(
        result,
        expected_request_id=REQUEST_ID,
        allowed_local_root=local_root,
        allowed_repo_root=tmp_path,
    )

    assert validated.status == "succeeded_publish_pending"
    assert validated.is_deliverable is True


def test_client_accepts_strict_publish_pending_result_despite_nonzero_exit(
    generator_runtime: GeneratorRuntime,
    tmp_path: Path,
) -> None:
    _write_environment(generator_runtime, "WIRTELPRIMPF_TEST_MODE=publish_pending_exit_2")

    result = WirtelprimpfGeneratorClient(generator_runtime.config).run(
        _story_request(),
        tmp_path / "job",
    )

    assert result.status == "succeeded_publish_pending"
    assert result.is_deliverable is True


@pytest.mark.parametrize(
    ("mode", "error_type"),
    [
        ("succeeded_exit_2", GeneratorProcessError),
        ("missing_result_exit_2", GeneratorProcessError),
        ("invalid_pending_exit_2", GeneratorContractError),
    ],
)
def test_nonzero_exit_rejects_nonpending_missing_or_invalid_result(
    generator_runtime: GeneratorRuntime,
    tmp_path: Path,
    mode: str,
    error_type: type[GeneratorClientError],
) -> None:
    _write_environment(generator_runtime, f"WIRTELPRIMPF_TEST_MODE={mode}")

    with pytest.raises(error_type):
        WirtelprimpfGeneratorClient(generator_runtime.config).run(
            _story_request(),
            tmp_path / "job",
        )


def test_capabilities_report_schema_1_story_secret_agent_and_cats(
    generator_runtime: GeneratorRuntime,
) -> None:
    capabilities = WirtelprimpfGeneratorClient(generator_runtime.config).capabilities()

    assert capabilities.contract_schema_versions == (1,)
    assert capabilities.operations == ("story", "secret_agent")
    assert capabilities.cats == ("morticia", "gomez")


def test_capability_preflight_requires_schema_1_story_secret_agent_and_both_cats(
    generator_runtime: GeneratorRuntime,
    tmp_path: Path,
) -> None:
    _write_environment(generator_runtime, "WIRTELPRIMPF_TEST_MODE=bad_capabilities")

    with pytest.raises(GeneratorContractError, match="capabilit"):
        WirtelprimpfGeneratorClient(generator_runtime.config).run(_story_request(), tmp_path / "job")

    assert [record["phase"] for record in _records(generator_runtime)] == ["capabilities"]


def test_stdout_and_stderr_are_size_limited_and_secret_redacted(
    generator_runtime: GeneratorRuntime,
    tmp_path: Path,
) -> None:
    _write_environment(generator_runtime, "WIRTELPRIMPF_TEST_MODE=fail_loud")

    with pytest.raises(GeneratorProcessError) as raised:
        WirtelprimpfGeneratorClient(generator_runtime.config).run(_story_request(), tmp_path / "job")

    message = str(raised.value)
    assert SECRET not in message
    assert "plain-password" not in message
    assert "plain-bearer" not in message
    assert "url-password" not in message
    assert "plain-access-token" not in message
    assert "plain-query-token" not in message
    assert "<redacted>" in message
    assert len(message.encode("utf-8")) <= 8192
