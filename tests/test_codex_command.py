from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from TeeBotus.runtime.accounts import INSTANCE_STATE_ACCOUNT_ID, AccountStore, StaticSecretProvider
from TeeBotus.runtime.codex_command import (
    _CodexSessionInfo,
    _running_codex_session_ids,
    execute_codex_admin_command,
    parse_codex_admin_command,
    resolve_codex_session_target,
)


def provider() -> StaticSecretProvider:
    return StaticSecretProvider(b"c" * 32)


def test_parse_codex_command_supports_default_bracket_and_known_positional() -> None:
    default = parse_codex_admin_command("/codex mach weiter")
    bracket = parse_codex_admin_command("/codex [Projekt A] [/tmp/repo-a] pruefe status")
    positional = parse_codex_admin_command("/codex ProjektA repo-a teste", (("ProjektA", "/tmp/repo-a"),))
    status = parse_codex_admin_command("/codex")
    spawn = parse_codex_admin_command("/codex spawn pruefe Bauplan")

    assert default is not None
    assert default.prompt == "mach weiter"
    assert default.action == "resume"
    assert default.project_filter == ""
    assert default.repo_filter == ""
    assert bracket is not None
    assert bracket.project_filter == "Projekt A"
    assert bracket.repo_filter == "/tmp/repo-a"
    assert bracket.prompt == "pruefe status"
    assert positional is not None
    assert positional.project_filter == "ProjektA"
    assert positional.repo_filter == "repo-a"
    assert positional.prompt == "teste"
    assert status is not None
    assert status.action == "status"
    assert status.prompt == ""
    assert spawn is not None
    assert spawn.action == "spawn"
    assert spawn.prompt == "pruefe Bauplan"


def test_resolve_codex_session_target_uses_latest_session_for_latest_history_repo(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo-a"
    repo_b = tmp_path / "repo-b"
    repo_a.mkdir()
    repo_b.mkdir()
    session_root = tmp_path / ".codex" / "sessions"
    old_session = _write_session(session_root, "11111111-1111-1111-1111-111111111111", repo_a, mtime=10)
    new_session = _write_session(session_root, "22222222-2222-2222-2222-222222222222", repo_b, mtime=20)
    store = AccountStore(tmp_path / "accounts", "Depressionsbot", provider())
    store.write_codex_history_outbox(
        INSTANCE_STATE_ACCOUNT_ID,
        [
            _history_item("hist-a", "ProjektA", repo_a, old_session, "2026-06-19T12:00:00+00:00"),
            _history_item("hist-b", "ProjektB", repo_b, new_session, "2026-06-19T13:00:00+00:00"),
        ],
    )

    target = resolve_codex_session_target(store, project_root=repo_a, session_roots=(session_root,))

    assert target is not None
    assert target.session_id == "22222222-2222-2222-2222-222222222222"
    assert target.repo_root == str(repo_b)
    assert target.codex_home == str(tmp_path / ".codex")


def test_resolve_codex_session_target_honors_explicit_filters_without_history(tmp_path: Path) -> None:
    current_repo = tmp_path / "current-repo"
    target_repo = tmp_path / "target-repo"
    current_repo.mkdir()
    target_repo.mkdir()
    session_root = tmp_path / ".codex" / "sessions"
    _write_session(session_root, "33333333-3333-3333-3333-333333333333", target_repo, mtime=10)
    _write_session(session_root, "44444444-4444-4444-4444-444444444444", current_repo, mtime=20)
    store = AccountStore(tmp_path / "accounts", "Depressionsbot", provider())

    target = resolve_codex_session_target(
        store,
        project_root=current_repo,
        project_filter="target-repo",
        repo_filter="target-repo",
        session_roots=(session_root,),
    )

    assert target is not None
    assert target.session_id == "33333333-3333-3333-3333-333333333333"
    assert target.repo_root == str(target_repo)


def test_resolve_codex_session_target_rejects_history_session_from_other_repo(tmp_path: Path) -> None:
    current_repo = tmp_path / "current-repo"
    target_repo = tmp_path / "target-repo"
    current_repo.mkdir()
    target_repo.mkdir()
    session_root = tmp_path / ".codex" / "sessions"
    current_session = _write_session(session_root, "55555555-5555-5555-5555-555555555555", current_repo, mtime=20)
    store = AccountStore(tmp_path / "accounts", "Depressionsbot", provider())
    store.write_codex_history_outbox(
        INSTANCE_STATE_ACCOUNT_ID,
        [_history_item("hist", "target-repo", target_repo, current_session, "2026-06-19T12:00:00+00:00")],
    )

    target = resolve_codex_session_target(
        store,
        project_root=current_repo,
        project_filter="target-repo",
        repo_filter="target-repo",
        session_roots=(session_root,),
    )

    assert target is None


def test_execute_codex_admin_command_resumes_selected_session_via_stdin(tmp_path: Path, monkeypatch) -> None:
    repo_a = tmp_path / "repo-a"
    repo_b = tmp_path / "repo-b"
    repo_a.mkdir()
    repo_b.mkdir()
    session_root = tmp_path / ".codex" / "sessions"
    session_a = _write_session(session_root, "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", repo_a, mtime=10)
    session_b = _write_session(session_root, "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb", repo_b, mtime=20)
    store = AccountStore(tmp_path / "accounts", "Depressionsbot", provider())
    store.write_codex_history_outbox(
        INSTANCE_STATE_ACCOUNT_ID,
        [
            _history_item("hist-a", "ProjektA", repo_a, session_a, "2026-06-19T12:00:00+00:00"),
            _history_item("hist-b", "ProjektB", repo_b, session_b, "2026-06-19T13:00:00+00:00"),
        ],
    )
    monkeypatch.setattr("TeeBotus.runtime.codex_command.shutil.which", lambda _name: "/usr/bin/codex")
    calls: list[dict[str, object]] = []

    def runner(args, **kwargs):
        calls.append({"args": args, **kwargs})
        return subprocess.CompletedProcess(args, 0, stdout="fertig", stderr="")

    result = execute_codex_admin_command(
        store,
        enabled=True,
        instance_name="Depressionsbot",
        text="/codex [ProjektA] [repo-a] mach bitte weiter",
        project_root=repo_b,
        session_roots=(session_root,),
        runner=runner,
    )

    assert result.ok
    assert result.target is not None
    assert result.target.session_id == "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    assert "fertig" in result.text
    assert calls[0]["args"] == ["codex", "exec", "resume", "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "-"]
    assert calls[0]["cwd"] == str(repo_a)
    assert calls[0]["input"] == "mach bitte weiter"
    assert calls[0]["env"]["CODEX_HOME"] == str(tmp_path / ".codex")  # type: ignore[index]


def test_execute_codex_admin_command_reports_switch_status_without_cli(tmp_path: Path) -> None:
    repo = tmp_path / "TeeBotus"
    repo.mkdir()
    session_root = tmp_path / ".codex-agents" / "a1" / "sessions"
    _write_session(session_root, "dddddddd-dddd-dddd-dddd-dddddddddddd", repo, mtime=30)
    store = AccountStore(tmp_path / "accounts", "Depressionsbot", provider())
    store.write_codex_history_outbox(
        INSTANCE_STATE_ACCOUNT_ID,
        [_history_item("hist-d", "TeeBotus", repo, session_root / "dummy.jsonl", "2026-06-19T14:00:00+00:00")],
    )

    result = execute_codex_admin_command(
        store,
        enabled=True,
        instance_name="Depressionsbot",
        text="/codex",
        project_root=repo,
        session_roots=(tmp_path / ".codex-agents",),
        executable="/definitely/not/codex",
    )

    assert result.ok
    assert "Codex-Schalter" in result.text
    assert "Sessions: 1 gefunden" in result.text
    assert "Agent-Sessions: 1" in result.text
    assert "dddddddd-dddd-dddd-dddd-dddddddddddd" in result.text
    assert "/codex spawn [Auftrag]" in result.text


def test_codex_switch_status_lists_all_running_and_only_five_latest_idle_sessions(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = tmp_path / "TeeBotus"
    repo.mkdir()
    session_root = tmp_path / ".codex-agents" / "a1" / "sessions"
    session_ids = [f"{index:08d}-1111-2222-3333-{index:012d}" for index in range(1, 11)]
    for index, session_id in enumerate(session_ids, start=1):
        _write_session(session_root, session_id, repo, mtime=index)
    monkeypatch.setattr(
        "TeeBotus.runtime.codex_command._running_codex_session_ids",
        lambda _sessions: frozenset(session_ids[:3]),
        raising=False,
    )
    store = AccountStore(tmp_path / "accounts", "Depressionsbot", provider())

    result = execute_codex_admin_command(
        store,
        enabled=True,
        instance_name="Depressionsbot",
        text="/codex",
        project_root=repo,
        session_roots=(session_root,),
    )

    assert result.ok
    assert "Laufende Sessions: 3" in result.text
    assert "Ruhende Sessions: 7 (letzte 5)" in result.text
    for session_id in session_ids[:3]:
        assert session_id in result.text
    for session_id in session_ids[5:]:
        assert session_id in result.text
    for session_id in session_ids[3:5]:
        assert session_id not in result.text


def test_running_codex_process_with_exact_session_id_does_not_mark_latest_sibling(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    codex_home = tmp_path / ".codex"
    repo.mkdir()
    (codex_home / "sessions").mkdir(parents=True)
    old_id = "11111111-1111-1111-1111-111111111111"
    latest_id = "22222222-2222-2222-2222-222222222222"
    sessions = (
        _CodexSessionInfo(old_id, str(repo), str(codex_home), codex_home / "sessions" / "old.jsonl", 1),
        _CodexSessionInfo(latest_id, str(repo), str(codex_home), codex_home / "sessions" / "latest.jsonl", 2),
    )
    process_dir = tmp_path / "proc" / "123"
    process_dir.mkdir(parents=True)
    (process_dir / "cmdline").write_bytes(f"/usr/bin/codex\0exec\0resume\0{old_id}\0".encode())
    (process_dir / "environ").write_bytes(f"CODEX_HOME={codex_home}\0HOME={tmp_path}\0".encode())
    (process_dir / "cwd").symlink_to(repo)

    running = _running_codex_session_ids(sessions, proc_root=tmp_path / "proc")

    assert running == frozenset({old_id})


def test_execute_codex_admin_command_spawns_new_agent_home_with_goal_prompt(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "TeeBotus"
    repo.mkdir()
    agents_root = tmp_path / ".codex-agents"
    (agents_root / "a1" / "sessions").mkdir(parents=True)
    store = AccountStore(tmp_path / "accounts", "Depressionsbot", provider())
    monkeypatch.setattr("TeeBotus.runtime.codex_command.shutil.which", lambda _name: "/usr/bin/codex")
    calls: list[dict[str, object]] = []

    def runner(args, **kwargs):
        calls.append({"args": args, **kwargs})
        codex_home = agents_root / "a2"
        _write_session(codex_home / "sessions", "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee", repo, mtime=40)
        return subprocess.CompletedProcess(args, 0, stdout="spawn fertig", stderr="")

    result = execute_codex_admin_command(
        store,
        enabled=True,
        instance_name="Depressionsbot",
        text="/codex spawn suche naechsten kleinen Logikfehler",
        project_root=repo,
        session_roots=(agents_root,),
        runner=runner,
    )

    assert result.ok
    assert result.target is not None
    assert result.target.session_id == "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
    assert result.target.codex_home == str(agents_root / "a2")
    assert calls[0]["args"][:4] == ["tmux", "new-session", "-d", "-s"]
    assert calls[0]["args"][4] == "teebotus-codex-depressionsbot-a2"
    assert calls[0]["cwd"] == str(repo)
    assert calls[0]["input"] is None
    assert f"export CODEX_HOME={agents_root / 'a2'}" in calls[0]["args"][-1]
    assert "--no-alt-screen" in calls[0]["args"][-1]
    prompt_text = (agents_root / "a2" / "spawn_prompt.txt").read_text(encoding="utf-8")
    assert "/goal Entwickle und finde Logikfehler." in prompt_text
    assert "Bauplaene!" in prompt_text
    assert "suche naechsten kleinen Logikfehler" in prompt_text
    assert "tmux: teebotus-codex-depressionsbot-a2" in result.text
    assert "spawn fertig" in result.text


def test_execute_codex_admin_command_is_disabled_by_default(tmp_path: Path, monkeypatch) -> None:
    store = AccountStore(tmp_path / "accounts", "Depressionsbot", provider())
    calls: list[object] = []
    monkeypatch.setattr(
        "TeeBotus.runtime.codex_command._known_targets",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("disabled command resolved session targets")),
    )

    result = execute_codex_admin_command(
        store,
        instance_name="Depressionsbot",
        text="/codex fuehre nichts aus",
        project_root=tmp_path,
        runner=lambda *args, **kwargs: calls.append((args, kwargs)),
    )

    assert result.status == "disabled"
    assert calls == []


def _write_session(root: Path, session_id: str, cwd: Path, *, mtime: int) -> Path:
    path = root / "2026" / "06" / "19" / f"rollout-2026-06-19T12-00-00-{session_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "timestamp": "2026-06-19T12:00:00Z",
                "type": "session_meta",
                "payload": {"id": session_id, "cwd": str(cwd)},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    os.utime(path, (mtime, mtime))
    return path


def _history_item(item_id: str, repo_name: str, repo_root: Path, session_path: Path, timestamp: str) -> dict[str, object]:
    session_id = session_path.stem.rsplit("-", maxsplit=5)
    return {
        "id": item_id,
        "created_at": timestamp,
        "updated_at": timestamp,
        "project": {"repo_name": repo_name, "repo_root": str(repo_root), "remote_url": ""},
        "codex": {"session_id": "-".join(session_id[-5:])},
        "summary": {"title": item_id, "markdown": "# test"},
    }
