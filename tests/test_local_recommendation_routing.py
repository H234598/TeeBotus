from __future__ import annotations

import io
import json
from typing import Any

import pytest

from TeeBotus.runtime.events import IncomingLocation
from TeeBotus.runtime.local_recommendation_routing import (
    NominatimApproximateTravelTimeProvider,
    SalonTravelTimeError,
    build_default_salon_travel_time_provider,
)


class Response:
    def __init__(self, payload: object, *, content_type: str = "application/json") -> None:
        self.body = json.dumps(payload).encode("utf-8") if not isinstance(payload, bytes) else payload
        self.headers = {"Content-Type": content_type}

    def __enter__(self) -> "Response":
        self.stream = io.BytesIO(self.body)
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self, size: int = -1) -> bytes:
        return self.stream.read(size)


def test_approximate_provider_sends_only_public_destination_to_geocoder() -> None:
    requests: list[tuple[Any, float]] = []

    def opener(request: Any, *, timeout: float) -> Response:
        requests.append((request, timeout))
        return Response([{"lat": "52.521", "lon": "13.412", "display_name": "Ruhestrasse 1, Berlin, Deutschland"}])

    provider = NominatimApproximateTravelTimeProvider(opener=opener, rate_limiter=lambda: None)
    estimate = provider.estimate(
        IncomingLocation(52.52, 13.4, 8.0, "telegram_native"),
        destination_address="Ruhestrasse 1, 10115 Berlin",
        city="Berlin",
        mode="walking",
    )

    assert estimate.mode == "walking"
    assert estimate.minimum_minutes >= 1
    assert estimate.maximum_minutes > estimate.minimum_minutes
    assert estimate.distance_km > 0
    assert estimate.method == "geodesic_estimate"
    assert "OpenStreetMap" in estimate.attribution
    assert len(requests) == 1
    request, timeout = requests[0]
    assert timeout == 5.0
    assert "Ruhestrasse" in request.full_url
    assert "52.52" not in request.full_url
    assert "13.4" not in request.full_url
    assert request.headers["User-agent"].startswith("TeeBotus/")


def test_approximate_provider_reuses_bounded_destination_cache() -> None:
    calls = 0

    def opener(_request: Any, *, timeout: float) -> Response:
        nonlocal calls
        calls += 1
        assert timeout == 5.0
        return Response([{"lat": "52.521", "lon": "13.412", "display_name": "Ruhestrasse 1, Berlin"}])

    provider = NominatimApproximateTravelTimeProvider(opener=opener, rate_limiter=lambda: None)
    first = provider.estimate(
        IncomingLocation(52.52, 13.4, None, "telegram_native"),
        destination_address="Ruhestrasse 1, 10115 Berlin",
        city="Berlin",
        mode="cycling",
    )
    second = provider.estimate(
        IncomingLocation(52.50, 13.38, None, "telegram_native"),
        destination_address="Ruhestrasse 1, 10115 Berlin",
        city="Berlin",
        mode="cycling",
    )

    assert calls == 1
    assert first.distance_km != second.distance_km


def test_approximate_provider_adds_city_when_public_address_omits_it() -> None:
    requests = []

    def opener(request: Any, *, timeout: float) -> Response:
        requests.append(request)
        return Response([{"lat": "52.521", "lon": "13.412", "display_name": "Ruhestrasse 1, Berlin"}])

    provider = NominatimApproximateTravelTimeProvider(opener=opener, rate_limiter=lambda: None)
    provider.estimate(
        IncomingLocation(52.52, 13.4, None, "telegram_native"),
        destination_address="Ruhestrasse 1",
        city="Berlin",
        mode="walking",
    )

    assert "Berlin" in requests[0].full_url


@pytest.mark.parametrize(
    "payload",
    [
        [{"lat": "52.521", "lon": "13.412", "display_name": "Ruhestrasse 1, Hamburg"}],
        [{"lat": "nan", "lon": "13.412", "display_name": "Ruhestrasse 1, Berlin"}],
        [],
    ],
)
def test_approximate_provider_rejects_untrusted_geocoder_results(payload: object) -> None:
    provider = NominatimApproximateTravelTimeProvider(
        opener=lambda _request, *, timeout: Response(payload),
        rate_limiter=lambda: None,
    )

    with pytest.raises(SalonTravelTimeError):
        provider.estimate(
            IncomingLocation(52.52, 13.4, None, "telegram_native"),
            destination_address="Ruhestrasse 1, 10115 Berlin",
            city="Berlin",
            mode="driving",
        )


def test_approximate_provider_rejects_oversized_response() -> None:
    provider = NominatimApproximateTravelTimeProvider(
        opener=lambda _request, *, timeout: Response(b"[" + b" " * 70_000 + b"]"),
        rate_limiter=lambda: None,
    )

    with pytest.raises(SalonTravelTimeError, match="too large"):
        provider.estimate(
            IncomingLocation(52.52, 13.4, None, "telegram_native"),
            destination_address="Ruhestrasse 1, 10115 Berlin",
            city="Berlin",
            mode="walking",
        )


def test_default_provider_can_be_disabled_or_redirected_by_environment() -> None:
    assert build_default_salon_travel_time_provider({"TEEBOTUS_SALON_TRAVEL_ENABLED": "false"}) is None

    provider = build_default_salon_travel_time_provider(
        {
            "TEEBOTUS_SALON_TRAVEL_ENABLED": "true",
            "TEEBOTUS_SALON_GEOCODER_URL": "http://127.0.0.1:8080/geocoder",
        }
    )

    assert provider is not None
    assert provider.geocoder_url == "http://127.0.0.1:8080/geocoder"

    secure_provider = build_default_salon_travel_time_provider(
        {
            "TEEBOTUS_SALON_TRAVEL_ENABLED": "true",
            "TEEBOTUS_SALON_GEOCODER_URL": "https://geo.example/geocoder",
        }
    )

    assert secure_provider is not None
    assert secure_provider.geocoder_url == "https://geo.example/geocoder"


def test_default_provider_rejects_remote_plain_http_geocoder() -> None:
    assert (
        build_default_salon_travel_time_provider(
            {
                "TEEBOTUS_SALON_TRAVEL_ENABLED": "true",
                "TEEBOTUS_SALON_GEOCODER_URL": "http://evil.example/geocoder",
            }
        )
        is None
    )

    with pytest.raises(ValueError, match="HTTPS or loopback HTTP"):
        NominatimApproximateTravelTimeProvider(geocoder_url="http://evil.example/geocoder")
