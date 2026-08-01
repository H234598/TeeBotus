from __future__ import annotations

from collections.abc import Sequence

from TeeBotus.core.version_notifications import DEFAULT_REPO_URL
from TeeBotus.runtime.actions import MessageButton

TERMS_DOCUMENT_URL = f"{DEFAULT_REPO_URL}/blob/main/docs/AGB.md"

YES_NO_BUTTONS = (
    MessageButton("Ja", "ja"),
    MessageButton("Nein", "nein"),
)

MEMORY_RESET_BUTTONS = (
    MessageButton("Ja, loeschen", "ja"),
    MessageButton("Nein", "nein"),
)

EXECUTIVE_EXCLUSION_BUTTONS = (
    MessageButton("Ja, trifft zu", "/executive_confirm"),
    MessageButton("Nein", "/executive_decline"),
)

CRISIS_LOCATION_BUTTONS = (
    MessageButton("Standort weiterleiten", "/crisis_location_forward"),
    MessageButton("Nicht weiterleiten", "/crisis_location_decline"),
)

MASSAGE_INTEREST_BUTTONS = (
    MessageButton("Ja, mag ich", "/massage_interest_yes"),
    MessageButton("Nein", "/massage_interest_no"),
    MessageButton("Spaeter", "/massage_interest_later"),
)

MASSAGE_SALON_OFFER_BUTTONS = (
    MessageButton("Salon suchen", "/massage_salon_search"),
    MessageButton("Nicht jetzt", "/massage_salon_not_now"),
)

MASSAGE_TRAVEL_MODE_BUTTONS = (
    MessageButton("Zu Fuss", "/massage_route_walking"),
    MessageButton("Fahrrad", "/massage_route_cycling"),
    MessageButton("Auto", "/massage_route_driving"),
    MessageButton("Abbrechen", "/massage_route_cancel"),
)


def massage_salon_route_buttons(salon_count: int) -> tuple[MessageButton, ...]:
    return tuple(
        MessageButton(f"Reisezeit {index}", f"/massage_route_{index}")
        for index in range(1, min(max(0, int(salon_count)), 3) + 1)
    )

NOTIFICATION_LOUDNESS_BUTTONS = (
    MessageButton("Ja, ist laut", "ja, laut"),
    MessageButton("Nein", "nein"),
)

ACCOUNT_EDIT_BUTTONS = (
    MessageButton("Kanal trennen", "unlink"),
    MessageButton("Secret rotieren", "rotate_secret"),
    MessageButton("Abbrechen", "abbrechen"),
)

ACCOUNT_UNLINK_CONFIRM_BUTTONS = (
    MessageButton("Ja, trennen", "ja"),
    MessageButton("Nein", "nein"),
)

YOUTUBE_LOCAL_OPTIONS_BUTTONS = (
    MessageButton("Live an, LLM aus", "live ja, llm nein"),
    MessageButton("Live aus, LLM aus", "live nein, llm nein"),
    MessageButton("Live an, LLM an", "live ja, llm ja"),
)

LEGAL_AGE_TERMS_BUTTON = MessageButton(
    "Alter 16+ und AGB bestaetigen",
    "Ich bin ueber 16 und akzeptiere Datenschutz und AGB.",
)
LEGAL_TERMS_DOCUMENT_BUTTON = MessageButton("AGB", url=TERMS_DOCUMENT_URL)
LEGAL_PRIVACY_BUTTON = MessageButton("Datenschutz bestaetigen", "Datenschutz bestaetigt")


def legal_consent_buttons(
    *,
    privacy_confirmed: bool,
    age_over_16_confirmed: bool,
    terms_accepted: bool,
) -> tuple[MessageButton, ...]:
    buttons: list[MessageButton] = []
    if not age_over_16_confirmed or not terms_accepted:
        buttons.append(LEGAL_AGE_TERMS_BUTTON)
    if not terms_accepted:
        buttons.append(LEGAL_TERMS_DOCUMENT_BUTTON)
    if not privacy_confirmed:
        buttons.append(LEGAL_PRIVACY_BUTTON)
    return tuple(buttons)


LEGAL_CONSENT_BUTTONS = legal_consent_buttons(
    privacy_confirmed=False,
    age_over_16_confirmed=False,
    terms_accepted=False,
)


def text_with_button_fallback(text: str, buttons: Sequence[MessageButton] | None) -> str:
    clean_text = str(text or "").rstrip()
    rows = []
    for button in buttons or ():
        label = str(button.label or "").strip()
        if not label:
            continue
        target = str(button.text or button.url or "").strip()
        rows.append(f"- {label}: {target}" if target else f"- {label}")
    if not rows:
        return clean_text
    suffix = "Optionen:\n" + "\n".join(rows)
    return f"{clean_text}\n\n{suffix}" if clean_text else suffix


__all__ = [
    "ACCOUNT_EDIT_BUTTONS",
    "ACCOUNT_UNLINK_CONFIRM_BUTTONS",
    "CRISIS_LOCATION_BUTTONS",
    "EXECUTIVE_EXCLUSION_BUTTONS",
    "LEGAL_CONSENT_BUTTONS",
    "legal_consent_buttons",
    "MASSAGE_INTEREST_BUTTONS",
    "MASSAGE_SALON_OFFER_BUTTONS",
    "MASSAGE_TRAVEL_MODE_BUTTONS",
    "massage_salon_route_buttons",
    "MEMORY_RESET_BUTTONS",
    "NOTIFICATION_LOUDNESS_BUTTONS",
    "TERMS_DOCUMENT_URL",
    "YES_NO_BUTTONS",
    "YOUTUBE_LOCAL_OPTIONS_BUTTONS",
    "text_with_button_fallback",
]
