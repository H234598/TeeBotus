from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from TeeBotus.adapters.telegram import send_telegram_actions, telegram_message_to_event
from TeeBotus.adapters.telegram_runtime import TelegramAPI
from TeeBotus.runtime.actions import MessageButton, SendPhoto, SendText


PNG_BYTES = b"\x89PNG\r\n\x1a\nphoto"


def test_send_photo_uses_photo_transport_with_protection_and_reply() -> None:
    class RecordingAPI:
        def __init__(self) -> None:
            self.calls: list[tuple[object, ...]] = []

        def send_photo(self, chat_id: str, data: bytes, filename: str, content_type: str, **kwargs: object) -> int:
            self.calls.append((chat_id, data, filename, content_type, kwargs))
            return 77

        def send_document(self, *_args: object, **_kwargs: object) -> int:
            raise AssertionError("SendPhoto must not degrade while send_photo is available")

    api = RecordingAPI()
    sent = send_telegram_actions(
        api,
        [
            SendPhoto(
                "123",
                PNG_BYTES,
                filename="agent.png",
                caption="Geheimagent",
                protect_content=True,
                has_spoiler=True,
                disable_notification=True,
                reply_to_ref="91",
            )
        ],
    )

    assert sent == [77]
    assert api.calls == [
        (
            "123",
            PNG_BYTES,
            "agent.png",
            "image/png",
            {
                "caption": "Geheimagent",
                "protect_content": True,
                "has_spoiler": True,
                "disable_notification": True,
                "reply_parameters": '{"message_id":91}',
            },
        )
    ]


def test_callback_data_over_64_utf8_bytes_is_rejected() -> None:
    class API:
        def send_message(self, _chat_id: str, _text: str, **_kwargs: object) -> int:
            raise AssertionError("invalid callback data must fail before sending")

    with pytest.raises(ValueError, match="exceeds 64 UTF-8 bytes"):
        send_telegram_actions(
            API(),
            [SendText("123", "Auswahl", buttons=(MessageButton("Zu lang", "ä" * 33),))],
        )


def test_callback_event_id_uses_callback_query_id() -> None:
    update = {
        "callback_query": {
            "id": "opaque-callback-991",
            "from": {"id": 456, "first_name": "Ada"},
            "data": "wp1:token",
            "message": {
                "message_id": 99,
                "chat": {"id": 123, "type": "private"},
                "text": "Bitte waehlen",
            },
        }
    }

    event = telegram_message_to_event(update=update, instance="WirtelprimpfBot", adapter_slot=1)

    assert event is not None
    assert event.event_id == "telegram:callback:opaque-callback-991"
    assert event.message_ref == "99"


def test_telegram_api_send_photo_serializes_supported_fields() -> None:
    api = TelegramAPI("telegram-token")
    with patch.object(
        api,
        "request_multipart",
        return_value={"ok": True, "result": {"message_id": 81}},
    ) as request:
        result = api.send_photo(
            123,
            PNG_BYTES,
            "agent.png",
            "image/png",
            caption="Miau",
            protect_content=True,
            has_spoiler=True,
            disable_notification=True,
            reply_parameters='{"message_id":12}',
        )

    assert result == 81
    request.assert_called_once_with(
        "sendPhoto",
        {
            "chat_id": 123,
            "caption": "Miau",
            "protect_content": "true",
            "has_spoiler": "true",
            "disable_notification": "true",
            "reply_parameters": '{"message_id":12}',
        },
        [("photo", "agent.png", "image/png", PNG_BYTES)],
    )


def test_set_my_commands_serializes_validated_commands() -> None:
    api = TelegramAPI("telegram-token")
    with patch.object(api, "request", return_value={"ok": True, "result": True}) as request:
        api.set_my_commands((("start", "Bot starten"), ("geheimagent", "Geheimagent anfordern")))

    request.assert_called_once_with(
        "setMyCommands",
        {
            "commands": json.dumps(
                [
                    {"command": "start", "description": "Bot starten"},
                    {"command": "geheimagent", "description": "Geheimagent anfordern"},
                ],
                ensure_ascii=False,
                separators=(",", ":"),
            )
        },
    )


@pytest.mark.parametrize(
    ("commands", "message"),
    [
        ((('/start', "Start"),), "invalid Telegram command"),
        ((('start', "Start"), ('start', "Noch einmal")), "duplicate Telegram command"),
        (tuple((f"c{index}", "Beschreibung") for index in range(101)), "at most 100"),
    ],
)
def test_set_my_commands_rejects_invalid_command_sets(
    commands: tuple[tuple[str, str], ...],
    message: str,
) -> None:
    api = TelegramAPI("telegram-token")

    with pytest.raises(ValueError, match=message):
        api.set_my_commands(commands)
