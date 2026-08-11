from __future__ import annotations

import json
from pathlib import Path

import pytest

from TeeBotus.runtime.proactive_scheduler_config import main


def test_scheduler_config_cli_writes_and_reads_typed_config(tmp_path: Path, capsys) -> None:
    path = tmp_path / "scheduler.json"

    assert main(["--path", str(path), "--values-json", '{"schema_version":1,"worker_count":2}']) == 0
    written = json.loads(capsys.readouterr().out)
    assert written["worker_count"] == 2
    assert main(["--path", str(path), "--show"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["source"] == "central"
    assert shown["worker_count"] == 2


def test_scheduler_config_cli_rejects_duplicate_json_keys_without_writing(tmp_path: Path) -> None:
    path = tmp_path / "scheduler.json"

    with pytest.raises(SystemExit) as error:
        main(["--path", str(path), "--values-json", '{"worker_count":2,"worker_count":3}'])

    assert error.value.code == 2
    assert not path.exists()
