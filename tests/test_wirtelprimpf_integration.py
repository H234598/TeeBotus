from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from TeeBotus.adapters.telegram_runtime import BotIdentity
from TeeBotus.features.wirtelprimpf import cli as cli_module
from TeeBotus.features.wirtelprimpf import feature as feature_module
from TeeBotus.features.wirtelprimpf.feature import (
    WirtelprimpfFeature,
    WirtelprimpfPrivacyGuard,
)
from TeeBotus.features.wirtelprimpf.models import (
    GeneratorCapabilities,
    GeneratorRequest,
    GeneratorResult,
    WirtelprimpfJob,
)
from TeeBotus.features.wirtelprimpf.config import WirtelprimpfConfig
from TeeBotus.features.wirtelprimpf.catalog import WirtelprimpfCatalog
from TeeBotus.features.wirtelprimpf.generator_client import (
    WirtelprimpfGeneratorClient,
)
from TeeBotus.features.wirtelprimpf.quota import StoryQuotaService
from TeeBotus.features.wirtelprimpf.state import (
    WirtelprimpfAccountStateStore,
    WirtelprimpfJobStore,
)
from TeeBotus.features.wirtelprimpf.worker import WirtelprimpfJobRunner
from TeeBotus.runtime.accounts import (
    AccountStore,
    StaticSecretProvider,
    telegram_identity_key,
)
from TeeBotus.runtime.config import AccountRunConfig
from TeeBotus.runtime import telegram_runner
from TeeBotus.runtime.telegram_runner import TelegramRuntimeBridge
from tests.test_wirtelprimpf_feature import _harness


FIXTURE_ROOT = Path(__file__).parent / "fixtures" / "wirtelprimpf"
CONTRACT_FIXTURE_SHA256 = {
    "contract-capabilities-v1.json": "2904b12ebd994095d8d530d208dbea5aa5fbec06aebf60483ce84c514f129632",
    "story-success-v1.json": "0cb91d91b4770f05d8e361dba0bbf76f36ed7f6b810895c4aa4737f226efc1dd",
    "secret-agent-success-v1.json": "bdef8c3f6a438b08fff7cbd13f05be4f52e885be4dc0a8a86383335b08cde1a6",
}
RUNBOOK_PATH = Path(__file__).parents[1] / "docs" / "wirtelprimpf-bot.md"
RELEASE_WEBP = b"RIFF\x0c\x00\x00\x00WEBPVP8 integration"


def _fixture_bytes(filename: str) -> bytes:
    return (FIXTURE_ROOT / filename).read_bytes()


def _fixture_mapping(filename: str) -> dict[str, object]:
    value = json.loads(_fixture_bytes(filename).decode("utf-8"))
    assert isinstance(value, dict)
    return value


def test_runbook_bootstrap_matches_runtime_path_contract() -> None:
    runbook = RUNBOOK_PATH.read_text(encoding="utf-8")

    assert "python3 -m venv --copies .venv" in runbook
    assert "instances/WirtelprimpfBot/data/accounts" in runbook
    assert "instances/WirtelprimpfBot/data/runtime/wirtelprimpf" in runbook
    assert "WIRTELPRIMPF_LOCAL_OUTDIR=/home/operator/.local/state/wirtelprimpf/output" in runbook
    assert "WIRTELPRIMPF_MEDIA_MODE=release" in runbook
    assert "WIRTELPRIMPF_REPO_PATH=/home/operator/.local/share/wirtelprimpf/archives/Wirtelprimpf-0001" in runbook
    assert "TEEBOTUS_WIRTELPRIMPF_PLATFORM_STATE_WIRTELPRIMPFBOT=" in runbook
    assert "TEEBOTUS_WIRTELPRIMPF_ARCHIVE_ROOT_WIRTELPRIMPFBOT=" in runbook
    assert 'install -m 600 /dev/null "$HOME/.config/teebotus/wirtelprimpf-generator.env"' not in runbook
    assert 'chmod 600 "$HOME/.config/teebotus/wirtelprimpf-generator.env"' in runbook


def _fixture_generator_runtime(
    tmp_path: Path,
) -> tuple[WirtelprimpfConfig, Path]:
    repository = tmp_path / "Wirtelprimpf-generator"
    subprocess.run(
        ["git", "init", "--quiet", str(repository)],
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    script = repository / "Sourcecode" / "wirtelprimpf_generator.py"
    script.parent.mkdir()
    (repository / "Wirtelprimpf").mkdir(mode=0o700)
    shutil.copyfile(FIXTURE_ROOT / "fake_generator.py", script)
    script.chmod(0o600)
    private_root = tmp_path / "private"
    private_root.mkdir(mode=0o700)
    home = private_root / "home"
    home.mkdir(mode=0o700)
    local_root = private_root / "artifacts"
    local_root.mkdir(mode=0o700)
    jobs_root = private_root / "jobs"
    jobs_root.mkdir(mode=0o700)
    archive_root = private_root / "archives"
    archive = archive_root / "Wirtelprimpf-0001"
    env_file = private_root / "generator.env"
    env_file.write_text(
        "\n".join(
            (
                "OPENAI_API_KEY=fixture-only",
                f"HOME={home}",
                f"WIRTELPRIMPF_LOCAL_OUTDIR={local_root}",
                f"WIRTELPRIMPF_CONTRACT_FIXTURE_ROOT={FIXTURE_ROOT}",
                f"WIRTELPRIMPF_REPO_PATH={archive}",
            )
        )
        + "\n",
        encoding="utf-8",
    )
    env_file.chmod(0o600)
    subprocess.run(
        ["git", "init", "--quiet", str(archive)],
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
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
    (archive / "media-manifest.json").write_text(
        json.dumps(
            {
                "archive_index": 1,
                "archive_repository": "Wirtelprimpf-0001",
                "media": [],
                "media_count": 0,
                "owner": "H234598",
                "schema_version": "1.0.0",
                "shards": [],
            }
        ),
        encoding="utf-8",
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(archive),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgSign=false",
            "add",
            ".",
        ],
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    subprocess.run(
        [
            "git",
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
        ],
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(archive),
            "update-ref",
            "refs/remotes/origin/main",
            "HEAD",
        ],
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    platform_state = private_root / "platform-state.json"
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
    return WirtelprimpfConfig(
        enabled=True,
        generator_python=Path(sys.executable).resolve(strict=True),
        generator_script=script,
        generator_env_file=env_file,
        repo_path=repository,
        platform_state_path=platform_state,
        archive_root=archive_root,
        generator_timeout_seconds=10,
    ), jobs_root


def _publish_release_fixture(config: WirtelprimpfConfig) -> None:
    archive = config.active_archive_path()
    media = archive / "Wirtelprimpf"
    media.mkdir(exist_ok=True)
    stem = "wirtelprimpf_2026-08-03_10-01-00-000001_story-01"
    part = f"{stem}.md"
    prompt = f"{stem}.txt"
    (media / part).write_text("## 2026-08-03 10:00:00\n\nFixture Story.\n", encoding="utf-8")
    (media / prompt).write_text("Fixture prompt\n", encoding="utf-8")
    (media / "Wirtelprimpf_Story_I.md").write_text(
        "# Fixture Story\n\n## 2026-08-03 10:00:00\n\nFixture Story.\n",
        encoding="utf-8",
    )
    fixture = _fixture_mapping("story-success-v1.json")
    artifacts = fixture["artifacts"]
    assert isinstance(artifacts, list)
    image = next(item for item in artifacts if isinstance(item, dict) and item.get("kind") == "image")
    original_sha = str(image["sha256"])
    tag = "archive-0001-media-0001"
    original_name = f"{stem}--original.png"
    variant_name = f"{stem}--variant.w640.webp"
    source_path = f"{stem}.png"
    record = {
        "asset_id": (
            f"archive-0001-{original_sha[:16]}-"
            f"{hashlib.sha256(source_path.encode()).hexdigest()[:8]}"
        ),
        "byte_size": int(image["bytes"]),
        "height": 1024,
        "kind": "story",
        "mime_type": "image/png",
        "original": {
            "asset_name": original_name,
            "url": f"https://github.com/H234598/Wirtelprimpf-0001/releases/download/{tag}/{original_name}",
        },
        "prompt_path": prompt,
        "release_tag": tag,
        "sha256": original_sha,
        "source_path": source_path,
        "story_part_path": part,
        "variants": [
            {
                "actual_height": 360,
                "actual_width": 640,
                "asset_name": variant_name,
                "byte_size": len(RELEASE_WEBP),
                "mime_type": "image/webp",
                "requested_width": 640,
                "sha256": hashlib.sha256(RELEASE_WEBP).hexdigest(),
                "url": f"https://github.com/H234598/Wirtelprimpf-0001/releases/download/{tag}/{variant_name}",
            }
        ],
        "width": 1536,
    }
    (archive / "media-manifest.json").write_text(
        json.dumps(
            {
                "archive_index": 1,
                "archive_repository": "Wirtelprimpf-0001",
                "media": [record],
                "media_count": 1,
                "owner": "H234598",
                "schema_version": "1.0.0",
                "shards": [
                    {
                        "asset_count": 2,
                        "index": 1,
                        "open": True,
                        "record_count": 1,
                        "tag": tag,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    subprocess.run(
        ["git", "-C", str(archive), "add", "."],
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    subprocess.run(
        [
            "git",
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
            "publish fixture",
        ],
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    subprocess.run(
        ["git", "-C", str(archive), "update-ref", "refs/remotes/origin/main", "HEAD"],
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


@pytest.mark.parametrize("filename", tuple(CONTRACT_FIXTURE_SHA256))
def test_generator_contract_fixtures_are_canonical_and_cross_repo_exact(
    filename: str,
) -> None:
    raw = _fixture_bytes(filename)
    value = _fixture_mapping(filename)

    assert hashlib.sha256(raw).hexdigest() == CONTRACT_FIXTURE_SHA256[filename]
    parsed = (
        GeneratorCapabilities.from_mapping(value)
        if filename == "contract-capabilities-v1.json"
        else GeneratorResult.from_mapping(value)
    )
    assert parsed.to_mapping() == value
    assert raw == (
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")


def test_capabilities_fixture_matches_supported_contract() -> None:
    value = _fixture_mapping("contract-capabilities-v1.json")

    capabilities = GeneratorCapabilities.from_mapping(value)

    assert capabilities.contract_schema_versions == (1,)
    assert capabilities.operations == ("story", "secret_agent")
    assert capabilities.cats == ("morticia", "gomez")
    assert capabilities.metadata_schema_versions == (1,)


@pytest.mark.parametrize(
    ("operation", "request_id", "secret_agent_cat"),
    [
        ("story", "11111111-1111-4111-8111-111111111111", None),
        ("secret_agent", "22222222-2222-4222-8222-222222222222", "morticia"),
    ],
)
def test_fixture_generator_crosses_real_subprocess_boundary(
    tmp_path: Path,
    operation: str,
    request_id: str,
    secret_agent_cat: str | None,
) -> None:
    config, jobs_root = _fixture_generator_runtime(tmp_path)
    request = GeneratorRequest.from_mapping(
        {
            "schema_version": 1,
            "request_id": request_id,
            "operation": operation,
            "secret_agent_cat": secret_agent_cat,
            "requested_at_utc": "2026-08-03T08:00:00+00:00",
            "publish": False,
        }
    )

    client = WirtelprimpfGeneratorClient(config)
    capabilities = client.capabilities()
    result = client.run(request, jobs_root / operation)

    assert capabilities.contract_schema_versions == (1,)
    assert result.request_id == request_id
    assert result.operation == operation
    assert result.cat_identity == secret_agent_cat
    assert result.is_deliverable is True
    for artifact in result.artifacts:
        data = Path(artifact.local_path).read_bytes()
        assert len(data) == artifact.bytes
        assert hashlib.sha256(data).hexdigest() == artifact.sha256


def test_story_fixture_runs_through_quota_job_store_worker_and_catalog(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 8, 3, 8, tzinfo=timezone.utc)
    config, jobs_root = _fixture_generator_runtime(tmp_path)
    _publish_release_fixture(config)
    account_store = AccountStore(
        tmp_path / "accounts",
        "WirtelprimpfBot",
        StaticSecretProvider(b"i" * 32),
    )
    account_id = account_store.resolve_or_create_account(telegram_identity_key(42))
    account_state = WirtelprimpfAccountStateStore(account_store)
    job_store = WirtelprimpfJobStore(
        tmp_path / "runtime",
        instance_name="WirtelprimpfBot",
        secret_provider=account_store.secret_provider,
    )
    quota = StoryQuotaService(
        account_state,
        max_count=1,
        window=timedelta(hours=1),
    )
    reservation = quota.reserve(
        account_id,
        idempotency_key="integration-story",
        now=now,
    )
    assert reservation.allowed is True
    request = GeneratorRequest.from_mapping(
        {
            "schema_version": 1,
            "request_id": "11111111-1111-4111-8111-111111111111",
            "operation": "story",
            "secret_agent_cat": None,
            "requested_at_utc": now.isoformat(),
            "publish": True,
        }
    )
    job = WirtelprimpfJob(
        job_id="integration-story",
        idempotency_key="integration-story",
        kind="generation",
        request=request,
        job_dir=str(jobs_root / "integration-story"),
        created_at_utc=now.isoformat(),
        payload={
            "account_id": account_id,
            "chat_id": "fixture-chat",
            "quota_reservation_id": reservation.reservation_id,
        },
    )
    admission = job_store.try_admit(
        job_id=job.job_id,
        idempotency_key=job.idempotency_key,
        capacity=1,
        kind=job.kind,
        payload=job.payload,
    )
    assert admission.status == "admitted"
    job_store.finalize_admission(job)
    delivered: list[GeneratorResult] = []
    catalog = WirtelprimpfCatalog(
        config.active_archive_path(),
        tmp_path / "catalog" / "catalog.sqlite3",
        asset_loader=lambda _url, _limit: (RELEASE_WEBP, "image/webp"),
    )

    runner = WirtelprimpfJobRunner(
        job_store=job_store,
        generator_client=WirtelprimpfGeneratorClient(config),
        slot=1,
        worker_id="integration-worker",
        catalog=catalog,  # type: ignore[arg-type]
        quota=quota,
        delivery_handler=lambda _job, result: delivered.append(result),
    )

    cycle = runner.run_once(now=now)

    assert cycle.status == "completed"
    assert job_store.get(job.job_id).status == "completed"
    assert len(delivered) == 1
    assert catalog.record_count() == 1
    record = catalog.random_normal_image(rng=__import__("random").Random(1))
    assert record is not None
    assert catalog.read_verified_image(record, max_bytes=len(RELEASE_WEBP)) == RELEASE_WEBP
    checkpoint = job_store.get(job.job_id).checkpoint
    assert checkpoint is not None
    assert checkpoint.data["catalog_manifest_confirmed"] is True
    reservations = account_state.read(account_id).story_quota["reservations"]
    assert isinstance(reservations, list)
    assert [item["status"] for item in reservations] == ["provider_started"]
    assert quota.reserve(
        account_id,
        idempotency_key="integration-story-second",
        now=now,
    ).allowed is False


def test_botfather_command_list_matches_active_feature(tmp_path: Path) -> None:
    commands = _harness(tmp_path).feature.telegram_commands()

    assert commands == (
        ("start", "Begrüßung und Einstieg"),
        ("menu", "Hauptmenü öffnen"),
        ("help", "Hilfe anzeigen"),
        ("bild", "Neues Storybild anfordern"),
        ("benachrichtigungen", "Tägliche Bilder verwalten"),
        ("story", "Gesamte Story ausgeben"),
        ("zufall", "Zufälliges Bild zeigen"),
        ("geheimagent", "Geheimagentenbild anfordern"),
        ("wirtelprimpf_daten_loeschen", "Meine Wirtelprimpf-Daten löschen"),
        ("repo", "Generatorcode zeigen"),
        ("webseite", "Webseite öffnen"),
        ("cancel", "Dialog abbrechen"),
    )


@pytest.mark.parametrize(
    ("instance_name", "enabled", "expected_type", "expected_config_reads", "expected_events"),
    (
        ("Demo", True, None, 0, ["poll"]),
        ("WirtelprimpfBot", False, WirtelprimpfPrivacyGuard, 1, ["poll"]),
        (
            "WirtelprimpfBot",
            True,
            WirtelprimpfFeature,
            1,
            ["catalog:rebuild", "worker:start", "poll", "worker:stop"],
        ),
    ),
)
def test_telegram_runtime_matrix_starts_only_enabled_target_feature(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    instance_name: str,
    enabled: bool,
    expected_type: type[object] | None,
    expected_config_reads: int,
    expected_events: list[str],
) -> None:
    instance_dir = tmp_path / instance_name
    instance_dir.mkdir(parents=True)
    (instance_dir / "Bot_Verhalten.md").write_text(f"# {instance_name}\n", encoding="utf-8")
    events: list[str] = []
    factory_contexts: list[object] = []
    config_reads: list[str] = []
    component_builds: list[str] = []
    config = WirtelprimpfConfig(
        enabled=enabled,
        repo_path=tmp_path / "Wirtelprimpf-generator",
        platform_state_path=tmp_path / "platform-state.json",
        archive_root=tmp_path / "archives",
    )

    def load_config(_cls: type[WirtelprimpfConfig], requested_instance: str, _env: object) -> WirtelprimpfConfig:
        config_reads.append(requested_instance)
        return config

    class Catalog:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            component_builds.append("catalog")

        def rebuild(self) -> object:
            events.append("catalog:rebuild")
            return object()

    class Runner:
        def __init__(self, **_kwargs: object) -> None:
            component_builds.append("worker")

        def start(self) -> None:
            events.append("worker:start")

        def stop(self) -> None:
            events.append("worker:stop")

    real_factory = feature_module.build_wirtelprimpf_feature

    def factory_spy(context: object) -> object | None:
        factory_contexts.append(context)
        return real_factory(context)  # type: ignore[arg-type]

    monkeypatch.setattr(feature_module.WirtelprimpfConfig, "from_env", classmethod(load_config))
    archive_path = tmp_path / "archives" / "Wirtelprimpf-0001"
    monkeypatch.setattr(
        feature_module.WirtelprimpfConfig,
        "validate_runtime_paths",
        lambda _self: archive_path,
    )
    monkeypatch.setattr(
        feature_module.WirtelprimpfConfig,
        "active_archive_path",
        lambda _self: (_ for _ in ()).throw(
            AssertionError("runtime must reuse the archive path returned by validation")
        ),
    )
    monkeypatch.setattr(feature_module, "WirtelprimpfCatalog", Catalog)
    monkeypatch.setattr(feature_module, "WirtelprimpfGeneratorClient", lambda _config: object())
    monkeypatch.setattr(feature_module, "WirtelprimpfJobRunner", Runner)
    monkeypatch.setattr(telegram_runner, "build_wirtelprimpf_feature", factory_spy)
    monkeypatch.setattr(telegram_runner.BibliothekarService, "from_instructions", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(telegram_runner, "build_runtime_text_llm_client", lambda **_kwargs: None)
    monkeypatch.setattr(telegram_runner, "build_runtime_structured_decision_runner", lambda **_kwargs: None)
    monkeypatch.setattr(telegram_runner.telegram_runtime, "run_polling", lambda *_args, **_kwargs: events.append("poll"))

    bridge = TelegramRuntimeBridge(
        run_config=AccountRunConfig(
            instance_name=instance_name,
            channel="telegram",
            slot=1,
            label="telegram:1",
            telegram_token="telegram-token",
            openai_api_key="",
        ),
        api=object(),
        instances_dir=tmp_path,
        secret_provider=StaticSecretProvider(b"m" * 32),
        bot_identity=BotIdentity(id=42, first_name="Runtime", username="runtime_bot"),
    )

    bridge.run_polling()

    assert len(factory_contexts) == 1
    assert config_reads == ["WirtelprimpfBot"] * expected_config_reads
    assert events == expected_events
    if expected_type is None:
        assert bridge.runtime_features == ()
        assert component_builds == []
    else:
        assert len(bridge.runtime_features) == 1
        assert isinstance(bridge.runtime_features[0], expected_type)
        assert component_builds == (["catalog", "worker"] if enabled else [])


def test_fake_deployment_doctor_is_offline_and_redacted(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config, _jobs_root = _fixture_generator_runtime(tmp_path)
    account_store = AccountStore(
        tmp_path / "doctor-accounts",
        "WirtelprimpfBot",
        StaticSecretProvider(b"d" * 32),
    )
    job_store = WirtelprimpfJobStore(
        tmp_path / "doctor-runtime",
        instance_name="WirtelprimpfBot",
        secret_provider=account_store.secret_provider,
    )

    class Catalog:
        def record_count(self) -> int:
            return 0

    runtime = cli_module._CliRuntime(
        instance_dir=tmp_path / "WirtelprimpfBot",
        config=config,
        account_store=account_store,
        job_store=job_store,
        jobs=(),
        catalog=Catalog(),  # type: ignore[arg-type]
        generator_client=WirtelprimpfGeneratorClient(config),
    )

    exit_code = cli_module.main(
        [
            "doctor",
            "--instance",
            "WirtelprimpfBot",
            "--json",
        ],
        runtime_loader=lambda _instances, _instance: runtime,
    )

    output = capsys.readouterr().out
    payload = json.loads(output)
    assert exit_code == 0
    assert payload["status"] == "healthy"
    assert payload["contract_schema"] == "1"
    assert payload["generator_status"] == "ready"
    assert "fixture-only" not in output
    assert str(tmp_path) not in output


def test_fresh_fixture_deployment_loads_real_cli_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config, _jobs_root = _fixture_generator_runtime(tmp_path)
    assert config.generator_python is not None
    assert config.generator_script is not None
    assert config.generator_env_file is not None
    assert config.repo_path is not None
    instance_dir = tmp_path / "instances" / "WirtelprimpfBot"
    for relative in (
        Path("data/accounts"),
        Path("data/runtime/wirtelprimpf"),
    ):
        path = instance_dir / relative
        path.mkdir(mode=0o700, parents=True)
    monkeypatch.setattr(
        cli_module,
        "runtime_secret_provider",
        lambda: StaticSecretProvider(b"f" * 32),
    )
    environment = {
        "TEEBOTUS_WIRTELPRIMPF_ENABLED_WIRTELPRIMPFBOT": "true",
        "TEEBOTUS_WIRTELPRIMPF_GENERATOR_PYTHON_WIRTELPRIMPFBOT": str(
            config.generator_python
        ),
        "TEEBOTUS_WIRTELPRIMPF_GENERATOR_SCRIPT_WIRTELPRIMPFBOT": str(
            config.generator_script
        ),
        "TEEBOTUS_WIRTELPRIMPF_GENERATOR_ENV_FILE_WIRTELPRIMPFBOT": str(
            config.generator_env_file
        ),
        "TEEBOTUS_WIRTELPRIMPF_REPO_PATH_WIRTELPRIMPFBOT": str(config.repo_path),
        "TEEBOTUS_WIRTELPRIMPF_PLATFORM_STATE_WIRTELPRIMPFBOT": str(
            config.platform_state_path
        ),
        "TEEBOTUS_WIRTELPRIMPF_ARCHIVE_ROOT_WIRTELPRIMPFBOT": str(
            config.archive_root
        ),
    }
    for name, value in environment.items():
        monkeypatch.setenv(name, value)

    common = [
        "--instances-dir",
        str(tmp_path / "instances"),
        "--instance",
        "WirtelprimpfBot",
        "--json",
    ]
    doctor_exit = cli_module.main(["doctor", *common])
    doctor = json.loads(capsys.readouterr().out)
    catalog_exit = cli_module.main(["catalog-rebuild", *common, "--dry-run"])
    catalog = json.loads(capsys.readouterr().out)

    assert doctor_exit == 0
    assert doctor["status"] == "healthy"
    assert doctor["generator_status"] == "ready"
    assert catalog_exit == 0
    assert catalog == {
        "command": "catalog-rebuild",
        "indexed": 0,
        "invalid": 0,
        "skipped": 0,
        "status": "dry_run",
    }
