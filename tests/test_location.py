from __future__ import annotations

from TeeBotus.runtime.events import IncomingEvent, IncomingLocation
from TeeBotus.runtime.location import location_from_mapping, location_from_text


def test_location_text_rejects_oversized_input() -> None:
    value = "geo:52.520008,13.404954" + (" " * 4096)

    assert location_from_text(value, source="signal_text") is None


def test_location_mapping_rejects_nonfinite_and_out_of_range_values() -> None:
    assert location_from_mapping({"latitude": "nan", "longitude": 13}, source="native") is None
    assert location_from_mapping({"latitude": 91, "longitude": 13}, source="native") is None
    assert location_from_mapping({"latitude": 52, "longitude": 181}, source="native") is None


def test_incoming_event_copy_preserves_location() -> None:
    location = IncomingLocation(52.520008, 13.404954, 8.5, "telegram_native")
    event = IncomingEvent(
        event_id="telegram:7",
        instance="Demo",
        channel="telegram",
        adapter_slot=1,
        identity_key="telegram:user:99",
        chat_id="42",
        chat_type="private",
        sender_id="99",
        text="",
        message_ref="7",
        location=location,
    )

    assert event.with_account("account-1").location == location
    assert event.with_attachments(()).location == location
    assert event.with_link_previews(()).location == location
    assert event.with_reply_to_text("Bezug").location == location
    assert event.with_reply_to_bot(True).location == location
