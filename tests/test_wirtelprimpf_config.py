from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from TeeBotus.features.wirtelprimpf.config import (
    GENERATOR_REPO_URL,
    HUB_URL,
    WIRTELPRIMPF_INSTANCE_NAME,
    WirtelprimpfConfig,
)
from TeeBotus.features.wirtelprimpf.copy import (
    EXPIRED_SELECTION_TEXT,
    HELP_TEXT,
    SECRET_BUSY_TEXT,
    START_TEXT,
    WEBSITE_MISSING_TEXT,
)
from TeeBotus.instructions import load_instructions


PREFIX = "TEEBOTUS_WIRTELPRIMPF_"
SUFFIX = "_WIRTELPRIMPFBOT"


def _key(name: str) -> str:
    return f"{PREFIX}{name}{SUFFIX}"


def _enabled_env(**values: str) -> dict[str, str]:
    return {
        _key("ENABLED"): "true",
        **{_key(name): value for name, value in values.items()},
    }


def _run_git(*args: str, cwd: Path | None = None) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=10,
    )


def _write_repo_runtime_files(repo: Path) -> dict[str, Path]:
    repo.mkdir(parents=True, exist_ok=True)
    generator_python = repo / "runtime" / "bin" / "python"
    generator_python.parent.mkdir(parents=True)
    generator_python.write_text("#!/bin/sh\n", encoding="utf-8")
    generator_python.chmod(0o700)
    generator_script = repo / "Sourcecode" / "wirtelprimpf_generator.py"
    generator_script.parent.mkdir()
    generator_script.write_text("# fixture\n", encoding="utf-8")
    generator_script.chmod(0o600)
    return {
        "repo": repo,
        "generator_python": generator_python,
        "generator_script": generator_script,
    }


@pytest.fixture
def valid_runtime(tmp_path: Path) -> tuple[dict[str, str], dict[str, Path]]:
    repo = tmp_path / "Wirtelprimpf-generator"
    _run_git("init", "--quiet", str(repo))
    paths = _write_repo_runtime_files(repo)
    generator_env_file = tmp_path / "private" / "generator.env"
    generator_env_file.parent.mkdir()
    generator_env_file.write_text("OPENAI_API_KEY=fixture\n", encoding="utf-8")
    generator_env_file.chmod(0o600)
    archive_root = tmp_path / "archives"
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
    platform_state = tmp_path / "state" / "platform-state.json"
    platform_state.parent.mkdir()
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
    env = {
        _key("ENABLED"): "true",
        _key("GENERATOR_PYTHON"): str(paths["generator_python"]),
        _key("GENERATOR_SCRIPT"): str(paths["generator_script"]),
        _key("GENERATOR_ENV_FILE"): str(generator_env_file),
        _key("REPO_PATH"): str(repo),
        _key("PLATFORM_STATE"): str(platform_state),
        _key("ARCHIVE_ROOT"): str(archive_root),
        _key("REPO_URL"): GENERATOR_REPO_URL,
        _key("WEBSITE_URL"): HUB_URL,
    }
    return env, {
        **paths,
        "generator_env_file": generator_env_file,
        "platform_state": platform_state,
        "archive_root": archive_root,
        "archive": archive,
    }


def test_config_is_disabled_by_default() -> None:
    config = WirtelprimpfConfig.from_env(WIRTELPRIMPF_INSTANCE_NAME, {})

    assert config.enabled is False
    assert config.generator_python is None
    assert config.generator_script is None
    assert config.generator_env_file is None
    assert config.repo_path is None
    assert config.platform_state_path is None
    assert config.archive_root is None
    assert config.repo_url == GENERATOR_REPO_URL
    assert config.website_url == HUB_URL
    assert config.timezone == "Europe/Berlin"
    assert config.max_per_hour == 6
    assert config.rate_window_seconds == 3600
    assert config.secret_agent_max_per_day == 1
    assert config.generator_concurrency == 1
    assert config.queue_capacity == 12
    assert config.generator_timeout_seconds == 1200
    assert config.worker_lease_seconds == 1800
    assert config.digest_catchup_hours == 36
    assert config.petting_probability == 0.05
    assert config.petting_cooldown_days == 7
    assert config.delete_after_seconds == 60
    assert config.delete_max_age_seconds == 172800
    assert config.max_photo_bytes == 9_500_000
    assert config.max_export_bytes == 45_000_000


def test_disabled_config_does_not_require_runtime_paths() -> None:
    WirtelprimpfConfig.from_env(WIRTELPRIMPF_INSTANCE_NAME, {}).validate_runtime_paths()


def test_disabled_config_ignores_stale_invalid_feature_values() -> None:
    config = WirtelprimpfConfig.from_env(
        WIRTELPRIMPF_INSTANCE_NAME,
        {
            _key("ENABLED"): "false",
            _key("REPO_URL"): "http://unsafe.invalid/legacy",
            _key("TIMEZONE"): "Mars/Olympus_Mons",
            _key("MAX_PER_HOUR"): "999",
        },
    )

    assert config == WirtelprimpfConfig()


def test_config_rejects_feature_on_wrong_instance(valid_runtime: tuple[dict[str, str], dict[str, Path]]) -> None:
    env, _paths = valid_runtime

    with pytest.raises(ValueError, match="only supported for WirtelprimpfBot"):
        WirtelprimpfConfig.from_env("Depressionsbot", env)


def test_config_accepts_valid_generator_runtime_in_real_git_main_worktree(
    valid_runtime: tuple[dict[str, str], dict[str, Path]],
) -> None:
    env, paths = valid_runtime

    config = WirtelprimpfConfig.from_env(WIRTELPRIMPF_INSTANCE_NAME, env)

    assert config.enabled is True
    assert config.repo_path == paths["repo"]
    assert config.platform_state_path == paths["platform_state"]
    assert config.archive_root == paths["archive_root"]
    assert config.active_archive_path() == paths["archive"]
    assert config.generator_script == paths["generator_script"]
    assert config.repo_url == GENERATOR_REPO_URL
    assert config.validate_runtime_paths() == paths["archive"]


def test_enabled_config_reports_missing_runtime_paths() -> None:
    config = WirtelprimpfConfig.from_env(
        WIRTELPRIMPF_INSTANCE_NAME,
        {_key("ENABLED"): "true"},
    )

    with pytest.raises(ValueError, match="GENERATOR_PYTHON"):
        config.validate_runtime_paths()


@pytest.mark.parametrize("value", ["maybe", "2", "enabled", ""])
def test_config_rejects_invalid_enabled_boolean(value: str) -> None:
    with pytest.raises(ValueError, match="ENABLED"):
        WirtelprimpfConfig.from_env(WIRTELPRIMPF_INSTANCE_NAME, {_key("ENABLED"): value})


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("MAX_PER_HOUR", "0"),
        ("MAX_PER_HOUR", "25"),
        ("RATE_WINDOW_SECONDS", "59"),
        ("RATE_WINDOW_SECONDS", "86401"),
        ("SECRET_AGENT_MAX_PER_DAY", "0"),
        ("SECRET_AGENT_MAX_PER_DAY", "2"),
        ("SECRET_AGENT_MAX_PER_DAY", "11"),
        ("GENERATOR_CONCURRENCY", "0"),
        ("GENERATOR_CONCURRENCY", "2"),
        ("QUEUE_CAPACITY", "0"),
        ("QUEUE_CAPACITY", "101"),
        ("GENERATOR_TIMEOUT_SECONDS", "59"),
        ("GENERATOR_TIMEOUT_SECONDS", "3601"),
        ("WORKER_LEASE_SECONDS", "0"),
        ("DIGEST_CATCHUP_HOURS", "0"),
        ("DIGEST_CATCHUP_HOURS", "169"),
        ("PETTING_PROBABILITY", "-0.01"),
        ("PETTING_PROBABILITY", "1.01"),
        ("PETTING_PROBABILITY", "nan"),
        ("PETTING_COOLDOWN_DAYS", "0"),
        ("PETTING_COOLDOWN_DAYS", "366"),
        ("DELETE_AFTER_SECONDS", "59"),
        ("DELETE_AFTER_SECONDS", "61"),
        ("DELETE_AFTER_SECONDS", "601"),
        ("DELETE_MAX_AGE_SECONDS", "59"),
        ("DELETE_MAX_AGE_SECONDS", "172801"),
        ("MAX_PHOTO_BYTES", "99999"),
        ("MAX_PHOTO_BYTES", "10000001"),
        ("MAX_EXPORT_BYTES", "999999"),
        ("MAX_EXPORT_BYTES", "50000001"),
    ],
)
def test_config_rejects_values_outside_documented_ranges(name: str, value: str) -> None:
    with pytest.raises(ValueError, match=name):
        WirtelprimpfConfig.from_env(
            WIRTELPRIMPF_INSTANCE_NAME,
            {_key("ENABLED"): "true", _key(name): value},
        )


def test_worker_lease_must_exceed_timeout_plus_sixty_seconds() -> None:
    env = {
        _key("ENABLED"): "true",
        _key("GENERATOR_TIMEOUT_SECONDS"): "1200",
        _key("WORKER_LEASE_SECONDS"): "1260",
    }

    with pytest.raises(ValueError, match="WORKER_LEASE_SECONDS"):
        WirtelprimpfConfig.from_env(WIRTELPRIMPF_INSTANCE_NAME, env)


@pytest.mark.parametrize(
    "value",
    [
        "http://github.com/H234598/Wirtelprimpf-generator",
        "https://user:secret@github.com/H234598/Wirtelprimpf-generator",
        "https://github.com/H234598/Katzenbilder",
        "https://github.com/H234598/Wirtelprimpf-generator%0Aevil",
    ],
)
def test_config_rejects_noncanonical_generator_repo_url(value: str) -> None:
    with pytest.raises(ValueError, match="REPO_URL"):
        WirtelprimpfConfig.from_env(WIRTELPRIMPF_INSTANCE_NAME, _enabled_env(REPO_URL=value))


@pytest.mark.parametrize(
    "value",
    [
        "http://wirtelprimpf.telacore.org/",
        "https://user:secret@wirtelprimpf.telacore.org/",
        "https://wirtelprimpf.telacore.org/\nredirect",
        "https://wirtelprimpf.telacore.org/%0Dadmin",
    ],
)
def test_config_rejects_unsafe_website_url(value: str) -> None:
    with pytest.raises(ValueError, match="WEBSITE_URL"):
        WirtelprimpfConfig.from_env(WIRTELPRIMPF_INSTANCE_NAME, _enabled_env(WEBSITE_URL=value))


def test_config_allows_operator_to_hide_website_button() -> None:
    config = WirtelprimpfConfig.from_env(
        WIRTELPRIMPF_INSTANCE_NAME,
        _enabled_env(WEBSITE_URL=""),
    )

    assert config.website_url is None


def test_config_accepts_https_website_without_credentials() -> None:
    website_url = "https://example.org:8443/wirtel/index.html?lang=de#story"

    config = WirtelprimpfConfig.from_env(
        WIRTELPRIMPF_INSTANCE_NAME,
        _enabled_env(WEBSITE_URL=website_url),
    )

    assert config.website_url == website_url


def test_config_rejects_unknown_timezone() -> None:
    with pytest.raises(ValueError, match="TIMEZONE"):
        WirtelprimpfConfig.from_env(
            WIRTELPRIMPF_INSTANCE_NAME,
            _enabled_env(TIMEZONE="Mars/Olympus_Mons"),
        )


@pytest.mark.parametrize(
    "field_name",
    [
        "generator_python",
        "generator_script",
        "generator_env_file",
        "repo_path",
        "platform_state_path",
        "archive_root",
    ],
)
def test_runtime_paths_must_be_absolute(
    valid_runtime: tuple[dict[str, str], dict[str, Path]],
    field_name: str,
) -> None:
    env, _paths = valid_runtime
    config = WirtelprimpfConfig.from_env(WIRTELPRIMPF_INSTANCE_NAME, env)

    with pytest.raises(ValueError, match="absolute"):
        replace(config, **{field_name: Path("relative/path")}).validate_runtime_paths()


def test_generator_python_must_be_regular_executable_and_secure(
    valid_runtime: tuple[dict[str, str], dict[str, Path]],
) -> None:
    env, paths = valid_runtime
    config = WirtelprimpfConfig.from_env(WIRTELPRIMPF_INSTANCE_NAME, env)
    paths["generator_python"].chmod(0o600)

    with pytest.raises(ValueError, match="executable"):
        config.validate_runtime_paths()

    paths["generator_python"].chmod(0o722)
    with pytest.raises(ValueError, match="permissions"):
        config.validate_runtime_paths()


def test_generator_files_and_repo_reject_symlinks(
    valid_runtime: tuple[dict[str, str], dict[str, Path]],
    tmp_path: Path,
) -> None:
    env, paths = valid_runtime
    config = WirtelprimpfConfig.from_env(WIRTELPRIMPF_INSTANCE_NAME, env)
    python_link = tmp_path / "python-link"
    python_link.symlink_to(paths["generator_python"])

    with pytest.raises(ValueError, match="symlink"):
        replace(config, generator_python=python_link).validate_runtime_paths()

    script_link = paths["repo"] / "Sourcecode" / "generator-link.py"
    script_link.symlink_to(paths["generator_script"])
    with pytest.raises(ValueError, match="symlink"):
        replace(config, generator_script=script_link).validate_runtime_paths()

    env_link = tmp_path / "env-link"
    env_link.symlink_to(paths["generator_env_file"])
    with pytest.raises(ValueError, match="symlink"):
        replace(config, generator_env_file=env_link).validate_runtime_paths()


def test_repo_rejects_symlinked_parent(valid_runtime: tuple[dict[str, str], dict[str, Path]], tmp_path: Path) -> None:
    env, paths = valid_runtime
    config = WirtelprimpfConfig.from_env(WIRTELPRIMPF_INSTANCE_NAME, env)
    linked_parent = tmp_path / "linked-parent"
    linked_parent.symlink_to(paths["repo"].parent, target_is_directory=True)
    linked_repo = linked_parent / paths["repo"].name

    with pytest.raises(ValueError, match="symlink"):
        replace(
            config,
            repo_path=linked_repo,
            generator_python=linked_repo / paths["generator_python"].relative_to(paths["repo"]),
            generator_script=linked_repo / paths["generator_script"].relative_to(paths["repo"]),
        ).validate_runtime_paths()


def test_file_paths_reject_symlinked_parent_components(
    valid_runtime: tuple[dict[str, str], dict[str, Path]],
    tmp_path: Path,
) -> None:
    env, paths = valid_runtime
    config = WirtelprimpfConfig.from_env(WIRTELPRIMPF_INSTANCE_NAME, env)

    python_parent_link = tmp_path / "python-parent-link"
    python_parent_link.symlink_to(paths["generator_python"].parent, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        replace(
            config,
            generator_python=python_parent_link / paths["generator_python"].name,
        ).validate_runtime_paths()

    source_link = paths["repo"] / "linked-source"
    source_link.symlink_to(paths["generator_script"].parent, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        replace(
            config,
            generator_script=source_link / paths["generator_script"].name,
        ).validate_runtime_paths()

    env_parent_link = tmp_path / "env-parent-link"
    env_parent_link.symlink_to(paths["generator_env_file"].parent, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        replace(
            config,
            generator_env_file=env_parent_link / paths["generator_env_file"].name,
        ).validate_runtime_paths()


def test_generator_script_and_repo_reject_group_or_world_write(
    valid_runtime: tuple[dict[str, str], dict[str, Path]],
) -> None:
    env, paths = valid_runtime
    config = WirtelprimpfConfig.from_env(WIRTELPRIMPF_INSTANCE_NAME, env)

    paths["generator_script"].chmod(0o620)
    with pytest.raises(ValueError, match="permissions"):
        config.validate_runtime_paths()

    paths["generator_script"].chmod(0o600)
    paths["repo"].chmod(0o777)
    with pytest.raises(ValueError, match="permissions"):
        config.validate_runtime_paths()


def test_generator_env_file_requires_private_permissions(
    valid_runtime: tuple[dict[str, str], dict[str, Path]],
) -> None:
    env, paths = valid_runtime
    config = WirtelprimpfConfig.from_env(WIRTELPRIMPF_INSTANCE_NAME, env)
    paths["generator_env_file"].chmod(0o640)

    with pytest.raises(ValueError, match="0600"):
        config.validate_runtime_paths()


def test_generator_script_must_be_inside_generator_repo(
    valid_runtime: tuple[dict[str, str], dict[str, Path]],
    tmp_path: Path,
) -> None:
    env, _paths = valid_runtime
    config = WirtelprimpfConfig.from_env(WIRTELPRIMPF_INSTANCE_NAME, env)
    outside = tmp_path / "outside.py"
    outside.write_text("# outside\n", encoding="utf-8")
    outside.chmod(0o600)

    with pytest.raises(ValueError, match="inside.*Wirtelprimpf-generator"):
        replace(config, generator_script=outside).validate_runtime_paths()


def test_repo_path_must_be_generator_git_worktree(
    valid_runtime: tuple[dict[str, str], dict[str, Path]],
    tmp_path: Path,
) -> None:
    env, _paths = valid_runtime
    config = WirtelprimpfConfig.from_env(WIRTELPRIMPF_INSTANCE_NAME, env)
    repo = tmp_path / "not-a-repository" / "Wirtelprimpf-generator"
    paths = _write_repo_runtime_files(repo)

    with pytest.raises(ValueError, match="Git worktree"):
        replace(
            config,
            repo_path=repo,
            generator_python=paths["generator_python"],
            generator_script=paths["generator_script"],
        ).validate_runtime_paths()


def test_repo_path_rejects_fake_git_directory(
    valid_runtime: tuple[dict[str, str], dict[str, Path]],
    tmp_path: Path,
) -> None:
    env, _paths = valid_runtime
    config = WirtelprimpfConfig.from_env(WIRTELPRIMPF_INSTANCE_NAME, env)
    repo = tmp_path / "fake-directory" / "Wirtelprimpf-generator"
    paths = _write_repo_runtime_files(repo)
    (repo / ".git").mkdir()

    with pytest.raises(ValueError, match="Git worktree"):
        replace(
            config,
            repo_path=repo,
            generator_python=paths["generator_python"],
            generator_script=paths["generator_script"],
        ).validate_runtime_paths()


def test_repo_path_rejects_fake_git_file(
    valid_runtime: tuple[dict[str, str], dict[str, Path]],
    tmp_path: Path,
) -> None:
    env, _paths = valid_runtime
    config = WirtelprimpfConfig.from_env(WIRTELPRIMPF_INSTANCE_NAME, env)
    repo = tmp_path / "fake-file" / "Wirtelprimpf-generator"
    paths = _write_repo_runtime_files(repo)
    (repo / ".git").write_text("gitdir: /safe/fixture/path\n", encoding="utf-8")

    with pytest.raises(ValueError, match="Git worktree"):
        replace(
            config,
            repo_path=repo,
            generator_python=paths["generator_python"],
            generator_script=paths["generator_script"],
        ).validate_runtime_paths()


def test_repo_path_rejects_git_environment_overrides(
    valid_runtime: tuple[dict[str, str], dict[str, Path]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, _paths = valid_runtime
    config = WirtelprimpfConfig.from_env(WIRTELPRIMPF_INSTANCE_NAME, env)
    foreign_repo = tmp_path / "foreign-metadata"
    _run_git("init", "--quiet", str(foreign_repo))
    repo = tmp_path / "git-env-override" / "Wirtelprimpf-generator"
    paths = _write_repo_runtime_files(repo)
    monkeypatch.setenv("GIT_DIR", str(foreign_repo / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(repo))

    with pytest.raises(ValueError, match="Git worktree"):
        replace(
            config,
            repo_path=repo,
            generator_python=paths["generator_python"],
            generator_script=paths["generator_script"],
        ).validate_runtime_paths()


def test_repo_path_does_not_execute_git_from_untrusted_path(
    valid_runtime: tuple[dict[str, str], dict[str, Path]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, _paths = valid_runtime
    config = WirtelprimpfConfig.from_env(WIRTELPRIMPF_INSTANCE_NAME, env)
    repo = tmp_path / "path-override" / "Wirtelprimpf-generator"
    paths = _write_repo_runtime_files(repo)
    fake_bin = tmp_path / "untrusted-bin"
    fake_bin.mkdir()
    fake_git = fake_bin / "git"
    fake_git.write_text(f"#!/usr/bin/python3\nprint({str(repo)!r})\n", encoding="utf-8")
    fake_git.chmod(0o700)
    monkeypatch.setenv("PATH", str(fake_bin))

    with pytest.raises(ValueError, match="Git worktree"):
        replace(
            config,
            repo_path=repo,
            generator_python=paths["generator_python"],
            generator_script=paths["generator_script"],
        ).validate_runtime_paths()


def test_repo_path_rejects_legacy_katzenbilder_checkout(
    valid_runtime: tuple[dict[str, str], dict[str, Path]],
    tmp_path: Path,
) -> None:
    env, paths = valid_runtime
    config = WirtelprimpfConfig.from_env(WIRTELPRIMPF_INSTANCE_NAME, env)
    legacy_repo = tmp_path / "Katzenbilder"
    legacy_repo.mkdir()
    (legacy_repo / ".git").mkdir()

    with pytest.raises(ValueError, match="Wirtelprimpf-generator"):
        replace(config, repo_path=legacy_repo).validate_runtime_paths()


def test_active_archive_manifest_must_match_platform_state(
    valid_runtime: tuple[dict[str, str], dict[str, Path]],
) -> None:
    env, paths = valid_runtime
    config = WirtelprimpfConfig.from_env(WIRTELPRIMPF_INSTANCE_NAME, env)
    manifest = paths["archive"] / "archive-manifest.json"
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    payload["archive_index"] = 2
    manifest.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ValueError, match="archive manifest"):
        config.validate_runtime_paths()


def test_active_archive_rejects_unexpected_platform_state_fields(
    valid_runtime: tuple[dict[str, str], dict[str, Path]],
) -> None:
    env, paths = valid_runtime
    config = WirtelprimpfConfig.from_env(WIRTELPRIMPF_INSTANCE_NAME, env)
    payload = json.loads(paths["platform_state"].read_text(encoding="utf-8"))
    payload["archive_path"] = "/tmp/untrusted"
    paths["platform_state"].write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ValueError, match="platform state"):
        config.validate_runtime_paths()


def test_active_archive_accepts_valid_pending_rotation(
    valid_runtime: tuple[dict[str, str], dict[str, Path]],
) -> None:
    env, paths = valid_runtime
    config = WirtelprimpfConfig.from_env(WIRTELPRIMPF_INSTANCE_NAME, env)
    paths["platform_state"].write_text(
        json.dumps(
            {
                "active_archive_index": 1,
                "completed_volumes": 50,
                "current_volume": 51,
                "rotation": {
                    "manifest_sha256": None,
                    "phase": "ARCHIVE_FINALIZED",
                    "remote_id": None,
                    "source_archive_index": 1,
                    "source_repository": "Wirtelprimpf-0001",
                    "source_revision": None,
                    "target_archive_index": 2,
                    "target_branch": "main",
                    "target_domain": "wirtelprimpf-0002.telacore.org",
                    "target_repository": "Wirtelprimpf-0002",
                    "target_revision": None,
                    "transaction_id": "rotation-fixture",
                    "triggering_volume": 50,
                },
                "schema_version": "1.0.0",
            }
        ),
        encoding="utf-8",
    )

    assert config.active_archive_path() == paths["archive"]


def test_repo_accepts_real_git_linked_worktree(
    valid_runtime: tuple[dict[str, str], dict[str, Path]],
    tmp_path: Path,
) -> None:
    env, paths = valid_runtime
    config = WirtelprimpfConfig.from_env(WIRTELPRIMPF_INSTANCE_NAME, env)
    _run_git(
        "-C",
        str(paths["repo"]),
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "commit.gpgSign=false",
        "commit",
        "--quiet",
        "--allow-empty",
        "-m",
        "fixture",
    )
    linked_repo = tmp_path / "linked" / "Wirtelprimpf-generator"
    linked_repo.parent.mkdir()
    _run_git("-C", str(paths["repo"]), "worktree", "add", "--quiet", "--detach", str(linked_repo))
    linked_paths = _write_repo_runtime_files(linked_repo)

    replace(
        config,
        repo_path=linked_repo,
        generator_python=linked_paths["generator_python"],
        generator_script=linked_paths["generator_script"],
    ).validate_runtime_paths()


def test_repo_path_rejects_subdirectory_of_foreign_worktree(
    valid_runtime: tuple[dict[str, str], dict[str, Path]],
    tmp_path: Path,
) -> None:
    env, _paths = valid_runtime
    config = WirtelprimpfConfig.from_env(WIRTELPRIMPF_INSTANCE_NAME, env)
    foreign_repo = tmp_path / "foreign-worktree"
    _run_git("init", "--quiet", str(foreign_repo))
    nested_repo = foreign_repo / "nested" / "Wirtelprimpf-generator"
    nested_paths = _write_repo_runtime_files(nested_repo)

    with pytest.raises(ValueError, match="Git worktree"):
        replace(
            config,
            repo_path=nested_repo,
            generator_python=nested_paths["generator_python"],
            generator_script=nested_paths["generator_script"],
        ).validate_runtime_paths()


def test_copy_contract_is_complete_and_honest() -> None:
    assert START_TEXT.startswith("Miau")
    assert SECRET_BUSY_TEXT == "Alle Geheimagenten sind gerade beschäftigt. Miau."
    assert WEBSITE_MISSING_TEXT == "Miau. Für mich ist noch keine Webseite konfiguriert."
    assert EXPIRED_SELECTION_TEXT == "Diese Auswahl ist abgelaufen. Öffne /menu erneut."
    for command in (
        "/start",
        "/menu",
        "/help",
        "/bild",
        "/benachrichtigungen",
        "/story",
        "/zufall",
        "/geheimagent",
        "/repo",
        "/webseite",
        "/cancel",
    ):
        assert command in HELP_TEXT
    for statement in (
        "sechs Storybilder pro rollierender Stunde",
        "ein Geheimagent pro lokalem Tag",
        "vorherigen abgeschlossenen lokalen Kalendertags",
        "Bestmöglicher Sichtschutz",
        "keine Screenshots",
        "kein garantiertes View-once",
        "gespeicherten Einstellungen",
        "löschen",
        "exportieren",
    ):
        assert statement in HELP_TEXT


def test_example_instance_disables_generic_llm_and_image_generation() -> None:
    example = Path("examples/instances/WirtelprimpfBot/Bot_Verhalten.md.example")

    instructions = load_instructions(example)
    text = example.read_text(encoding="utf-8")

    assert instructions.text_llm_enabled() is False
    assert instructions.openai_image_enabled is False
    assert "TeeBotus/features/wirtelprimpf/copy.py" in text
    assert "instances/WirtelprimpfBot/Bot_Verhalten.md" in text
    assert "/home/" not in text
    assert "sk-" not in text
    assert "123456:" not in text
    assert "account_id" not in text.casefold()
