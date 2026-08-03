START_TEXT = (
    "Miau! Ich bin der Wirtelprimpf-Bot. Ich male neue Abenteuer von Morticia und Gomez "
    "und kann dir Geschichten, Zufallsbilder und tägliche Bilder schicken."
)

MENU_TEXT = "Miau. Wähle im Menü aus, was ich für dich tun soll."
IMAGE_MENU_TEXT = "Miau. Die Bildauswahl ist geöffnet."
NOTIFICATIONS_MENU_TEXT = "Hier verwaltest du deine Benachrichtigungen."
NOTIFICATIONS_TIME_PROMPT = (
    "Sende die tägliche Uhrzeit als HH:MM. Zeitzone: {timezone}. "
    "Mit /cancel brichst du ab."
)
NOTIFICATIONS_INVALID_TIME_TEXT = (
    "Miau. Uhrzeit ungültig. Bitte exakt als HH:MM senden."
)
STORY_MENU_TEXT = "Miau. Die Story-Auswahl ist geöffnet."
STORY_EMPTY_TEXT = "Miau. Noch keine Story verfügbar."
STORY_UNAVAILABLE_TEXT = "Miau. Diese Story ist nicht mehr verfügbar."
STORY_EXPORT_ACCEPTED_TEXT = "Schnurr. Ich bereite den Storyexport vor."
RANDOM_MENU_TEXT = "Miau. Die Auswahl für ein zufälliges Bild ist geöffnet."
RANDOM_EMPTY_TEXT = "Miau. Im Archiv ist noch kein zufälliges Bild verfügbar."
RANDOM_UNAVAILABLE_TEXT = "Miau. Das Zufallsbild ist gerade nicht sicher verfügbar."
RANDOM_CAPTION = "Miau. Ein Bild aus dem Wirtelprimpf-Archiv."
SECRET_AGENT_MENU_TEXT = "Miau. Die Geheimagent-Auswahl ist geöffnet."
REPO_TEXT = "Miau. Hier findest du das Repo des Wirtelprimpf-Generators."
WEBSITE_TEXT = "Miau. Hier findest du die Wirtelprimpf-Webseite."
NO_DIALOG_TEXT = "Miau. Es gibt keinen offenen Dialog zum Abbrechen."
PURR_TEXT = "Schnurr."
PETTING_QUESTION_TEXT = "Darf ich kurz gekrault werden?"
PRIVATE_ONLY_TEXT = "Bitte privat."

BUSY_TEXT = "Miau. Die Zeichenstube ist gerade beschäftigt. Versuche es später erneut."
SECRET_BUSY_TEXT = "Alle Geheimagenten sind gerade beschäftigt. Miau."
WEBSITE_MISSING_TEXT = "Miau. Für mich ist noch keine Webseite konfiguriert."
EXPIRED_SELECTION_TEXT = "Diese Auswahl ist abgelaufen. Öffne /menu erneut."

HELP_TEXT = """Miau! Befehle des Wirtelprimpf-Bots:

/start – Begrüßung und Einstieg
/menu – Hauptmenü öffnen
/help – diese Hilfe anzeigen
/bild – ein neues Storybild mit Morticia und Gomez anfordern
/benachrichtigungen – tägliche Bilder aktivieren, ändern, prüfen oder deaktivieren
/story – die gesamte veröffentlichte Story ausgeben oder exportieren
/zufall – ein zufälliges veröffentlichtes Bild zeigen
/geheimagent – ein privates Geheimagentenbild anfordern
/repo – den Generatorcode zeigen
/webseite – die zentrale Wirtelprimpf-Webseite öffnen
/cancel – den aktuellen Wirtelprimpf-Dialog abbrechen

Grenzen: Es gelten sechs Storybilder pro rollierender Stunde und ein Geheimagent pro lokalem Tag. Der tägliche Digest ist der Digest des vorherigen abgeschlossenen lokalen Kalendertags. Benachrichtigungen lassen sich jederzeit ändern oder deaktivieren.

Datenschutz und Schutzgrenzen: Deine gespeicherten Einstellungen liegen im verschlüsselten Account-State. Du kannst sie über die Accountfunktionen löschen oder exportieren. „Bestmöglicher Sichtschutz“ nutzt die verfügbaren Telegram-Schutzfunktionen, verhindert aber keine Screenshots oder Client-Caches und ist kein garantiertes View-once. Veröffentlichte Storymedien stammen nur aus verifizierten Release-Manifesten; private Geheimagentenmedien bleiben davon getrennt."""
