from __future__ import annotations

from pathlib import Path
from typing import Any

from .core.program_history import build_program_history_reply
from .instructions import BotInstructions, render_template

DEFAULT_INSTRUCTIONS = BotInstructions()
HELP_TEXT = DEFAULT_INSTRUCTIONS.help_text()
ADMIN_FORBIDDEN_TEXT = "Verboten."
HISTORY_PREFILTER_MAX_CHARS = 4096
HISTORY_COMMAND_MAX_CHARS = 64
ADMIN_HELP_COMMANDS = frozenset(
    {
        "/admin-befehle",
        "/adminbefehle",
        "/admin_hilfe",
        "/adminhilfe",
        "/admin-help",
        "/adminhelp",
    }
)


def build_reply(
    message: dict[str, Any],
    instructions: BotInstructions | None = None,
    include_fallback: bool = True,
    project_root: Path | None = None,
    include_admin_help: bool = False,
) -> str | None:
    instructions = instructions or DEFAULT_INSTRUCTIONS
    text = str(message.get("text") or "").strip()
    if not text:
        return None

    command = _normalize_command(text)
    if command == "/start":
        return render_template(instructions.start, message, text)
    if command == "/help":
        return instructions.help_text()
    if command in ADMIN_HELP_COMMANDS:
        if include_admin_help:
            return instructions.admin_help_text()
        return ADMIN_FORBIDDEN_TEXT
    if command == "/chatid":
        chat_id = message.get("chat", {}).get("id")
        template = instructions.chatid if chat_id is not None else instructions.chatid_missing
        return render_template(template, message, text)
    if is_program_history_request(text):
        return build_program_history_reply(project_root)
    if command in instructions.commands:
        return render_template(instructions.commands[command], message, text)
    if text.startswith("/"):
        return render_template(instructions.unknown_command, message, text)

    text_key = text.casefold()
    if text_key in instructions.text_replies:
        return render_template(instructions.text_replies[text_key], message, text)

    for needle, reply in instructions.contains_replies.items():
        if needle in text_key:
            return render_template(reply, message, text)

    if include_fallback and instructions.echo_enabled:
        return f"{instructions.echo_prefix}{text}"
    return None


def should_use_openai(message: dict[str, Any], instructions: BotInstructions | None = None) -> bool:
    instructions = instructions or DEFAULT_INSTRUCTIONS
    text = str(message.get("text") or "").strip()
    if not text or text.startswith("/"):
        return False
    return instructions.text_llm_enabled() and build_reply(message, instructions, include_fallback=False) is None


def is_program_history_request(text: str) -> bool:
    command = _normalize_command(str(text or "")[:HISTORY_COMMAND_MAX_CHARS])
    return command in {"/history", "/programmhistorie", "/commits", "/changelog", "/neuigkeiten"}


def is_program_history_candidate(text: str) -> bool:
    """Cheap topic gate. Semantic routing remains one typed model decision."""
    if is_program_history_request(text):
        return False
    tokens = _history_tokens(text)
    if any(token.startswith(("commit", "comitt", "release", "changelog", "releaselog")) for token in tokens):
        return True
    if any(token.startswith(("programmhistor", "programhistor")) for token in tokens):
        return True

    product_topic = any(token in {"bot", "teebotus", "github", "repo", "repository", "programm", "program"} for token in tokens)
    change_topic = any(token.startswith(("neu", "feature", "funktion", "aender", "ander", "histor", "update")) for token in tokens)
    if product_topic and change_topic:
        return True
    return any(
        token.startswith(("programm", "program"))
        and any(fragment in token for fragment in ("aender", "ander", "histor", "update"))
        for token in tokens
    )


def _normalize_command(text: str) -> str:
    if not text.strip():
        return ""
    command = text.split(maxsplit=1)[0].lower()
    if "@" in command:
        command = command.split("@", maxsplit=1)[0]
    return command


def is_admin_help_request(text: str) -> bool:
    return _normalize_command(str(text or "").strip()) in ADMIN_HELP_COMMANDS


def _history_tokens(text: str) -> tuple[str, ...]:
    normalized = (
        str(text or "")[:HISTORY_PREFILTER_MAX_CHARS]
        .casefold()
        .replace("ä", "ae")
        .replace("ö", "oe")
        .replace("ü", "ue")
        .replace("ß", "ss")
    )
    return tuple("".join(char if char.isalnum() else " " for char in normalized).split())
