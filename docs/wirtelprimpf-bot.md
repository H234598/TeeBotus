# WirtelprimpfBot betreiben

`WirtelprimpfBot` verbindet TeeBotus mit dem getrennten Repository
`Wirtelprimpf-generator`. Das Feature ist standardmäßig aus, läuft nur im
Telegram-Kanal und startet keine Generator- oder Workerarbeit für andere
Instanzen.

## 1. Architektur und Datenpfade

- TeeBotus nimmt Telegramupdates an, verwaltet Accountzustand und persistente Jobs.
- Der Generator läuft als isolierter Subprozess mit Request-/Resultdateien nach Contractschema 1.
- Der Generatorcode bleibt in `Wirtelprimpf-generator`. Publizierte Texte und `media-manifest.json` liegen im aktiven Archiv; Bilder liegen ausschließlich in dessen unveränderlichen GitHub-Releaseassets.
- Der validierte Plattform-State wählt genau ein aktives, manifestgebundenes Archivrepository unter dem konfigurierten Archivroot.
- `instances/WirtelprimpfBot/data/accounts/` enthält verschlüsselte Accountdaten.
- `instances/WirtelprimpfBot/data/runtime/wirtelprimpf/jobs.json` enthält verschlüsselte Jobs.
- `instances/WirtelprimpfBot/data/runtime/wirtelprimpf/catalog.sqlite3` ist ein rebuildbarer PII-freier Release-Medienindex; `media-cache/` enthält nur hashverifizierte private Cachebytes.
- `instances/WirtelprimpfBot/data/runtime/wirtelprimpf/worker.lock` koordiniert den Worker.
- Private Storyexporte liegen nur vorübergehend unter dem Wirtelprimpf-Runtimepfad und werden nach Versand oder Recovery bereinigt.

## 2. Installation

Empfohlen: getrennte virtuelle Umgebungen und Python 3.13 für TeeBotus.

```bash
git clone https://github.com/H234598/Wirtelprimpf-generator.git
cd Wirtelprimpf-generator
python3 -m venv --copies .venv
.venv/bin/python -m pip install -e .
install -d -m 700 "$HOME/.local/share/wirtelprimpf/archives"
git clone --filter=blob:none https://github.com/H234598/Wirtelprimpf-0001.git \
  "$HOME/.local/share/wirtelprimpf/archives/Wirtelprimpf-0001"
cd /pfad/zu/TeeBotus
python3 -m venv .venv-py313
.venv-py313/bin/python -m pip install -e '.[wirtelprimpf]'
```

Pillow gehört nur zum optionalen TeeBotus-Extra `wirtelprimpf`. Ohne Extra
bleibt Basis-TeeBotus importierbar; Wirtelprimpf-Fotolieferung ist dann nicht
einsatzbereit.

## 3. BotFather und Instanz

In Telegram bei `@BotFather` einen eigenen Bot anlegen. Token nie committen.

```bash
install -d -m 700 \
  instances/WirtelprimpfBot \
  instances/WirtelprimpfBot/data \
  instances/WirtelprimpfBot/data/accounts \
  instances/WirtelprimpfBot/data/runtime \
  instances/WirtelprimpfBot/data/runtime/wirtelprimpf
install -m 600 examples/instances/WirtelprimpfBot/Bot_Verhalten.md.example \
  instances/WirtelprimpfBot/Bot_Verhalten.md
```

Token als `TELEGRAM_BOT_TOKEN_WIRTELPRIMPFBOT` in privater `.env`, Secret-
Service- oder systemd-Environment-Datei setzen.

BotFather-Kommandoliste; TeeBotus registriert dieselbe Liste beim Start über
`setMyCommands`:

```text
start - Begrüßung und Einstieg
menu - Hauptmenü öffnen
help - Hilfe anzeigen
bild - Neues Storybild anfordern
benachrichtigungen - Tägliche Bilder verwalten
story - Gesamte Story ausgeben
zufall - Zufälliges Bild zeigen
geheimagent - Geheimagentenbild anfordern
wirtelprimpf_daten_loeschen - Meine Wirtelprimpf-Daten löschen
repo - Generatorcode zeigen
webseite - Webseite öffnen
cancel - Dialog abbrechen
```

## 4. Generator-Environment

Private Datei außerhalb beider Repositories anlegen:

```bash
install -d -m 700 "$HOME/.config/teebotus"
touch "$HOME/.config/teebotus/wirtelprimpf-generator.env"
chmod 600 "$HOME/.config/teebotus/wirtelprimpf-generator.env"
install -d -m 700 "$HOME/.local/state/wirtelprimpf/output"
install -d -m 700 "$HOME/.local/state/wirtelprimpf/media-staging"
```

Mindestens `OPENAI_API_KEY` und den lokalen Medienpfad eintragen:

```dotenv
OPENAI_API_KEY=replace-with-provider-key
WIRTELPRIMPF_LOCAL_OUTDIR=/home/operator/.local/state/wirtelprimpf/output
WIRTELPRIMPF_MEDIA_MODE=release
WIRTELPRIMPF_MEDIA_STAGING=/home/operator/.local/state/wirtelprimpf/media-staging
WIRTELPRIMPF_REPO_PATH=/home/operator/.local/share/wirtelprimpf/archives/Wirtelprimpf-0001
WIRTELPRIMPF_REPO_SLUG=H234598/Wirtelprimpf-0001
WIRTELPRIMPF_PUBLISH_IMMEDIATELY=true
WIRTELPRIMPF_PLATFORM_STATE=/home/operator/.local/state/wirtelprimpf/platform-state.json
WIRTELPRIMPF_ARCHIVE_ROOT=/home/operator/.local/share/wirtelprimpf/archives
```

Der kopierte Generator-Interpreter muss eine reguläre Datei sein; deshalb nutzt
die Installation `venv --copies`. Symlinkpfade werden vom Runtime-Preflight
abgelehnt. Weitere vom Generator benötigte Pfade eintragen.
Generatoroptionen und deren Validierung stehen in
`Wirtelprimpf-generator/Sourcecode/README.md`. TeeBotus gibt nur diese
Environmentdatei an den isolierten Generatorprozess weiter.

## 5. TeeBotus-Environment

Pflichtwerte für die Aktivierung:

```dotenv
TELEGRAM_BOT_TOKEN_WIRTELPRIMPFBOT=replace-with-botfather-token
TEEBOTUS_WIRTELPRIMPF_ENABLED_WIRTELPRIMPFBOT=true
TEEBOTUS_WIRTELPRIMPF_GENERATOR_PYTHON_WIRTELPRIMPFBOT=/absolute/path/to/Wirtelprimpf-generator/.venv/bin/python
TEEBOTUS_WIRTELPRIMPF_GENERATOR_SCRIPT_WIRTELPRIMPFBOT=/absolute/path/to/Wirtelprimpf-generator/Sourcecode/wirtelprimpf_generator.py
TEEBOTUS_WIRTELPRIMPF_GENERATOR_ENV_FILE_WIRTELPRIMPFBOT=/home/operator/.config/teebotus/wirtelprimpf-generator.env
TEEBOTUS_WIRTELPRIMPF_REPO_PATH_WIRTELPRIMPFBOT=/absolute/path/to/Wirtelprimpf-generator
TEEBOTUS_WIRTELPRIMPF_PLATFORM_STATE_WIRTELPRIMPFBOT=/home/operator/.local/state/wirtelprimpf/platform-state.json
TEEBOTUS_WIRTELPRIMPF_ARCHIVE_ROOT_WIRTELPRIMPFBOT=/home/operator/.local/share/wirtelprimpf/archives
```

`REPO_PATH` bezeichnet nur den Generatorcheckout. `PLATFORM_STATE` muss eine private reguläre Datei nach Plattform-Schema `1.0.0`
sein. `ARCHIVE_ROOT` enthält das dort ausgewählte Git-Worktree
`Wirtelprimpf-NNNN` samt exakt passendem `archive-manifest.json`. Doctor bricht
bei Symlinks, schreibbaren Fremdrechten, Schema- oder Manifestabweichungen ab.

Optionale Werte und produktive Defaults:

```dotenv
TEEBOTUS_WIRTELPRIMPF_REPO_URL_WIRTELPRIMPFBOT=https://github.com/H234598/Wirtelprimpf-generator
TEEBOTUS_WIRTELPRIMPF_WEBSITE_URL_WIRTELPRIMPFBOT=https://wirtelprimpf.telacore.org/
TEEBOTUS_WIRTELPRIMPF_TIMEZONE_WIRTELPRIMPFBOT=Europe/Berlin
TEEBOTUS_WIRTELPRIMPF_MAX_PER_HOUR_WIRTELPRIMPFBOT=6
TEEBOTUS_WIRTELPRIMPF_RATE_WINDOW_SECONDS_WIRTELPRIMPFBOT=3600
TEEBOTUS_WIRTELPRIMPF_SECRET_AGENT_MAX_PER_DAY_WIRTELPRIMPFBOT=1
TEEBOTUS_WIRTELPRIMPF_GENERATOR_CONCURRENCY_WIRTELPRIMPFBOT=1
TEEBOTUS_WIRTELPRIMPF_QUEUE_CAPACITY_WIRTELPRIMPFBOT=12
TEEBOTUS_WIRTELPRIMPF_GENERATOR_TIMEOUT_SECONDS_WIRTELPRIMPFBOT=1200
TEEBOTUS_WIRTELPRIMPF_WORKER_LEASE_SECONDS_WIRTELPRIMPFBOT=1800
TEEBOTUS_WIRTELPRIMPF_DIGEST_CATCHUP_HOURS_WIRTELPRIMPFBOT=36
TEEBOTUS_WIRTELPRIMPF_PETTING_PROBABILITY_WIRTELPRIMPFBOT=0.05
TEEBOTUS_WIRTELPRIMPF_PETTING_COOLDOWN_DAYS_WIRTELPRIMPFBOT=7
TEEBOTUS_WIRTELPRIMPF_DELETE_AFTER_SECONDS_WIRTELPRIMPFBOT=60
TEEBOTUS_WIRTELPRIMPF_DELETE_MAX_AGE_SECONDS_WIRTELPRIMPFBOT=172800
TEEBOTUS_WIRTELPRIMPF_MAX_PHOTO_BYTES_WIRTELPRIMPFBOT=9500000
TEEBOTUS_WIRTELPRIMPF_MAX_EXPORT_BYTES_WIRTELPRIMPFBOT=45000000
```

`WORKER_LEASE_SECONDS` muss mehr als 60 Sekunden über
`GENERATOR_TIMEOUT_SECONDS` liegen. Generatorparallelität und
Geheimagenten-Tagesmaximum sind absichtlich exakt `1`; Löschfrist ist exakt
60 Sekunden.

## 6. Rechte und Preflight

```bash
chmod 700 instances/WirtelprimpfBot instances/WirtelprimpfBot/data \
  instances/WirtelprimpfBot/data/accounts \
  instances/WirtelprimpfBot/data/runtime \
  instances/WirtelprimpfBot/data/runtime/wirtelprimpf
chmod 600 instances/WirtelprimpfBot/Bot_Verhalten.md .env
chmod 600 "$HOME/.config/teebotus/wirtelprimpf-generator.env"
teebotus-wirtelprimpf doctor --instances-dir instances \
  --instance WirtelprimpfBot --json
teebotus-wirtelprimpf status --instances-dir instances \
  --instance WirtelprimpfBot --json
```

Doctor muss `status=healthy`, Contractschema `1` und Generatorstatus `ready`
melden. JSON enthält keine Secrets, Account-/Chatwerte oder privaten Pfade.

Katalog vor dem ersten Start prüfen und dann aufbauen. Er liest ausschließlich
`origin/main:media-manifest.json` und die dort bestätigten Storytexte; lokale
uncommittete Manifeststände und Bilddateien werden nicht katalogisiert:

```bash
teebotus-wirtelprimpf catalog-rebuild --instances-dir instances \
  --instance WirtelprimpfBot --dry-run
teebotus-wirtelprimpf catalog-rebuild --instances-dir instances \
  --instance WirtelprimpfBot --apply
```

## 7. Start und systemd

Direktstart:

```bash
python3 -m TeeBotus --all --channels telegram
```

Vor Installation einer Unit Ausgabe prüfen:

```bash
teebotus-systemd --repo-root "$PWD" --print
teebotus-systemd --repo-root "$PWD" --enable
systemctl --user status teebotus.service
```

Feature, Katalog und Worker werden pro aktivem Runtime-Slot exakt einmal
gestartet und beim Shutdown in umgekehrter Reihenfolge gestoppt.

## 8. Digest, DST und Quoten

- `/benachrichtigungen` speichert lokale Uhrzeit und IANA-Zeitzone pro Account.
- Nicht vorhandene Frühlingszeiten werden auf den ersten gültigen Zeitpunkt verschoben.
- Doppelte Herbstzeiten werden deterministisch auf die frühere UTC-Instant gewählt.
- Digest umfasst den vorherigen abgeschlossenen lokalen Kalendertag; Catch-up ist auf 36 Stunden begrenzt.
- Leerer Tag wird ohne Leermeldung abgeschlossen.
- Storyquote: maximal 6 Providerstarts je rollierender Stunde.
- Geheimagent: maximal ein Providerstart je lokalem Kalendertag, auch nach Zeitzonenwechsel.
- `failed_preflight` und `failed_busy` vor Providerstart geben Reservation frei; Timeout ohne valides Result zählt konservativ.

## 9. Geheimagentenschutz

Geheimagent läuft nur im Privat-Chat. Telegram erhält `protect_content`; der
gewählte Modus nutzt zusätzlich Spoiler oder geplante Löschung nach 60
Sekunden. Das ist bestmöglicher Sichtschutz, keine View-once-Garantie:
Screenshots, Clients, Cache und bereits heruntergeladene Medien bleiben
außerhalb der Kontrolle des Bots. Deletejobs bleiben bis Erfolg oder
sichtbarem Terminalfehler nach spätestens 48 Stunden persistiert.

## 10. Monitoring

`/status` und `teebotus-wirtelprimpf status --json` zeigen nur Aggregate:
Contract, Generator, Repo, Workerlock, Queue, Jobarten, Subscriptions,
Kataloganzahl, letzten Erfolg/Fehler und nächsten Schedulertick. Alarmieren bei
`degraded=true`, inkompatiblem Contract, altem Terminal-Deletefehler oder
dauerhaft wachsender Queue.

## 11. Backup und Restore

Vor Backup Dienst stoppen oder einen anwendungskonsistenten Snapshot erzeugen.
Sichern:

- `instances/WirtelprimpfBot/` einschließlich verschlüsselter Account- und Jobstores;
- zugehörige instanzgebundene Secret-Service-Schlüssel;
- private TeeBotus- und Generator-Environmentdateien getrennt;
- Generator-State, privates lokales Output und Generator-/Archivcheckouts.

`catalog.sqlite3` ist rebuildbar. Backups bleiben sensibel und werden durch
Accountlöschung im Livesystem nicht nachträglich verändert.

Restore-Reihenfolge:

1. Dienst stoppen.
2. Daten und Generatorrepository zurückspielen.
3. ursprüngliche Secret-Service-Schlüssel und Dateirechte wiederherstellen.
4. Doctor ausführen.
5. Dienst starten; Startup-Recovery beendet angefangene Datenlöschungen und übernimmt abgelaufene Leases.
6. Status und einen kontrollierten Testaccount prüfen.

## 12. Datenexport und Datenlöschung

`/export json` enthält einen redigierten Wirtelprimpf-Abschnitt mit Zeitzone,
Subscription und Quotenaggregaten. Callbacktokens, Routen, Message-IDs,
Prompts und Stories werden nicht exportiert.

`/wirtelprimpf_daten_loeschen` verlangt consume-once Bestätigung. Gelöscht
werden Wirtelprimpf-Accountsubstate und accountbezogene Nicht-Deletejobs.
Bereits gesendete Telegramnachrichten, gemeinsame Repositorymedien und
vorhandene Backups werden nicht gelöscht. Fällige Geheimagenten-Deletejobs
bleiben bis zum Löschversuch erhalten.

## 13. Fehlerbehebung

| Symptom | Prüfung | Maßnahme |
|---|---|---|
| `generator_status=missing` | Python-, Script- und Env-Pfade | absolute Nicht-Symlink-Pfade und Rechte korrigieren |
| Contract inkompatibel | `--contract-capabilities --json` | Generator und TeeBotus gemeinsam aktualisieren |
| `lock_status=held` | laufenden Generator/Worker prüfen | nicht doppelt starten; Lease/Prozess regulär auslaufen lassen |
| Katalog degradiert | `catalog-rebuild --dry-run` | aktiven Plattform-State, `origin/main`, Archiv- und Medienmanifest korrigieren, dann `--apply` |
| Queue wächst | Jobarten und letzten Fehler prüfen | Provider/Telegram beheben; keine Jobs manuell aus Vaultdatei löschen |
| Deletejobs warten | Fälligkeit/Telegramfehler prüfen | gezielten Drain ausführen |
| Subscription pausiert | Telegramroute und 403 prüfen | User muss Bot entsperren und Subscription neu aktivieren |

Fällige Löschjobs gezielt nachholen:

```bash
teebotus-wirtelprimpf worker-once --instances-dir instances \
  --instance WirtelprimpfBot --job-types delete_message --drain-due --json
```

`retry_wait` liefert Exitcode `1`; erst Exitcode `0` bedeutet vollständig
abgearbeiteten Drain.

## 14. Rollback

1. Neue Story-/Geheimagentenanforderungen stoppen: Featureflag `false` setzen.
2. Vor Shutdown fällige Deletejobs mit obigem Drain ausführen.
3. TeeBotus regulär stoppen; keinen Generatorprozess hart übergehen, solange er noch ein Result schreibt.
4. Auf bekannten TeeBotus-/Generatorcommit wechseln. Kein `git reset --hard` bei ungesicherten Arbeitsständen.
5. Bei Datenrollback nur konsistente gemeinsame Backups samt passenden Schlüsseln restaurieren.
6. Doctor und Status ausführen, dann Feature kontrolliert wieder aktivieren.

Preflight- und Doctor-Schritte pushen nichts und kontaktieren weder Telegram noch
OpenAI. Ein ausdrücklich gestarteter Storyjob darf gemäß Generatorvertrag das
Bild als Releaseasset sowie Text und Manifest im aktiven Archiv publizieren;
Geheimagentenjobs verwenden immer `publish=false`.
