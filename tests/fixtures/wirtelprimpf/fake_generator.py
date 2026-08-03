from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys


IMAGE_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAFklEQVR4nGP8//8/AwMDEwMDAwMDAwAkBgMB/DXemwAAAABJRU5ErkJggg=="
)
STORY_BYTES = b"# Fixture story\n\nMorticia und Gomez testen den Vertrag.\n"
STORY_PROMPT_BYTES = b"Fixture prompt\n"
SECRET_PROMPT_BYTES = b"Secret agent prompt\n"


def _fixture_root() -> Path:
    root = Path(os.environ["WIRTELPRIMPF_CONTRACT_FIXTURE_ROOT"])
    if not root.is_absolute() or not root.is_dir():
        raise ValueError("fixture root is unavailable")
    return root


def _load_json(path: Path) -> dict[str, object]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("fixture must be an object")
    return value


def _artifact_bytes(operation: str, kind: str) -> bytes:
    if kind == "image":
        return IMAGE_BYTES
    if kind == "story" and operation == "story":
        return STORY_BYTES
    if kind == "prompt":
        return STORY_PROMPT_BYTES if operation == "story" else SECRET_PROMPT_BYTES
    raise ValueError("unsupported fixture artifact")


def _write_private_json(path: Path, value: dict[str, object]) -> None:
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    path.chmod(0o600)


def _published_revision() -> str:
    repository = Path(os.environ["WIRTELPRIMPF_REPO_PATH"])
    git = shutil.which("git", path=os.defpath)
    if git is None or not repository.is_absolute():
        raise ValueError("fixture publication repository is unavailable")
    completed = subprocess.run(
        [git, "-C", str(repository), "rev-parse", "--verify", "refs/remotes/origin/main"],
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={},
        shell=False,
        text=True,
    )
    revision = completed.stdout.strip()
    if len(revision) != 40 or any(character not in "0123456789abcdef" for character in revision):
        raise ValueError("fixture publication revision is invalid")
    return revision


def _run_contract(request_path: Path, result_path: Path) -> None:
    request = _load_json(request_path)
    operation = request.get("operation")
    if operation not in {"story", "secret_agent"}:
        raise ValueError("unsupported fixture operation")
    fixture_name = (
        "story-success-v1.json"
        if operation == "story"
        else "secret-agent-success-v1.json"
    )
    result = _load_json(_fixture_root() / fixture_name)
    if result.get("request_id") != request.get("request_id"):
        raise ValueError("fixture request_id mismatch")
    if operation == "secret_agent" and result.get("cat_identity") != request.get(
        "secret_agent_cat"
    ):
        raise ValueError("fixture cat mismatch")
    if operation == "story" and request.get("publish") is True:
        result["publication"] = {
            "commit_sha": _published_revision(),
            "push_status": "pushed",
            "repository_updated": True,
        }
    local_root = Path(os.environ["WIRTELPRIMPF_LOCAL_OUTDIR"])
    if not local_root.is_absolute():
        raise ValueError("local output root must be absolute")
    artifact_root = local_root / (
        "story" if operation == "story" else "secret-agents"
    )
    artifact_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    artifacts = result.get("artifacts")
    if not isinstance(artifacts, list):
        raise ValueError("fixture artifacts are invalid")
    metadata_artifacts: list[dict[str, object]] = []
    image_path: Path | None = None
    for artifact in artifacts:
        if not isinstance(artifact, dict):
            raise ValueError("fixture artifact is invalid")
        kind = artifact.get("kind")
        if not isinstance(kind, str):
            raise ValueError("fixture artifact kind is invalid")
        suffix = {"image": ".png", "prompt": ".txt", "story": ".md"}[kind]
        data = _artifact_bytes(operation, kind)
        path = artifact_root / f"{kind}{suffix}"
        path.write_bytes(data)
        path.chmod(0o600)
        if kind == "image":
            image_path = path
        artifact["local_path"] = str(path)
        artifact["sha256"] = hashlib.sha256(data).hexdigest()
        artifact["bytes"] = len(data)
        metadata_artifact = dict(artifact)
        metadata_artifact["local_path"] = path.name
        metadata_artifacts.append(metadata_artifact)
    if image_path is None:
        raise ValueError("fixture result has no image")
    metadata = {
        "schema_version": result["schema_version"],
        "generation_id": result["generation_id"],
        "request_id": result["request_id"],
        "created_at_utc": result["created_at_utc"],
        "operation": result["operation"],
        "cat_identity": result["cat_identity"],
        "story_volume": result["story_volume"],
        "artifacts": metadata_artifacts,
        "publication": result["publication"],
    }
    _write_private_json(image_path.with_name(f"{image_path.stem}.meta.json"), metadata)
    _write_private_json(result_path, result)


def main() -> int:
    arguments = sys.argv[1:]
    if arguments == ["--contract-capabilities", "--json"]:
        capabilities = _load_json(
            _fixture_root() / "contract-capabilities-v1.json"
        )
        print(json.dumps(capabilities, ensure_ascii=False, sort_keys=True))
        return 0
    if len(arguments) == 4 and arguments[0] == "--request-file" and arguments[2] == "--result-file":
        _run_contract(Path(arguments[1]), Path(arguments[3]))
        return 0
    raise ValueError("unsupported fixture generator arguments")


if __name__ == "__main__":
    raise SystemExit(main())
