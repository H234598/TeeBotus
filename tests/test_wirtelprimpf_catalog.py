from __future__ import annotations

import hashlib
import importlib
import json
import os
import sqlite3
import stat
import subprocess
import tracemalloc
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence
from uuid import UUID

import pytest

from TeeBotus.features.wirtelprimpf.models import (
    GeneratorArtifact,
    GeneratorPublication,
    GeneratorRequest,
    GeneratorResult,
    WirtelprimpfJob,
)
from TeeBotus.features.wirtelprimpf.state import WirtelprimpfJobStore
from TeeBotus.features.wirtelprimpf.worker import WirtelprimpfJobRunner
from TeeBotus.runtime.accounts import StaticSecretProvider


UTC = timezone.utc
NOW = datetime(2026, 8, 3, 12, 0, tzinfo=UTC)
PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDAT\x08\xd7c\xf8\xcf"
    b"\xc0\xf0\x1f\x00\x05\x00\x01\xff\x89\x99=\x1d\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _catalog_module() -> Any:
    return importlib.import_module("TeeBotus.features.wirtelprimpf.catalog")


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "Katzenbilder"
    repo.mkdir(mode=0o700)
    _git(repo, "init", "--quiet")
    (repo / "Wirtelprimpf").mkdir()
    return repo


def _request_id(sequence: int) -> str:
    return str(UUID(int=sequence))


@dataclass(frozen=True)
class GenerationFixture:
    sidecar: Path
    image: Path
    prompt: Path
    story_part: Path | None


def _write_generation(
    root: Path,
    stem: str,
    *,
    generation_id: str,
    created_at: datetime = NOW,
    operation: str = "story",
    story_volume: int | None = 1,
    cat_identity: str | None = None,
    repo_prefix: str | None = "Wirtelprimpf",
    push_status: str = "pushed",
    image_bytes: bytes = PNG_BYTES,
) -> GenerationFixture:
    root.mkdir(parents=True, exist_ok=True)
    image = root / f"{stem}.png"
    prompt = root / f"{stem}.txt"
    story_part = root / f"{stem}.md" if operation == "story" else None
    image.write_bytes(image_bytes)
    prompt.write_text("safe prompt\n", encoding="utf-8")
    if story_part is not None:
        story_part.write_text(f"## {stem}\n\nStoryteil.\n", encoding="utf-8")
    paths = [("image", image), ("prompt", prompt)]
    if story_part is not None:
        paths.append(("story", story_part))
    artifacts = []
    for kind, path in paths:
        content = path.read_bytes()
        repo_path = None if repo_prefix is None else f"{repo_prefix}/{path.name}"
        artifacts.append(
            {
                "kind": kind,
                "local_path": path.name,
                "repo_path": repo_path,
                "sha256": hashlib.sha256(content).hexdigest(),
                "bytes": len(content),
            }
        )
    sidecar = root / f"{stem}.meta.json"
    payload = {
        "schema_version": 1,
        "generation_id": generation_id,
        "request_id": _request_id(int(generation_id.removeprefix("generation-"))),
        "created_at_utc": created_at.isoformat(),
        "operation": operation,
        "cat_identity": cat_identity,
        "story_volume": story_volume if operation == "story" else None,
        "artifacts": artifacts,
        "publication": {
            "repository_updated": push_status in {"pushed", "failed"},
            "commit_sha": "a" * 40 if push_status in {"pushed", "failed"} else "",
            "push_status": push_status,
        },
    }
    sidecar.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
    return GenerationFixture(sidecar=sidecar, image=image, prompt=prompt, story_part=story_part)


def _track(repo: Path, *paths: Path) -> None:
    relative = [path.relative_to(repo).as_posix() for path in paths]
    _git(repo, "add", "--", *relative)


class FirstChoiceRng:
    def choice(self, values: Sequence[Any]) -> Any:
        return values[0]


def test_random_image_excludes_secret_working_temp_and_untracked(tmp_path: Path) -> None:
    module = _catalog_module()
    repo = _repo(tmp_path)
    media = repo / "Wirtelprimpf"
    normal = _write_generation(media, "normal", generation_id="generation-1")
    secret = _write_generation(
        media / "secret-agents",
        "secret",
        generation_id="generation-2",
        operation="secret_agent",
        story_volume=None,
        cat_identity="morticia",
        repo_prefix="Wirtelprimpf/secret-agents",
    )
    temporary = _write_generation(media, "temporary.tmp", generation_id="generation-3")
    working = media / "working"
    working.mkdir()
    (working / "latest.png").symlink_to(normal.image)
    _git(repo, "add", "--", "Wirtelprimpf")
    _write_generation(media, "untracked", generation_id="generation-4")
    catalog = module.WirtelprimpfCatalog(repo, tmp_path / "runtime" / "catalog.sqlite3")

    catalog.rebuild()
    chosen = catalog.random_normal_image(rng=FirstChoiceRng())

    assert chosen is not None
    assert chosen.generation_id == "generation-1"
    assert chosen.operation == "story"
    assert "secret-agents" not in chosen.image_path.parts
    assert "working" not in chosen.image_path.parts
    assert chosen.repo_tracked is True
    assert chosen.image_path not in {secret.image, temporary.image}


def test_normal_sidecar_referencing_secret_namespace_is_invalid(tmp_path: Path) -> None:
    module = _catalog_module()
    repo = _repo(tmp_path)
    media = repo / "Wirtelprimpf"
    fixture = _write_generation(media, "normal", generation_id="generation-1")
    secret_dir = media / "secret-agents"
    secret_dir.mkdir()
    hidden = secret_dir / "hidden.png"
    hidden.write_bytes(PNG_BYTES)
    payload = json.loads(fixture.sidecar.read_text(encoding="utf-8"))
    image = next(item for item in payload["artifacts"] if item["kind"] == "image")
    image.update(
        local_path="secret-agents/hidden.png",
        repo_path="Wirtelprimpf/secret-agents/hidden.png",
        sha256=hashlib.sha256(PNG_BYTES).hexdigest(),
        bytes=len(PNG_BYTES),
    )
    fixture.sidecar.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    _git(repo, "add", "--", "Wirtelprimpf")
    catalog = module.WirtelprimpfCatalog(repo, tmp_path / "catalog.sqlite3")

    rebuilt = catalog.rebuild()

    assert rebuilt.invalid == 1
    assert catalog.story_artifacts(1) == ()


def test_random_record_is_reverified_and_can_be_invalidated_without_rebuild(tmp_path: Path) -> None:
    module = _catalog_module()
    repo = _repo(tmp_path)
    fixture = _write_generation(repo / "Wirtelprimpf", "normal", generation_id="generation-1")
    assert fixture.story_part is not None
    _track(repo, fixture.sidecar, fixture.image, fixture.prompt, fixture.story_part)
    catalog = module.WirtelprimpfCatalog(repo, tmp_path / "catalog.sqlite3")
    catalog.rebuild()
    record = catalog.random_normal_image(rng=FirstChoiceRng())
    assert record is not None

    assert catalog.read_verified_image(record, max_bytes=1_000_000) == PNG_BYTES
    fixture.image.write_bytes(b"tampered")
    with pytest.raises(module.CatalogValidationError, match="changed"):
        catalog.read_verified_image(record, max_bytes=1_000_000)

    catalog.invalidate(record.generation_id, "image disappeared before random delivery")

    assert catalog.random_normal_image(rng=FirstChoiceRng()) is None


def test_declared_repo_path_cannot_bless_untracked_actual_image(tmp_path: Path) -> None:
    module = _catalog_module()
    repo = _repo(tmp_path)
    media = repo / "Wirtelprimpf"
    fixture = _write_generation(media, "forged", generation_id="generation-1")
    decoy = media / "decoy.png"
    decoy.write_bytes(PNG_BYTES)
    payload = json.loads(fixture.sidecar.read_text(encoding="utf-8"))
    payload["artifacts"][0]["repo_path"] = "Wirtelprimpf/decoy.png"
    fixture.sidecar.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
    assert fixture.story_part is not None
    _track(repo, fixture.sidecar, fixture.prompt, fixture.story_part, decoy)
    catalog = module.WirtelprimpfCatalog(repo, tmp_path / "catalog.sqlite3")

    result = catalog.rebuild()

    assert result.invalid == 1
    assert catalog.random_normal_image(rng=FirstChoiceRng()) is None
    assert "repo_path" in result.issues[0].reason


def test_rebuild_reads_sidecars_without_scanning_on_each_query(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _catalog_module()
    repo = _repo(tmp_path)
    fixture = _write_generation(repo / "Wirtelprimpf", "one", generation_id="generation-1")
    assert fixture.story_part is not None
    _track(repo, fixture.sidecar, fixture.image, fixture.prompt, fixture.story_part)
    real_run = module.subprocess.run
    calls: list[tuple[str, ...]] = []

    def record_run(argv: Sequence[str], **kwargs: Any) -> Any:
        calls.append(tuple(argv))
        return real_run(argv, **kwargs)

    monkeypatch.setattr(module.subprocess, "run", record_run)
    catalog = module.WirtelprimpfCatalog(repo, tmp_path / "catalog.sqlite3")
    catalog.rebuild()
    assert calls == [("git", "ls-files", "-z", "--", "Wirtelprimpf")]

    def no_git(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError((args, kwargs))

    monkeypatch.setattr(module.subprocess, "run", no_git)
    assert catalog.random_normal_image(rng=FirstChoiceRng()) is not None
    assert [record.generation_id for record in catalog.story_artifacts(1)] == ["generation-1"]


def test_legacy_files_without_sidecar_are_conservatively_indexed(tmp_path: Path) -> None:
    module = _catalog_module()
    repo = _repo(tmp_path)
    media = repo / "Wirtelprimpf"
    stem = "wirtelprimpf_2026-08-03_12-00-00-000001_classic-01"
    image = media / f"{stem}.png"
    prompt = media / f"{stem}.txt"
    image.write_bytes(PNG_BYTES)
    prompt.write_text("legacy prompt\n", encoding="utf-8")
    ambiguous_image = media / "holiday.png"
    ambiguous_image.write_bytes(PNG_BYTES)
    (media / "holiday.txt").write_text("not a legacy stem\n", encoding="utf-8")
    _git(repo, "add", "--", "Wirtelprimpf")
    catalog = module.WirtelprimpfCatalog(repo, tmp_path / "catalog.sqlite3")

    rebuilt = catalog.rebuild()
    chosen = catalog.random_normal_image(rng=FirstChoiceRng())

    assert rebuilt.indexed == 1
    assert chosen is not None
    assert chosen.source == "legacy"
    assert chosen.image_path == image


def test_legacy_rebuild_hashes_each_artifact_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _catalog_module()
    repo = _repo(tmp_path)
    media = repo / "Wirtelprimpf"
    stem = "wirtelprimpf_2026-08-03_12-00-00-000001_classic-01"
    image = media / f"{stem}.png"
    prompt = media / f"{stem}.txt"
    image.write_bytes(PNG_BYTES)
    prompt.write_text("legacy prompt\n", encoding="utf-8")
    _track(repo, image, prompt)
    real_digest = module._artifact_digest
    calls: Counter[Path] = Counter()

    def record_digest(path: Path, root: Path) -> tuple[str, int]:
        calls[path] += 1
        return real_digest(path, root)

    monkeypatch.setattr(module, "_artifact_digest", record_digest)

    module.WirtelprimpfCatalog(repo, tmp_path / "catalog.sqlite3").rebuild()

    assert calls == Counter({image: 1, prompt: 1})


def test_legacy_story_accepts_canonical_symlink_inside_media_root(
    tmp_path: Path,
) -> None:
    module = _catalog_module()
    repo = _repo(tmp_path)
    media = repo / "Wirtelprimpf"
    stem = "wirtelprimpf_2026-08-03_12-00-00-000001_story-01"
    image = media / f"{stem}.png"
    prompt = media / f"{stem}.txt"
    story_part = media / f"{stem}.md"
    image.write_bytes(PNG_BYTES)
    prompt.write_text("legacy prompt\n", encoding="utf-8")
    story_part.write_text("## Teil 1\n\nNebel.\n", encoding="utf-8")
    target = media / "canonical-story.md"
    target.write_text("# Legacy-Nebelkatzen\n\n## Teil 1\n", encoding="utf-8")
    canonical = media / "Wirtelprimpf_Story_I.md"
    canonical.symlink_to(target.name)
    _git(repo, "add", "--", "Wirtelprimpf")
    catalog = module.WirtelprimpfCatalog(repo, tmp_path / "catalog.sqlite3")

    rebuilt = catalog.rebuild()
    volume = catalog.story_volumes()[0]

    assert rebuilt.indexed == 1
    assert volume.full_story_path == canonical
    assert volume.title == "Legacy-Nebelkatzen"


def test_broken_sidecar_is_reported_and_skipped(tmp_path: Path) -> None:
    module = _catalog_module()
    repo = _repo(tmp_path)
    broken = repo / "Wirtelprimpf" / "broken.meta.json"
    broken.write_text("{broken", encoding="utf-8")
    _track(repo, broken)
    catalog = module.WirtelprimpfCatalog(repo, tmp_path / "catalog.sqlite3")

    result = catalog.rebuild()

    assert result.indexed == 0
    assert result.skipped == 1
    assert len(result.issues) == 1
    assert result.issues[0].path == broken
    assert "JSON" in result.issues[0].reason


def test_symlink_escape_is_rejected(tmp_path: Path) -> None:
    module = _catalog_module()
    repo = _repo(tmp_path)
    media = repo / "Wirtelprimpf"
    fixture = _write_generation(media, "escape", generation_id="generation-1")
    outside = tmp_path / "outside.png"
    outside.write_bytes(PNG_BYTES)
    fixture.image.unlink()
    fixture.image.symlink_to(outside)
    _git(repo, "add", "--", "Wirtelprimpf")
    catalog = module.WirtelprimpfCatalog(repo, tmp_path / "catalog.sqlite3")

    result = catalog.rebuild()

    assert result.invalid == 1
    assert catalog.random_normal_image(rng=FirstChoiceRng()) is None


def test_hash_mismatch_invalidates_record(tmp_path: Path) -> None:
    module = _catalog_module()
    repo = _repo(tmp_path)
    fixture = _write_generation(repo / "Wirtelprimpf", "changed", generation_id="generation-1")
    fixture.image.write_bytes(PNG_BYTES + b"changed")
    _git(repo, "add", "--", "Wirtelprimpf")
    database = tmp_path / "catalog.sqlite3"
    catalog = module.WirtelprimpfCatalog(repo, database)

    result = catalog.rebuild()

    assert result.invalid == 1
    assert catalog.random_normal_image(rng=FirstChoiceRng()) is None
    with sqlite3.connect(database) as connection:
        valid, reason = connection.execute(
            "SELECT valid, invalid_reason FROM generations WHERE generation_id = ?",
            ("generation-1",),
        ).fetchone()
    assert valid == 0
    assert "hash" in reason


def test_artifact_hashing_streams_without_buffering_entire_file(tmp_path: Path) -> None:
    module = _catalog_module()
    repo = _repo(tmp_path)
    large_image = PNG_BYTES + (b"x" * (8 * 1_048_576))
    _write_generation(
        repo / "Wirtelprimpf",
        "large",
        generation_id="generation-1",
        image_bytes=large_image,
    )
    del large_image
    _git(repo, "add", "--", "Wirtelprimpf")
    catalog = module.WirtelprimpfCatalog(repo, tmp_path / "catalog.sqlite3")

    tracemalloc.start()
    tracemalloc.reset_peak()
    catalog.rebuild()
    _current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert peak < 4 * 1_048_576


def test_incremental_upsert_updates_single_generation(tmp_path: Path) -> None:
    module = _catalog_module()
    repo = _repo(tmp_path)
    media = repo / "Wirtelprimpf"
    first = _write_generation(media, "first", generation_id="generation-1")
    second = _write_generation(
        media,
        "second",
        generation_id="generation-2",
        created_at=NOW + timedelta(minutes=2),
    )
    _git(repo, "add", "--", "Wirtelprimpf")
    catalog = module.WirtelprimpfCatalog(repo, tmp_path / "catalog.sqlite3")
    catalog.rebuild()
    local = tmp_path / "local-output"
    updated = _write_generation(
        local,
        "first-retry",
        generation_id="generation-1",
        created_at=NOW + timedelta(minutes=1),
        repo_prefix=None,
        push_status="failed",
        image_bytes=PNG_BYTES + b"retry",
    )

    record = catalog.upsert_metadata(updated.sidecar)
    records = catalog.story_artifacts(1)

    assert record.image_path == updated.image
    assert record.repo_tracked is False
    assert [item.generation_id for item in records] == ["generation-1", "generation-2"]
    assert records[0].image_path == updated.image
    assert second.image in {item.image_path for item in records}
    assert first.image not in {item.image_path for item in records}


def test_story_volumes_extract_h1_title_and_fallback_title(tmp_path: Path) -> None:
    module = _catalog_module()
    repo = _repo(tmp_path)
    media = repo / "Wirtelprimpf"
    _write_generation(media, "volume-one", generation_id="generation-1", story_volume=1)
    _write_generation(media, "volume-two", generation_id="generation-2", story_volume=2)
    first_story = media / "Wirtelprimpf_Story_I.md"
    second_story = media / "Wirtelprimpf_Story_II.md"
    first_story.write_text("# Nebelkatzen\n\n## Teil 1\n", encoding="utf-8")
    second_story.write_text("## Noch ohne Titel\n", encoding="utf-8")
    _git(repo, "add", "--", "Wirtelprimpf")
    catalog = module.WirtelprimpfCatalog(repo, tmp_path / "catalog.sqlite3")

    catalog.rebuild()
    volumes = catalog.story_volumes()

    assert [(item.volume, item.title) for item in volumes] == [
        (1, "Nebelkatzen"),
        (2, "Wirtelprimpf Story II"),
    ]
    assert volumes[0].full_story_path == first_story
    assert volumes[1].full_story_path == second_story


def test_out_of_range_story_volume_does_not_expand_roman_filename(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _catalog_module()
    repo = _repo(tmp_path)
    _write_generation(
        repo / "Wirtelprimpf",
        "far-future",
        generation_id="generation-1",
        story_volume=4000,
    )
    _git(repo, "add", "--", "Wirtelprimpf")

    def reject_unbounded_volume(value: int) -> str:
        raise AssertionError(f"must not expand out-of-range Roman volume: {value}")

    monkeypatch.setattr(module, "_int_to_roman", reject_unbounded_volume)
    catalog = module.WirtelprimpfCatalog(repo, tmp_path / "catalog.sqlite3")

    result = catalog.rebuild()

    assert result.indexed == 1
    assert catalog.story_artifacts(4000)[0].full_story_path is None


def test_story_volume_accepts_canonical_symlink_resolving_inside_media_root(
    tmp_path: Path,
) -> None:
    module = _catalog_module()
    repo = _repo(tmp_path)
    media = repo / "Wirtelprimpf"
    _write_generation(media, "first", generation_id="generation-1")
    canonical = media / "Wirtelprimpf_Story_I.md"
    target = media / "canonical-story.md"
    target.write_text("# Verlinkte Nebelkatzen\n\n## Teil 1\n", encoding="utf-8")
    canonical.symlink_to(target.name)
    _git(repo, "add", "--", "Wirtelprimpf")
    catalog = module.WirtelprimpfCatalog(repo, tmp_path / "catalog.sqlite3")

    catalog.rebuild()
    volume = catalog.story_volumes()[0]

    assert volume.full_story_path == canonical
    assert volume.title == "Verlinkte Nebelkatzen"


def test_story_volume_rejects_canonical_symlink_into_excluded_media(
    tmp_path: Path,
) -> None:
    module = _catalog_module()
    repo = _repo(tmp_path)
    media = repo / "Wirtelprimpf"
    _write_generation(media, "first", generation_id="generation-1")
    secret_dir = media / "secret-agents"
    secret_dir.mkdir()
    secret = secret_dir / "private.md"
    secret.write_text("# Geheimagent\n\nPRIVATE\n", encoding="utf-8")
    canonical = media / "Wirtelprimpf_Story_I.md"
    canonical.symlink_to(secret.relative_to(media))
    _git(repo, "add", "--", "Wirtelprimpf")
    catalog = module.WirtelprimpfCatalog(repo, tmp_path / "catalog.sqlite3")

    catalog.rebuild()
    volume = catalog.story_volumes()[0]

    assert volume.full_story_path is None
    assert volume.title == "Wirtelprimpf Story I"


def test_story_artifacts_are_chronological(tmp_path: Path) -> None:
    module = _catalog_module()
    repo = _repo(tmp_path)
    media = repo / "Wirtelprimpf"
    _write_generation(
        media,
        "later",
        generation_id="generation-2",
        created_at=NOW + timedelta(minutes=1),
    )
    _write_generation(media, "earlier", generation_id="generation-1", created_at=NOW)
    _git(repo, "add", "--", "Wirtelprimpf")
    catalog = module.WirtelprimpfCatalog(repo, tmp_path / "catalog.sqlite3")

    catalog.rebuild()

    assert [record.generation_id for record in catalog.story_artifacts(1)] == [
        "generation-1",
        "generation-2",
    ]


def test_utc_interval_includes_local_success_even_when_push_pending(tmp_path: Path) -> None:
    module = _catalog_module()
    repo = _repo(tmp_path)
    catalog = module.WirtelprimpfCatalog(repo, tmp_path / "catalog.sqlite3")
    catalog.rebuild()
    local = _write_generation(
        tmp_path / "local-output",
        "pending",
        generation_id="generation-1",
        repo_prefix=None,
        push_status="failed",
    )
    catalog.upsert_metadata(local.sidecar)

    records = catalog.story_artifacts_for_utc_interval(
        NOW - timedelta(seconds=1),
        NOW + timedelta(seconds=1),
    )

    assert [record.generation_id for record in records] == ["generation-1"]
    assert records[0].repo_tracked is False


def test_push_pending_digest_artifacts_are_reverified_from_local_root(
    tmp_path: Path,
) -> None:
    module = _catalog_module()
    repo = _repo(tmp_path)
    catalog = module.WirtelprimpfCatalog(repo, tmp_path / "catalog.sqlite3")
    catalog.rebuild()
    local = _write_generation(
        tmp_path / "local-output",
        "pending",
        generation_id="generation-1",
        repo_prefix=None,
        push_status="failed",
    )
    record = catalog.upsert_metadata(local.sidecar)
    assert local.story_part is not None

    assert catalog.read_verified_image(record, max_bytes=1_000_000) == PNG_BYTES
    assert "Storyteil" in catalog.read_verified_story_part(
        record,
        max_bytes=1_000_000,
    )

    local.story_part.write_text("manipuliert\n", encoding="utf-8")
    with pytest.raises(module.CatalogValidationError, match="changed"):
        catalog.read_verified_story_part(record, max_bytes=1_000_000)


def test_random_query_requires_git_tracked_record(tmp_path: Path) -> None:
    module = _catalog_module()
    repo = _repo(tmp_path)
    catalog = module.WirtelprimpfCatalog(repo, tmp_path / "catalog.sqlite3")
    catalog.rebuild()
    local = _write_generation(
        tmp_path / "local-output",
        "local-only",
        generation_id="generation-1",
        repo_prefix=None,
    )
    catalog.upsert_metadata(local.sidecar)

    assert catalog.random_normal_image(rng=FirstChoiceRng()) is None


def test_catalog_contains_no_account_or_route_columns(tmp_path: Path) -> None:
    module = _catalog_module()
    repo = _repo(tmp_path)
    database = tmp_path / "catalog.sqlite3"
    module.WirtelprimpfCatalog(repo, database).rebuild()

    with sqlite3.connect(database) as connection:
        columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info(generations)").fetchall()
        }

    assert columns == {
        "generation_id",
        "request_id",
        "created_at_utc",
        "operation",
        "cat_identity",
        "story_volume",
        "metadata_path",
        "image_path",
        "story_part_path",
        "full_story_path",
        "image_sha256",
        "image_bytes",
        "repo_tracked",
        "source",
        "valid",
        "invalid_reason",
        "story_sha256",
        "story_bytes",
    }


def test_database_file_is_private_before_sqlite_opens_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _catalog_module()
    repo = _repo(tmp_path)
    database = tmp_path / "runtime" / "catalog.sqlite3"
    real_connect = module.sqlite3.connect
    observed_modes: list[int | None] = []

    def checked_connect(path: Path, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        candidate = Path(path)
        observed_modes.append(
            stat.S_IMODE(candidate.stat(follow_symlinks=False).st_mode)
            if os.path.lexists(candidate)
            else None
        )
        return real_connect(path, *args, **kwargs)

    monkeypatch.setattr(module.sqlite3, "connect", checked_connect)

    module.WirtelprimpfCatalog(repo, database).rebuild()

    assert observed_modes
    assert set(observed_modes) == {0o600}


def test_corrupt_database_is_quarantined_and_rebuilt(tmp_path: Path) -> None:
    module = _catalog_module()
    repo = _repo(tmp_path)
    database = tmp_path / "runtime" / "catalog.sqlite3"
    database.parent.mkdir()
    database.write_bytes(b"not sqlite")
    database.chmod(0o600)

    module.WirtelprimpfCatalog(repo, database).rebuild()
    database.write_bytes(b"still not sqlite")
    module.WirtelprimpfCatalog(repo, database).rebuild()

    quarantined = sorted(database.parent.glob("catalog.sqlite3.corrupt.*"))
    assert len(quarantined) == 2
    assert {path.read_bytes() for path in quarantined} == {b"not sqlite", b"still not sqlite"}
    assert stat.S_IMODE(database.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(database.stat().st_mode) == 0o600
    with sqlite3.connect(database) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert connection.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    for auxiliary in (
        database.with_name(f"{database.name}-wal"),
        database.with_name(f"{database.name}-shm"),
        database.with_name(f"{database.name}-journal"),
    ):
        if auxiliary.exists():
            assert stat.S_IMODE(auxiliary.stat().st_mode) == 0o600


class _ResultClient:
    def __init__(self, result: GeneratorResult) -> None:
        self.result = result

    def recover(self, request: GeneratorRequest, job_dir: Path) -> GeneratorResult | None:
        del request, job_dir
        return None

    def run(self, request: GeneratorRequest, job_dir: Path) -> GeneratorResult:
        del request, job_dir
        return self.result


class _RecordingCatalog:
    def __init__(self, *, fail_upsert: bool = False, rebuild_failures: int = 0) -> None:
        self.fail_upsert = fail_upsert
        self.rebuild_failures = rebuild_failures
        self.upserts: list[Path] = []
        self.rebuild_calls = 0

    def upsert_metadata(self, metadata_path: Path) -> object:
        self.upserts.append(metadata_path)
        if self.fail_upsert:
            raise RuntimeError("private catalog detail")
        return object()

    def rebuild(self) -> object:
        self.rebuild_calls += 1
        if self.rebuild_calls <= self.rebuild_failures:
            raise RuntimeError("private rebuild detail")
        return object()


def _worker_fixture(tmp_path: Path) -> tuple[WirtelprimpfJobStore, GeneratorResult, Path]:
    request = GeneratorRequest(
        schema_version=1,
        request_id=_request_id(1),
        operation="story",
        secret_agent_cat=None,
        requested_at_utc=NOW.isoformat(),
        publish=True,
    )
    job_dir = tmp_path / "requests" / "job-1"
    local = _write_generation(
        tmp_path / "local-output",
        "worker",
        generation_id="generation-1",
        repo_prefix=None,
    )
    image_bytes = local.image.read_bytes()
    result = GeneratorResult(
        schema_version=1,
        request_id=request.request_id,
        generator_version="test-generator",
        status="succeeded_publish_pending",
        provider_request_started=True,
        generation_id="generation-1",
        operation="story",
        cat_identity=None,
        created_at_utc=NOW.isoformat(),
        story_volume=1,
        story_title="Worker Story",
        artifacts=(
            GeneratorArtifact(
                kind="image",
                local_path=str(local.image),
                repo_path=None,
                sha256=hashlib.sha256(image_bytes).hexdigest(),
                bytes=len(image_bytes),
            ),
        ),
        publication=GeneratorPublication(
            repository_updated=True,
            commit_sha="a" * 40,
            push_status="failed",
        ),
        warnings=(),
    )
    job = WirtelprimpfJob(
        job_id="job-1",
        idempotency_key="event-1",
        kind="generation",
        request=request,
        job_dir=str(job_dir),
        created_at_utc=NOW.isoformat(),
    )
    store = WirtelprimpfJobStore(
        tmp_path / "runtime",
        instance_name="WirtelprimpfBot",
        secret_provider=StaticSecretProvider(b"c" * 32),
    )
    assert store.try_admit(job_id=job.job_id, idempotency_key=job.idempotency_key, capacity=1).status == "admitted"
    store.finalize_admission(job)
    return store, result, local.sidecar


def test_worker_upserts_sidecar_after_valid_result(tmp_path: Path) -> None:
    store, result, sidecar = _worker_fixture(tmp_path)
    catalog = _RecordingCatalog()
    delivered: list[str] = []
    runner = WirtelprimpfJobRunner(
        job_store=store,
        generator_client=_ResultClient(result),
        catalog=catalog,
        slot=1,
        worker_id="worker-1",
        delivery_handler=lambda job, _result: delivered.append(job.job_id),
    )

    cycle = runner.run_once(now=NOW)

    assert cycle.status == "completed"
    assert catalog.upserts == [sidecar]
    assert delivered == ["job-1"]


def test_worker_catalog_failure_warns_delivers_and_rebuilds_later(tmp_path: Path) -> None:
    store, result, _sidecar = _worker_fixture(tmp_path)
    catalog = _RecordingCatalog(fail_upsert=True, rebuild_failures=1)
    delivered: list[str] = []
    runner = WirtelprimpfJobRunner(
        job_store=store,
        generator_client=_ResultClient(result),
        catalog=catalog,
        slot=1,
        worker_id="worker-1",
        delivery_handler=lambda job, _result: delivered.append(job.job_id),
    )

    first = runner.run_once(now=NOW)
    second = runner.run_once(now=NOW + timedelta(seconds=1))
    third = runner.run_once(now=NOW + timedelta(seconds=2))
    fourth = runner.run_once(now=NOW + timedelta(seconds=3))

    assert first.status == "completed"
    assert [second.status, third.status, fourth.status] == ["idle", "idle", "idle"]
    assert delivered == ["job-1"]
    checkpoint = store.get("job-1").checkpoint
    assert checkpoint is not None
    assert checkpoint.data["health_warnings"] == ["catalog_update_failed"]
    assert checkpoint.data["catalog_rebuild_required"] is True
    assert "private" not in json.dumps(checkpoint.to_mapping())
    assert catalog.rebuild_calls == 2
