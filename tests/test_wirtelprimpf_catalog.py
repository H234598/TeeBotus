from __future__ import annotations

import hashlib
from http.client import HTTPMessage
from io import BytesIO
import json
import os
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request

import pytest

from TeeBotus.features.wirtelprimpf import catalog as catalog_module
from TeeBotus.features.wirtelprimpf.catalog import (
    CatalogValidationError,
    WirtelprimpfCatalog,
    _SafeReleaseRedirect,
)
from TeeBotus.features.wirtelprimpf.models import (
    GeneratorArtifact,
    GeneratorPublication,
    GeneratorResult,
)


WEBP = b"RIFF\x0c\x00\x00\x00WEBPVP8 fixture"
ORIGINAL = b"png fixture"
PART = b"## 2026-08-03 12:34:56\n\nStoryteil.\n"
FULL = b"# Band Eins\n\n## 2026-08-03 12:34:56\n\nStoryteil.\n"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ).stdout.strip()


def _record(repository: str = "Wirtelprimpf-0001") -> dict[str, object]:
    tag = "archive-0001-media-0001"
    stem = "wirtelprimpf_2026-08-03_12-35-01-000001_story-01"
    source_path = f"{stem}.png"
    original_sha = hashlib.sha256(ORIGINAL).hexdigest()
    return {
        "asset_id": (
            f"archive-0001-{original_sha[:16]}-"
            f"{hashlib.sha256(source_path.encode()).hexdigest()[:8]}"
        ),
        "byte_size": len(ORIGINAL),
        "height": 1024,
        "kind": "story",
        "mime_type": "image/png",
        "original": {
            "asset_name": f"{stem}--original.png",
            "url": f"https://github.com/H234598/{repository}/releases/download/{tag}/{stem}--original.png",
        },
        "prompt_path": f"{stem}.txt",
        "release_tag": tag,
        "sha256": original_sha,
        "source_path": source_path,
        "story_part_path": f"{stem}.md",
        "variants": [
            {
                "actual_height": 360,
                "actual_width": 640,
                "asset_name": f"{stem}--variant.w640.webp",
                "byte_size": len(WEBP),
                "mime_type": "image/webp",
                "requested_width": 640,
                "sha256": hashlib.sha256(WEBP).hexdigest(),
                "url": f"https://github.com/H234598/{repository}/releases/download/{tag}/{stem}--variant.w640.webp",
            }
        ],
        "width": 1536,
    }


def _archive(tmp_path: Path) -> tuple[Path, dict[str, object]]:
    archive = tmp_path / "Wirtelprimpf-0001"
    archive.mkdir()
    _git(archive, "init", "--quiet", "--initial-branch=main")
    media = archive / "Wirtelprimpf"
    media.mkdir()
    record = _record()
    part_name = str(record["story_part_path"])
    (media / part_name).write_bytes(PART)
    (media / "Wirtelprimpf_Story_I.md").write_bytes(FULL)
    (media / str(record["prompt_path"])).write_text("Prompt\n", encoding="utf-8")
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
    manifest = {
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
                "tag": "archive-0001-media-0001",
            }
        ],
    }
    manifest_path = archive / "media-manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    _git(archive, "add", ".")
    _git(
        archive,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "commit.gpgSign=false",
        "commit",
        "--quiet",
        "-m",
        "fixture",
    )
    _git(archive, "update-ref", "refs/remotes/origin/main", "HEAD")
    return archive, record


def _publish_manifest(archive: Path, payload: dict[str, object], message: str) -> None:
    (archive / "media-manifest.json").write_text(json.dumps(payload), encoding="utf-8")
    _git(archive, "add", "media-manifest.json")
    _git(
        archive,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "commit.gpgSign=false",
        "commit",
        "--quiet",
        "-m",
        message,
    )
    _git(archive, "update-ref", "refs/remotes/origin/main", "HEAD")


def test_release_manifest_rebuild_selects_w640_and_reads_verified_assets(tmp_path: Path) -> None:
    archive, manifest_record = _archive(tmp_path)
    observed_urls: list[str] = []

    def load(url: str, max_bytes: int) -> tuple[bytes, str]:
        observed_urls.append(url)
        assert max_bytes == len(WEBP)
        return WEBP, "image/webp"

    catalog = WirtelprimpfCatalog(
        archive,
        tmp_path / "private" / "catalog.sqlite3",
        asset_loader=load,
    )

    rebuilt = catalog.rebuild()
    record = catalog.random_normal_image(rng=__import__("random").Random(1))

    assert rebuilt.indexed == 1
    assert rebuilt.invalid == 0
    assert record is not None
    assert record.manifest_confirmed is True
    assert record.source == "manifest"
    assert record.story_volume == 1
    assert record.image_path is not None and record.image_path.suffix == ".webp"
    assert record.original_sha256 == manifest_record["sha256"]
    assert catalog.read_verified_image(record, max_bytes=len(WEBP)) == WEBP
    assert catalog.read_verified_story_part(record, max_bytes=len(PART)) == PART.decode()
    assert observed_urls == [record.image_url]
    assert record.image_path.stat().st_mode & 0o777 == 0o600


def test_rebuild_reads_remote_tracking_manifest_not_uncommitted_worktree(tmp_path: Path) -> None:
    archive, _record_payload = _archive(tmp_path)
    payload = json.loads((archive / "media-manifest.json").read_text(encoding="utf-8"))
    payload["media"] = []
    payload["media_count"] = 0
    (archive / "media-manifest.json").write_text(json.dumps(payload), encoding="utf-8")

    catalog = WirtelprimpfCatalog(archive, tmp_path / "private" / "catalog.sqlite3")

    assert catalog.rebuild().indexed == 1


def test_duplicate_raw_asset_id_is_rejected_before_database_upsert(tmp_path: Path) -> None:
    archive, _record_payload = _archive(tmp_path)
    payload = json.loads(_git(archive, "show", "refs/remotes/origin/main:media-manifest.json"))
    payload["media"].append(dict(payload["media"][0]))
    payload["media_count"] = 2
    payload["shards"][0]["record_count"] = 2
    payload["shards"][0]["asset_count"] = 4
    _publish_manifest(archive, payload, "duplicate asset id")
    catalog = WirtelprimpfCatalog(archive, tmp_path / "private" / "catalog.sqlite3")

    with pytest.raises(CatalogValidationError, match="duplicate media asset_id"):
        catalog.rebuild()


def test_asset_id_must_match_source_path_and_original_hash(tmp_path: Path) -> None:
    archive, _record_payload = _archive(tmp_path)
    payload = json.loads(_git(archive, "show", "refs/remotes/origin/main:media-manifest.json"))
    payload["media"][0]["asset_id"] = "archive-0001-" + "0" * 16 + "-" + "0" * 8
    _publish_manifest(archive, payload, "invalid asset id")
    catalog = WirtelprimpfCatalog(archive, tmp_path / "private" / "catalog.sqlite3")

    with pytest.raises(CatalogValidationError, match="derived media asset_id"):
        catalog.rebuild()


def test_record_asset_cannot_reuse_fixed_shard_asset_name(tmp_path: Path) -> None:
    archive, _record_payload = _archive(tmp_path)
    payload = json.loads(_git(archive, "show", "refs/remotes/origin/main:media-manifest.json"))
    tag = payload["shards"][0]["tag"]
    bundle_name = f"{tag}-originals.zip"
    payload["media"][0]["original"] = {
        "asset_name": bundle_name,
        "url": (
            f"https://github.com/H234598/Wirtelprimpf-0001/releases/download/"
            f"{tag}/{bundle_name}"
        ),
    }
    payload["shards"][0].update(
        {
            "asset_count": 4,
            "bundle_asset_name": bundle_name,
            "bundle_sha256": "a" * 64,
            "manifest_asset_name": f"{tag}-manifest.json",
            "manifest_sha256": "b" * 64,
            "open": False,
        }
    )
    _publish_manifest(archive, payload, "duplicate fixed shard asset")
    catalog = WirtelprimpfCatalog(archive, tmp_path / "private" / "catalog.sqlite3")

    with pytest.raises(CatalogValidationError, match="duplicate media release asset name"):
        catalog.rebuild()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("asset_count", 999_999),
        ("open", "yes"),
        ("bundle_asset_name", "wrong.zip"),
    ],
)
def test_shard_metadata_must_match_raw_release_assets(
    tmp_path: Path,
    field: str,
    value: object,
) -> None:
    archive, _record_payload = _archive(tmp_path)
    payload = json.loads(_git(archive, "show", "refs/remotes/origin/main:media-manifest.json"))
    payload["shards"][0][field] = value
    _publish_manifest(archive, payload, f"invalid shard {field}")
    catalog = WirtelprimpfCatalog(archive, tmp_path / "private" / "catalog.sqlite3")

    with pytest.raises(CatalogValidationError, match="shard"):
        catalog.rebuild()


@pytest.mark.parametrize("field", ["archive_index", "media_count"])
def test_manifest_integer_identity_fields_reject_booleans(tmp_path: Path, field: str) -> None:
    archive, _record_payload = _archive(tmp_path)
    payload = json.loads(_git(archive, "show", "refs/remotes/origin/main:media-manifest.json"))
    payload[field] = True
    _publish_manifest(archive, payload, f"boolean {field}")
    catalog = WirtelprimpfCatalog(archive, tmp_path / "private" / "catalog.sqlite3")

    with pytest.raises(CatalogValidationError, match="identity or count"):
        catalog.rebuild()


def test_invalid_release_url_never_enters_catalog(tmp_path: Path) -> None:
    archive, _record_payload = _archive(tmp_path)
    payload = json.loads(_git(archive, "show", "refs/remotes/origin/main:media-manifest.json"))
    payload["media"][0]["variants"][0]["url"] = "https://evil.invalid/asset.webp"
    (archive / "media-manifest.json").write_text(json.dumps(payload), encoding="utf-8")
    _git(archive, "add", "media-manifest.json")
    _git(
        archive,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "commit.gpgSign=false",
        "commit",
        "--quiet",
        "-m",
        "invalid",
    )
    _git(archive, "update-ref", "refs/remotes/origin/main", "HEAD")
    catalog = WirtelprimpfCatalog(archive, tmp_path / "private" / "catalog.sqlite3")

    result = catalog.rebuild()

    assert result.indexed == 0
    assert result.skipped == 1
    assert catalog.record_count() == 0


def test_asset_hash_mismatch_is_rejected_without_cache_promotion(tmp_path: Path) -> None:
    archive, _record_payload = _archive(tmp_path)
    catalog = WirtelprimpfCatalog(
        archive,
        tmp_path / "private" / "catalog.sqlite3",
        asset_loader=lambda _url, _limit: (b"wrong", "image/webp"),
    )
    catalog.rebuild()
    record = catalog.random_normal_image(rng=__import__("random").Random(1))
    assert record is not None

    with pytest.raises(CatalogValidationError, match="hash or size"):
        catalog.read_verified_image(record, max_bytes=len(WEBP))

    assert record.image_path is not None
    assert not record.image_path.exists()


def test_old_database_schema_is_quarantined(tmp_path: Path) -> None:
    archive, _record_payload = _archive(tmp_path)
    database = tmp_path / "private" / "catalog.sqlite3"
    database.parent.mkdir()
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE generations (old_column TEXT)")

    catalog = WirtelprimpfCatalog(archive, database)

    assert catalog.record_count() == 0
    assert tuple(database.parent.glob("catalog.sqlite3.corrupt-*"))


def test_database_creation_uses_no_follow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive, _record_payload = _archive(tmp_path)
    database = tmp_path / "private" / "catalog.sqlite3"
    real_open = catalog_module.os.open
    observed_flags: list[int] = []

    def checked_open(path: str | os.PathLike[str], flags: int, mode: int = 0o777) -> int:
        if Path(path) == database:
            observed_flags.append(flags)
        return real_open(path, flags, mode)

    monkeypatch.setattr(catalog_module.os, "open", checked_open)

    WirtelprimpfCatalog(archive, database)

    assert observed_flags
    assert all(flags & os.O_NOFOLLOW for flags in observed_flags)


def _result(
    record: dict[str, object],
    *,
    pushed: bool,
    commit_sha: str = "a" * 40,
    artifact_bytes: int | None = None,
) -> GeneratorResult:
    manifest_bytes = record["byte_size"]
    assert isinstance(manifest_bytes, int)
    return GeneratorResult(
        schema_version=1,
        request_id="11111111-1111-4111-8111-111111111111",
        generator_version="fixture",
        status="succeeded" if pushed else "succeeded_publish_pending",
        provider_request_started=True,
        generation_id="generation-fixture",
        operation="story",
        cat_identity=None,
        created_at_utc=datetime(2026, 8, 3, 10, tzinfo=timezone.utc).isoformat(),
        story_volume=1,
        story_title="Band Eins",
        artifacts=(
            GeneratorArtifact(
                kind="image",
                local_path="/private/image.png",
                repo_path=None,
                sha256=str(record["sha256"]),
                bytes=manifest_bytes if artifact_bytes is None else artifact_bytes,
            ),
        ),
        publication=GeneratorPublication(
            repository_updated=pushed,
            commit_sha=commit_sha if pushed else "",
            push_status="pushed" if pushed else "failed",
        ),
        warnings=(),
    )


def test_only_pushed_result_is_confirmed_by_original_manifest_hash(tmp_path: Path) -> None:
    archive, manifest_record = _archive(tmp_path)
    revision = _git(archive, "rev-parse", "refs/remotes/origin/main")
    pending_catalog = WirtelprimpfCatalog(
        archive,
        tmp_path / "pending" / "catalog.sqlite3",
    )

    assert pending_catalog.confirm_result(_result(manifest_record, pushed=False)) is None
    assert pending_catalog.record_count() == 0

    pushed_catalog = WirtelprimpfCatalog(
        archive,
        tmp_path / "pushed" / "catalog.sqlite3",
    )
    confirmed = pushed_catalog.confirm_result(
        _result(manifest_record, pushed=True, commit_sha=revision)
    )

    assert confirmed is not None
    assert confirmed.original_sha256 == manifest_record["sha256"]
    assert confirmed.original_bytes == len(ORIGINAL)
    assert confirmed.full_story_sha256 == hashlib.sha256(FULL).hexdigest()
    assert confirmed.full_story_bytes == len(FULL)

    volume = pushed_catalog.story_volumes()[0]
    assert volume.full_story_sha256 == hashlib.sha256(FULL).hexdigest()
    assert volume.full_story_bytes == len(FULL)


def test_pushed_result_requires_exact_remote_revision(tmp_path: Path) -> None:
    archive, manifest_record = _archive(tmp_path)
    catalog = WirtelprimpfCatalog(archive, tmp_path / "catalog" / "catalog.sqlite3")

    with pytest.raises(CatalogValidationError, match="revision"):
        catalog.confirm_result(_result(manifest_record, pushed=True, commit_sha="a" * 40))


def test_pushed_result_requires_exact_original_byte_count(tmp_path: Path) -> None:
    archive, manifest_record = _archive(tmp_path)
    revision = _git(archive, "rev-parse", "refs/remotes/origin/main")
    catalog = WirtelprimpfCatalog(archive, tmp_path / "catalog" / "catalog.sqlite3")

    with pytest.raises(CatalogValidationError, match="uniquely"):
        catalog.confirm_result(
            _result(
                manifest_record,
                pushed=True,
                commit_sha=revision,
                artifact_bytes=len(ORIGINAL) + 1,
            )
        )


@pytest.mark.parametrize("mapping", ["missing", "multiple"])
def test_story_record_requires_one_canonical_story_document(
    tmp_path: Path,
    mapping: str,
) -> None:
    archive, _manifest_record = _archive(tmp_path)
    story_root = archive / "Wirtelprimpf"
    if mapping == "missing":
        (story_root / "Wirtelprimpf_Story_I.md").write_text(
            "# Band Eins\n\n## 2026-08-03 12:34:57\n\nAndere Geschichte.\n",
            encoding="utf-8",
        )
    else:
        (story_root / str(_record()["story_part_path"])).write_text(
            PART.decode() + "\n## 2026-08-03 12:34:57\n\nZweiter Teil.\n",
            encoding="utf-8",
        )
        (story_root / "Wirtelprimpf_Story_II.md").write_text(
            "# Band Zwei\n\n## 2026-08-03 12:34:57\n\nZweiter Teil.\n",
            encoding="utf-8",
        )
    _git(archive, "add", "Wirtelprimpf")
    _git(
        archive,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "commit.gpgSign=false",
        "commit",
        "--quiet",
        "-m",
        f"{mapping} story mapping",
    )
    _git(archive, "update-ref", "refs/remotes/origin/main", "HEAD")
    catalog = WirtelprimpfCatalog(archive, tmp_path / "catalog" / "catalog.sqlite3")

    rebuilt = catalog.rebuild()

    assert rebuilt.indexed == 0
    assert rebuilt.skipped == 1
    assert catalog.record_count() == 0


def test_release_only_archive_rejects_tracked_image_blob(tmp_path: Path) -> None:
    archive, _manifest_record = _archive(tmp_path)
    image = archive / "Wirtelprimpf" / "forbidden.png"
    image.write_bytes(ORIGINAL)
    _git(archive, "add", str(image.relative_to(archive)))
    _git(
        archive,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "commit.gpgSign=false",
        "commit",
        "--quiet",
        "-m",
        "forbidden image",
    )
    _git(archive, "update-ref", "refs/remotes/origin/main", "HEAD")
    catalog = WirtelprimpfCatalog(archive, tmp_path / "private" / "catalog.sqlite3")

    with pytest.raises(CatalogValidationError, match="tracks image blobs"):
        catalog.rebuild()


def test_asset_mime_mismatch_is_rejected(tmp_path: Path) -> None:
    archive, _manifest_record = _archive(tmp_path)
    catalog = WirtelprimpfCatalog(
        archive,
        tmp_path / "private" / "catalog.sqlite3",
        asset_loader=lambda _url, _limit: (WEBP, "text/html"),
    )
    catalog.rebuild()
    record = catalog.random_normal_image(rng=__import__("random").Random(1))
    assert record is not None

    with pytest.raises(CatalogValidationError, match="MIME type mismatch"):
        catalog.read_verified_image(record, max_bytes=len(WEBP))


def test_release_redirect_rejects_non_github_asset_host() -> None:
    handler = _SafeReleaseRedirect()

    with pytest.raises(CatalogValidationError, match="redirect is not allowed"):
        handler.redirect_request(
            Request("https://github.com/source"),
            BytesIO(),
            302,
            "Found",
            HTTPMessage(),
            "https://evil.invalid/stolen",
        )
