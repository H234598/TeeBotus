from __future__ import annotations

import json
from ipaddress import ip_address
import math
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from TeeBotus import __version__
from TeeBotus.core.version_notifications import DEFAULT_REPO_URL
from TeeBotus.runtime.events import IncomingLocation
from TeeBotus.runtime.location import location_from_mapping

TravelMode = Literal["walking", "cycling", "driving"]
MASSAGE_TRAVEL_FLOW = "massage_travel"

_DEFAULT_GEOCODER_URL = "https://nominatim.openstreetmap.org"
_GEOCODER_TIMEOUT_SECONDS = 5.0
_MAX_GEOCODER_RESPONSE_BYTES = 64 * 1024
_MAX_DESTINATION_CACHE_ENTRIES = 128
_DESTINATION_CACHE_TTL_SECONDS = 30 * 24 * 60 * 60
_MAX_LOCAL_DISTANCE_KM = 100.0

_MODE_FACTORS: dict[TravelMode, tuple[float, float]] = {
    "walking": (1.25, 4.5),
    "cycling": (1.20, 15.0),
    "driving": (1.35, 30.0),
}

_rate_limit_lock = threading.Lock()
_next_geocoder_request_at = 0.0


class SalonTravelTimeError(RuntimeError):
    pass


@dataclass(frozen=True)
class TravelTimeEstimate:
    mode: TravelMode
    minimum_minutes: int
    maximum_minutes: int
    distance_km: float
    method: str = "geodesic_estimate"
    attribution: str = "OpenStreetMap contributors (Nominatim)"


class SalonTravelTimeProvider(Protocol):
    def estimate(
        self,
        origin: IncomingLocation,
        *,
        destination_address: str,
        city: str,
        mode: TravelMode,
    ) -> TravelTimeEstimate: ...


@dataclass(frozen=True)
class _DestinationCacheEntry:
    cached_at: float
    location: IncomingLocation


class NominatimApproximateTravelTimeProvider:
    def __init__(
        self,
        *,
        geocoder_url: str = _DEFAULT_GEOCODER_URL,
        opener: Callable[..., Any] | None = None,
        rate_limiter: Callable[[], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        resolved_geocoder_url = str(geocoder_url or _DEFAULT_GEOCODER_URL).rstrip("/")
        if not _safe_geocoder_url(resolved_geocoder_url):
            raise ValueError("geocoder URL requires HTTPS or loopback HTTP")
        self.geocoder_url = resolved_geocoder_url
        self.opener = opener
        self.rate_limiter = rate_limiter or _limit_public_geocoder_rate
        self.clock = clock
        self._cache_lock = threading.Lock()
        self._destination_cache: OrderedDict[str, _DestinationCacheEntry] = OrderedDict()

    def estimate(
        self,
        origin: IncomingLocation,
        *,
        destination_address: str,
        city: str,
        mode: TravelMode,
    ) -> TravelTimeEstimate:
        _validate_location(origin, label="origin")
        if mode not in _MODE_FACTORS:
            raise SalonTravelTimeError("unsupported travel mode")
        address = str(destination_address or "").strip()
        city_name = str(city or "").strip()
        if not address or len(address) > 300 or not city_name or len(city_name) > 80:
            raise SalonTravelTimeError("invalid destination")

        destination = self._destination(address=address, city=city_name)
        direct_distance_km = _haversine_km(origin, destination)
        if not math.isfinite(direct_distance_km) or direct_distance_km > _MAX_LOCAL_DISTANCE_KM:
            raise SalonTravelTimeError("destination is outside the local travel area")

        detour_factor, speed_kmh = _MODE_FACTORS[mode]
        estimated_distance_km = direct_distance_km * detour_factor
        central_minutes = max(1.0, estimated_distance_km / speed_kmh * 60.0)
        minimum_minutes = max(1, math.floor(central_minutes * 0.8))
        maximum_minutes = max(minimum_minutes + 1, math.ceil(central_minutes * 1.3))
        return TravelTimeEstimate(
            mode=mode,
            minimum_minutes=minimum_minutes,
            maximum_minutes=maximum_minutes,
            distance_km=round(estimated_distance_km, 2),
        )

    def _destination(self, *, address: str, city: str) -> IncomingLocation:
        cache_key = f"{address.casefold()}\n{city.casefold()}"
        now = self.clock()
        with self._cache_lock:
            cached = self._destination_cache.get(cache_key)
            if cached is not None and now - cached.cached_at <= _DESTINATION_CACHE_TTL_SECONDS:
                self._destination_cache.move_to_end(cache_key)
                return cached.location
            if cached is not None:
                del self._destination_cache[cache_key]

        destination = self._geocode(address=address, city=city)
        with self._cache_lock:
            self._destination_cache[cache_key] = _DestinationCacheEntry(cached_at=now, location=destination)
            self._destination_cache.move_to_end(cache_key)
            while len(self._destination_cache) > _MAX_DESTINATION_CACHE_ENTRIES:
                self._destination_cache.popitem(last=False)
        return destination

    def _geocode(self, *, address: str, city: str) -> IncomingLocation:
        destination = address if city.casefold() in address.casefold() else f"{address}, {city}"
        query = urlencode({"format": "jsonv2", "limit": "1", "addressdetails": "0", "q": destination})
        request = Request(
            f"{self.geocoder_url}/search?{query}",
            headers={
                "Accept": "application/json",
                "User-Agent": f"TeeBotus/{__version__} salon-travel ({DEFAULT_REPO_URL})",
            },
        )
        self.rate_limiter()
        open_url = urlopen if self.opener is None else self.opener
        try:
            with open_url(request, timeout=_GEOCODER_TIMEOUT_SECONDS) as response:
                raw = response.read(_MAX_GEOCODER_RESPONSE_BYTES + 1)
        except (HTTPError, URLError, TimeoutError, OSError) as exc:
            raise SalonTravelTimeError("geocoder request failed") from exc
        except SalonTravelTimeError:
            raise
        except Exception as exc:  # noqa: BLE001 - optional provider reports one controlled error.
            raise SalonTravelTimeError("geocoder request failed") from exc
        if len(raw) > _MAX_GEOCODER_RESPONSE_BYTES:
            raise SalonTravelTimeError("geocoder response too large")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SalonTravelTimeError("geocoder returned invalid JSON") from exc
        if not isinstance(payload, list) or not payload or not isinstance(payload[0], Mapping):
            raise SalonTravelTimeError("destination was not found")
        result = payload[0]
        display_name = str(result.get("display_name") or "")
        if city.casefold() not in display_name.casefold():
            raise SalonTravelTimeError("geocoder result does not match the requested city")
        location = location_from_mapping(result, source="nominatim_destination")
        if location is None:
            raise SalonTravelTimeError("geocoder returned invalid coordinates")
        return location


def build_default_salon_travel_time_provider(
    env: Mapping[str, str] | None = None,
) -> NominatimApproximateTravelTimeProvider | None:
    values = os.environ if env is None else env
    enabled = str(values.get("TEEBOTUS_SALON_TRAVEL_ENABLED", "true") or "").strip().casefold()
    if enabled in {"0", "false", "no", "off"}:
        return None
    geocoder_url = str(values.get("TEEBOTUS_SALON_GEOCODER_URL", _DEFAULT_GEOCODER_URL) or "").strip()
    if not _safe_geocoder_url(geocoder_url):
        return None
    return NominatimApproximateTravelTimeProvider(geocoder_url=geocoder_url)


def _safe_geocoder_url(value: str) -> bool:
    try:
        parsed = urlsplit(value)
        parsed.port
    except ValueError:
        return False
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        return False
    if parsed.scheme == "https":
        return True
    host = parsed.hostname.casefold().rstrip(".")
    if host == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def format_travel_time_estimate(
    *,
    salon_name: str,
    estimate: TravelTimeEstimate,
) -> str:
    mode_labels = {"walking": "zu Fuss", "cycling": "mit dem Fahrrad", "driving": "mit dem Auto"}
    return (
        f"{salon_name}: {estimate.minimum_minutes}-{estimate.maximum_minutes} Minuten "
        f"{mode_labels[estimate.mode]} (ca. {estimate.distance_km:.1f} km).\n"
        "Das ist eine grobe Schaetzung aus Luftlinie, Umwegfaktor und typischer Geschwindigkeit; "
        "keine Live-Route oder Verkehrslage.\n"
        f"Zielkoordinaten: {estimate.attribution}. Dein Startpunkt wurde nicht an den Geocoder gesendet."
    )


def _validate_location(location: IncomingLocation, *, label: str) -> None:
    if (
        not math.isfinite(location.latitude)
        or not math.isfinite(location.longitude)
        or not -90.0 <= location.latitude <= 90.0
        or not -180.0 <= location.longitude <= 180.0
    ):
        raise SalonTravelTimeError(f"invalid {label} coordinates")


def _haversine_km(start: IncomingLocation, end: IncomingLocation) -> float:
    latitude_1 = math.radians(start.latitude)
    latitude_2 = math.radians(end.latitude)
    latitude_delta = math.radians(end.latitude - start.latitude)
    longitude_delta = math.radians(end.longitude - start.longitude)
    haversine = (
        math.sin(latitude_delta / 2.0) ** 2
        + math.cos(latitude_1) * math.cos(latitude_2) * math.sin(longitude_delta / 2.0) ** 2
    )
    return 6371.0088 * 2.0 * math.asin(min(1.0, math.sqrt(haversine)))


def _limit_public_geocoder_rate() -> None:
    global _next_geocoder_request_at
    with _rate_limit_lock:
        now = time.monotonic()
        if now < _next_geocoder_request_at:
            time.sleep(_next_geocoder_request_at - now)
            now = time.monotonic()
        _next_geocoder_request_at = now + 1.0


__all__ = [
    "MASSAGE_TRAVEL_FLOW",
    "NominatimApproximateTravelTimeProvider",
    "SalonTravelTimeError",
    "SalonTravelTimeProvider",
    "TravelMode",
    "TravelTimeEstimate",
    "build_default_salon_travel_time_provider",
    "format_travel_time_estimate",
]
