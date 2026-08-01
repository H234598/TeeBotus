from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from TeeBotus.runtime.events import IncomingLocation

_MAX_LOCATION_TEXT_CHARS = 512


def location_from_mapping(value: object, *, source: str) -> IncomingLocation | None:
    if not isinstance(value, Mapping):
        return None
    latitude = value.get("latitude", value.get("lat"))
    longitude = value.get("longitude", value.get("lon", value.get("lng")))
    accuracy = value.get("horizontal_accuracy", value.get("accuracy"))
    return _validated_location(latitude, longitude, accuracy, source=source)


def location_from_geo_uri(value: object, *, source: str) -> IncomingLocation | None:
    text = str(value or "")
    if len(text) > _MAX_LOCATION_TEXT_CHARS:
        return None
    text = text.strip()
    if not text.casefold().startswith("geo:"):
        return None
    coordinate_text, *parameters = text[4:].split(";")
    parts = [part.strip() for part in coordinate_text.split(",")]
    if len(parts) < 2:
        return None
    accuracy: object = None
    for parameter in parameters:
        key, separator, raw_value = parameter.partition("=")
        if separator and key.strip().casefold() == "u":
            accuracy = raw_value.strip()
            break
    return _validated_location(parts[0], parts[1], accuracy, source=source)


def location_from_text(value: object, *, source: str) -> IncomingLocation | None:
    text = str(value or "")
    if len(text) > _MAX_LOCATION_TEXT_CHARS:
        return None
    text = text.strip()
    if not text:
        return None
    location = location_from_geo_uri(text, source=source)
    if location is not None:
        return location
    parts = [part.strip() for part in text.split(",")]
    if len(parts) != 2:
        return None
    return _validated_location(parts[0], parts[1], None, source=source)


def _validated_location(
    latitude: Any,
    longitude: Any,
    accuracy: Any,
    *,
    source: str,
) -> IncomingLocation | None:
    try:
        latitude_value = float(latitude)
        longitude_value = float(longitude)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(latitude_value) or not math.isfinite(longitude_value):
        return None
    if not -90.0 <= latitude_value <= 90.0 or not -180.0 <= longitude_value <= 180.0:
        return None
    accuracy_value: float | None = None
    if accuracy not in (None, ""):
        try:
            parsed_accuracy = float(accuracy)
        except (TypeError, ValueError):
            parsed_accuracy = -1.0
        if math.isfinite(parsed_accuracy) and parsed_accuracy >= 0.0:
            accuracy_value = parsed_accuracy
    return IncomingLocation(
        latitude=latitude_value,
        longitude=longitude_value,
        accuracy_meters=accuracy_value,
        source=str(source or "").strip()[:80],
    )


__all__ = ["location_from_geo_uri", "location_from_mapping", "location_from_text"]
