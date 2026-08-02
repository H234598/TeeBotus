from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import json
from typing import Any, Iterable, Mapping, Protocol
from urllib.parse import urlsplit

from TeeBotus.instructions import BotInstructions


class SalonResearchError(RuntimeError):
    pass


@dataclass(frozen=True)
class SalonResearchCitation:
    url: str
    title: str = ""


@dataclass(frozen=True)
class SalonCandidate:
    name: str
    city: str
    address: str
    phone: str
    email: str
    quality_summary: str
    contact_source_url: str
    quality_source_url: str


@dataclass(frozen=True)
class SalonResearchResult:
    city: str
    provider: str
    checked_at: datetime
    salons: tuple[SalonCandidate, ...]


class SalonResearchProvider(Protocol):
    def research(self, city: str) -> SalonResearchResult: ...


class GroundedLLMSalonResearchProvider:
    def __init__(self, client: object, instructions: BotInstructions) -> None:
        create_grounded_reply = getattr(client, "create_grounded_reply", None)
        if not callable(create_grounded_reply):
            raise ValueError("Grounded salon research requires create_grounded_reply")
        self.client = client
        self.instructions = instructions

    def research(self, city: str) -> SalonResearchResult:
        normalized_city = _bounded_text(city, 80)
        if not normalized_city:
            raise SalonResearchError("missing residence city")
        instructions = replace(
            self.instructions,
            llm_max_output_tokens=max(self.instructions.llm_max_output_tokens or 0, 1800),
            openai_max_output_tokens=max(self.instructions.openai_max_output_tokens or 0, 1800),
        )
        response = self.client.create_grounded_reply(_salon_research_prompt(normalized_city), instructions)
        text = str(getattr(response, "text", "") or "").strip()
        if not text:
            raise SalonResearchError("empty salon research response")
        citations = tuple(
            SalonResearchCitation(
                url=str(getattr(citation, "url", "") or ""),
                title=str(getattr(citation, "title", "") or ""),
            )
            for citation in (getattr(response, "citations", ()) or ())
        )
        provider = _bounded_text(getattr(response, "provider", ""), 80) or "grounded_web_search"
        return validate_salon_research_payload(
            _json_object(text),
            city=normalized_city,
            citations=citations,
            provider=provider,
        )


class OpenAISalonResearchProvider:
    def __init__(self, client: object, instructions: BotInstructions) -> None:
        create_reply = getattr(client, "create_reply", None)
        if not callable(create_reply):
            raise ValueError("OpenAI salon research requires create_reply")
        self.client = client
        self.instructions = instructions

    def research(self, city: str) -> SalonResearchResult:
        normalized_city = _bounded_text(city, 80)
        if not normalized_city:
            raise SalonResearchError("missing residence city")
        instructions = replace(
            self.instructions,
            openai_web_search=True,
            openai_web_search_required=True,
            openai_web_search_context_size="medium",
            openai_max_output_tokens=max(self.instructions.openai_max_output_tokens or 0, 1800),
        )
        response = self.client.create_reply(
            _salon_research_prompt(normalized_city),
            instructions,
            previous_response_id=None,
        )
        text = str(getattr(response, "text", "") or "").strip()
        if not text:
            raise SalonResearchError("empty salon research response")
        payload = _json_object(text)
        citations = tuple(
            SalonResearchCitation(
                url=str(getattr(citation, "url", "") or ""),
                title=str(getattr(citation, "title", "") or ""),
            )
            for citation in (getattr(response, "citations", ()) or ())
        )
        return validate_salon_research_payload(
            payload,
            city=normalized_city,
            citations=citations,
            provider="openai_web_search",
        )


def validate_salon_research_payload(
    payload: Mapping[str, Any],
    *,
    city: str,
    citations: Iterable[SalonResearchCitation],
    provider: str,
    now: datetime | None = None,
) -> SalonResearchResult:
    normalized_city = _bounded_text(city, 80)
    citation_urls = {
        normalized
        for citation in citations
        if (normalized := _https_url(citation.url))
    }
    rows = payload.get("salons")
    if not isinstance(rows, list):
        rows = []
    salons: list[SalonCandidate] = []
    seen: set[tuple[str, str]] = set()
    for row in rows[:20]:
        if not isinstance(row, Mapping):
            continue
        name = _bounded_text(row.get("name"), 160)
        candidate_city = _bounded_text(row.get("city"), 80)
        address = _bounded_text(row.get("address"), 300)
        phone = _bounded_text(row.get("phone"), 80)
        email = _bounded_text(row.get("email"), 160)
        quality_summary = _bounded_text(row.get("quality_summary"), 500)
        contact_source_url = _https_url(row.get("contact_source_url"))
        quality_source_url = _https_url(row.get("quality_source_url"))
        if not all((name, candidate_city, address, phone, email, quality_summary)):
            continue
        if candidate_city.casefold() != normalized_city.casefold():
            continue
        if not _valid_phone(phone) or not _valid_email(email):
            continue
        if contact_source_url not in citation_urls or quality_source_url not in citation_urls:
            continue
        if not _valid_quality_source_pair(contact_source_url, quality_source_url):
            continue
        identity = (name.casefold(), address.casefold())
        if identity in seen:
            continue
        seen.add(identity)
        salons.append(
            SalonCandidate(
                name=name,
                city=candidate_city,
                address=address,
                phone=phone,
                email=email,
                quality_summary=quality_summary,
                contact_source_url=contact_source_url,
                quality_source_url=quality_source_url,
            )
        )
        if len(salons) == 3:
            break
    return SalonResearchResult(
        city=normalized_city,
        provider=_bounded_text(provider, 80),
        checked_at=_utc_now(now),
        salons=tuple(salons),
    )


def format_salon_research_result(result: SalonResearchResult) -> str:
    if not result.salons:
        return f"Ich habe fuer {result.city} keinen vollstaendig belegten Massagesalon gefunden."
    lines = [f"Massagesalons in {result.city}"]
    for index, salon in enumerate(result.salons, start=1):
        lines.extend(
            [
                "",
                f"{index}. {salon.name}",
                f"Anschrift: {salon.address}",
                f"Telefon: {salon.phone}",
                f"E-Mail: {salon.email}",
                f"Warum ausgewaehlt: {salon.quality_summary}",
                "Reisezeit: nicht berechnet; Startpunkt, Verkehrsmittel oder Routingdaten fehlen.",
                f"Kontaktquelle: {salon.contact_source_url}",
                f"Qualitaetsquelle: {salon.quality_source_url}",
            ]
        )
    lines.extend(["", f"Recherche: {result.checked_at.isoformat(timespec='minutes')} ({result.provider})"])
    return "\n".join(lines)


def salon_research_markdown(result: SalonResearchResult) -> str:
    lines = [
        f"# Massagesalon-Recherche: {result.city}",
        "",
        f"- Geprueft: {result.checked_at.isoformat(timespec='minutes')}",
        f"- Provider: {result.provider}",
        "- Typ: erzeugte Web-Recherche-Synthese; Kontaktdaten vor Terminvereinbarung erneut pruefen",
    ]
    for salon in result.salons:
        lines.extend(
            [
                "",
                f"## {salon.name}",
                "",
                f"- Anschrift: {salon.address}",
                f"- Telefon: {salon.phone}",
                f"- E-Mail: {salon.email}",
                f"- Qualitaetseinschaetzung: {salon.quality_summary}",
                f"- Kontaktquelle: {salon.contact_source_url}",
                f"- Unabhaengige Qualitaetsquelle: {salon.quality_source_url}",
            ]
        )
    return "\n".join(lines).rstrip() + "\n"


def salon_research_result_payload(result: SalonResearchResult) -> dict[str, Any]:
    return {
        "city": result.city,
        "provider": result.provider,
        "checked_at": result.checked_at.isoformat(timespec="seconds"),
        "salons": [
            {
                "name": salon.name,
                "city": salon.city,
                "address": salon.address,
                "phone": salon.phone,
                "email": salon.email,
                "quality_summary": salon.quality_summary,
                "contact_source_url": salon.contact_source_url,
                "quality_source_url": salon.quality_source_url,
            }
            for salon in result.salons[:3]
        ],
    }


def salon_research_result_from_cache(
    payload: object,
    *,
    city: str,
    now: datetime | None = None,
    max_age: timedelta = timedelta(days=7),
) -> SalonResearchResult | None:
    if not isinstance(payload, Mapping):
        return None
    normalized_city = _bounded_text(city, 80)
    if _bounded_text(payload.get("city"), 80).casefold() != normalized_city.casefold():
        return None
    checked_at = _parsed_datetime(payload.get("checked_at"))
    resolved_now = _utc_now(now)
    if checked_at is None or checked_at > resolved_now + timedelta(minutes=5) or resolved_now - checked_at > max_age:
        return None
    rows = payload.get("salons")
    if not isinstance(rows, list):
        return None
    salons: list[SalonCandidate] = []
    for row in rows[:3]:
        if not isinstance(row, Mapping):
            return None
        candidate = _cached_salon_candidate(row, normalized_city)
        if candidate is None:
            return None
        salons.append(candidate)
    if not salons:
        return None
    return SalonResearchResult(
        city=normalized_city,
        provider=_bounded_text(payload.get("provider"), 80),
        checked_at=checked_at,
        salons=tuple(salons),
    )


def _salon_research_prompt(city: str) -> str:
    return "\n".join(
        [
            f"Recherchiere bis zu drei gute Massagesalons in {city}.",
            "Nutze fuer Kontaktdaten bevorzugt die offizielle Salonseite und fuer die Qualitaetseinschaetzung eine unabhaengige aktuelle Quelle.",
            "Erfinde keine Angaben. Lass unvollstaendige Kandidaten weg.",
            "Antworte ausschliesslich als JSON-Objekt ohne Markdown.",
            'Schema: {"salons":[{"name":"...","city":"...","address":"...","phone":"...","email":"...","quality_summary":"...","contact_source_url":"https://...","quality_source_url":"https://..."}]}',
        ]
    )


def _json_object(text: str) -> Mapping[str, Any]:
    normalized = text.strip()
    if normalized.startswith("```"):
        lines = normalized.splitlines()
        if lines and lines[-1].strip() == "```":
            normalized = "\n".join(lines[1:-1]).strip()
    try:
        payload = json.loads(normalized)
    except json.JSONDecodeError as exc:
        raise SalonResearchError("salon research did not return valid JSON") from exc
    if not isinstance(payload, Mapping):
        raise SalonResearchError("salon research JSON must be an object")
    return payload


def _valid_phone(value: str) -> bool:
    if not 7 <= sum(character.isdigit() for character in value) <= 20:
        return False
    return all(character.isdigit() or character in "+ -()./" for character in value)


def _valid_email(value: str) -> bool:
    if value.count("@") != 1 or any(character.isspace() for character in value):
        return False
    local, domain = value.rsplit("@", 1)
    return bool(local and "." in domain and not domain.startswith(".") and not domain.endswith("."))


def _cached_salon_candidate(row: Mapping[str, Any], city: str) -> SalonCandidate | None:
    name = _bounded_text(row.get("name"), 160)
    candidate_city = _bounded_text(row.get("city"), 80)
    address = _bounded_text(row.get("address"), 300)
    phone = _bounded_text(row.get("phone"), 80)
    email = _bounded_text(row.get("email"), 160)
    quality_summary = _bounded_text(row.get("quality_summary"), 500)
    contact_source_url = _https_url(row.get("contact_source_url"))
    quality_source_url = _https_url(row.get("quality_source_url"))
    if not all((name, address, phone, email, quality_summary, contact_source_url, quality_source_url)):
        return None
    if candidate_city.casefold() != city.casefold() or not _valid_phone(phone) or not _valid_email(email):
        return None
    if not _valid_quality_source_pair(contact_source_url, quality_source_url):
        return None
    return SalonCandidate(
        name=name,
        city=candidate_city,
        address=address,
        phone=phone,
        email=email,
        quality_summary=quality_summary,
        contact_source_url=contact_source_url,
        quality_source_url=quality_source_url,
    )


def _https_url(value: object) -> str:
    url = str(value or "").strip()
    try:
        parsed = urlsplit(url)
    except ValueError:
        return ""
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        return ""
    return url[:2000]


def _url_host(url: str) -> str:
    try:
        return str(urlsplit(url).hostname or "").casefold().removeprefix("www.")
    except ValueError:
        return ""


def _valid_quality_source_pair(contact_url: str, quality_url: str) -> bool:
    contact_host = _url_host(contact_url)
    quality_host = _url_host(quality_url)
    if not contact_host or not quality_host or contact_host == quality_host:
        return False
    return quality_host != "openstreetmap.org" and not quality_host.endswith(".openstreetmap.org")


def _bounded_text(value: object, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def _utc_now(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return value.astimezone(timezone.utc)


def _parsed_datetime(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value or "").strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


__all__ = [
    "GroundedLLMSalonResearchProvider",
    "OpenAISalonResearchProvider",
    "SalonCandidate",
    "SalonResearchCitation",
    "SalonResearchError",
    "SalonResearchProvider",
    "SalonResearchResult",
    "format_salon_research_result",
    "salon_research_markdown",
    "salon_research_result_from_cache",
    "salon_research_result_payload",
    "validate_salon_research_payload",
]
