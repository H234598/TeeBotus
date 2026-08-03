---
title: TeeBotus – Wirtelprimpf Telegram Bot Ausführungsplan
date: 2026-07-30
updated: 2026-08-03
status: in-progress-current-main-integration
worktree: /home/teladi/codex_worktrees/TeeBotus-wirtelprimpf-integration
branch: agent/wirtelprimpf-bot-current-main
baseline: 9c7971c811b33a669431454ed40927481ecaec5b
master_plan: /home/teladi/Dokumente/Obsidian_Vaults/Teladi_Programming/Projekte/Wirtelprimpf (Katzenbilder)/Baupläne!/Wirtelprimpf-Telegram-Bot-Implementierungsplan.md
master_plan_priority_section: 24
repository: H234598/TeeBotus
requirements:
  - R-001
  - R-002
  - R-003
  - R-004
  - R-005
  - R-006
  - R-007
  - R-008
  - R-010
  - R-011
  - R-012
  - R-020
  - R-021
  - R-022
  - R-023
  - R-024
  - R-030
  - R-031
  - R-040
  - R-050
  - R-051
  - R-060
  - R-061
  - R-062
  - R-063
  - R-064
---

# TeeBotus – Wirtelprimpf Telegram Bot Ausführungsplan

> [!important] Verbindliche Quellenreihenfolge
> 1. Explizite Benutzerentscheidungen vom 31. Juli und 1. August 2026.
> 2. Abschnitt 24 des ungekürzten Masterplans.
> 3. Tasks 1–22 und Kapitel 1–23 des Masterplans.
> 4. Dieser repositoryspezifische Ausführungsplan.
>
> Dieser Plan ist eine additive Ausführungssicht. Er löscht oder verkürzt den Masterplan nicht.

## 1. Ausführungsrahmen

- Arbeitsort: `/home/teladi/codex_worktrees/TeeBotus-wirtelprimpf-integration`.
- Branch: `agent/wirtelprimpf-bot-current-main`.
- Ausgangspunkt: lokales `main@9c7971c811b33a669431454ed40927481ecaec5b`; das frisch geprüfte `origin/main@75917fa99a1b0992370882ea0b2796538a38b79c` liegt 197 Commits dahinter.
- Die Originalarbeitskopie `/home/teladi/TeeBotus` bleibt unangetastet.
- Keine echten Telegram-, OpenAI-, GitHub- oder Cloudflare-Aufrufe.
- Keine vorhandenen Secrets lesen oder ausgeben.
- Keine Botinstanz und keinen Dienst starten.
- Kein Push, Pull Request, Merge, Install oder Deploy in diesem Track.
- Jede Produktänderung folgt testgetrieben `RED -> GREEN -> REFACTOR`.
- Tests prüfen beobachtbares Verhalten. Quelltext-Greps und reine Konstanten-/Copy-Change-Detector sind keine Abnahmetests.
- Kleine, eigenständig prüfbare Commits; vor jedem Commit frische betroffene Tests, Ruff und mypy.
- Die vollständige Repo-Suite ist das Abschlussgate dieses Tracks.

## 2. Aktuelle Architektur nach Abschnitt 24

| Verantwortung | Repository/Quelle | TeeBotus-Vertrag |
|---|---|---|
| Generator, Storyzustand, Capabilities, Request-Idempotenz, Releasepublisher | `H234598/Wirtelprimpf-generator` | TeeBotus ruft ausschließlich den versionierten JSON-Subprozessadapter mit fester Argumentliste auf. |
| Aktives Publikationsarchiv | derzeit `H234598/Wirtelprimpf-0001` | Archiv wird aus validiertem Katalog/Manifest aufgelöst, nicht als Katzenbilderpfad verdrahtet. |
| Medien | GitHub-Releaseassets | `main` des Archivs ist keine Bildquelle; keine Git-PNG-Scans. |
| Medienindex | `media-manifest.json` Schema `1.0.0` | URL, Repo, Release-Tag, Assetname, MIME, Bytezahl und SHA-256 werden validiert. |
| Archivindex | `archive-manifest.json` und `publication-catalog.json` | Nur verifizierte, aktive Archive dürfen als Links oder Medienquellen erscheinen. |
| Telegramruntime | `H234598/TeeBotus` | Account-State, verschlüsselte Jobs, Menü, Quoten, Digest, Export und Löschqueue. |
| Hub | `https://wirtelprimpf.telacore.org/` | Fester, validierter HTTPS-Hauptlink. |
| Generatorcode | `https://github.com/H234598/Wirtelprimpf-generator` | `/repo` bezeichnet Generatorcode; Publikationsarchiv ist ein eigener Button/Link. |

### Release-only-Invarianten

- Keine normale Medienauswahl aus Git-getrackten PNG-Dateien.
- Noch nicht manifestierte lokale Stagingdateien sind weder Zufallsbild-, Digest- noch Exportquelle.
- Telegram nutzt bevorzugt eine manifestierte Webvariante unter dem Fotolimit; Originale nur für bewussten Download/Export.
- Remote-Medien werden in einen privaten, begrenzten Cache geladen und vor Versand gegen den manifestierten SHA-256 geprüft.
- Der Downloader akzeptiert nur HTTPS-URLs unter `github.com/H234598/Wirtelprimpf-<vier Ziffern>/releases/download/<tag>/<asset>` beziehungsweise eine später ausdrücklich freigegebene äquivalente GitHub-Assetdomain.
- Redirects, Credentials in URLs, unerwartete Content-Types, Übergröße und Hashfehler sind fail-closed.
- Geheimagentenmedien haben einen getrennten Manifest-/Release-Namensraum und gelangen nie in Zufall, Hub oder normalen Digest.
- Ein Releaseupload mit anschließendem Manifest-/Storycommitfehler bleibt idempotent wiederaufnehmbar; kein Asset und keine Telegramnachricht werden absichtlich dupliziert.

## 3. Historische Rebaseline-Befunde vor der ersten Ausführung

> [!note] Historischer Snapshot vom 1. August 2026
> Dieser Abschnitt beschreibt ausschließlich den damaligen Worktree
> `/home/teladi/codex_worktrees/TeeBotus-wirtelprimpf-bot`, den Branch
> `agent/wirtelprimpf-bot` und die Basis `75917fa99a1b0992370882ea0b2796538a38b79c`.
> Er ist keine aktuelle Ausführungssicht; verbindlich sind Frontmatter, Abschnitt 1,
> die aktuelle Taskstatusmatrix und die Ledgerzeilen vom 3. August 2026.

| Bereich | Beobachteter Stand in `75917fa9` | Konsequenz |
|---|---|---|
| Account-State | Historisch waren `read_agent_state()` und `write_agent_state()` nur einzeln geschützt; aktuell bündelt `mutate_agent_state()` Read-Modify-Write unter dem bestehenden Account- und Backendlock. | Task 7 ist `complete-local-root-reviewed`. |
| Telegram-Foto | `SendAttachment`/`sendDocument` vorhanden, kein `SendPhoto`. | Task 8 offen. |
| Callback-Länge | `_telegram_callback_data()` schneidet über 64 UTF-8-Bytes still ab. | Muss Fehler werfen; kein semantisch beschädigtes Token. |
| Callback-ID | Callback wird als synthetische Nachricht erzeugt; `event_id` verwendet derzeit die Nachrichten-ID. | Callback-Query-ID muss die Idempotenz-ID werden. |
| Callback-Ack | Polling quittiert Callback Query bereits früh. | Verhalten charakterisieren und gegen spätere Regression schützen; nicht doppelt implementieren. |
| Botkommandos | Kein `setMyCommands()`-Clientpfad. | Task 8 offen. |
| Runtimefeatures | Historisch fehlten Featurevertrag und Lifecycle; aktuell liefern `RuntimeFeature` und `TelegramRuntimeBridge` den generischen Hook samt Start/Stop-Grenze. | Task 9 ist `complete-local-root-reviewed`. |
| Wirtelprimpf-Paket | Config, Models, State und zentrale Copy liegen unter `TeeBotus/features/wirtelprimpf/`; Git-Worktrees werden funktional mit isoliertem Gitbinary/Environment statt per Markerform geprüft. | Task 10 ist `complete-local-root-reviewed`; Tasks 11–22 offen. |
| Verschlüsselung | `EncryptedJsonVault`, accountbezogene `flock`-Locks und zweckgebundene Vaultkeys existieren. | Wiederverwenden; keinen parallelen Kryptostack bauen. |
| Katalog | Kein Wirtelprimpf-Katalog. | Task 13 muss Release-only-Manifeste statt Git-PNGs verwenden. |
| Archivfixture | `Wirtelprimpf-0001/media-manifest.json`: Schema `1.0.0`, Release-URLs, Original + Varianten, Storypfade. | Kleine kanonische Fixture aus realem Schema ableiten, nicht 1,5-MB-Manifest kopieren. |
| Baselineprüfung | Pytest ist vollständig grün; der repositoryweite Ruff-Gate ist bereits vor Featurecode rot. Mypy und pip-audit sind in der vorhandenen Python-3.13-Umgebung nicht installiert. | Gemäß Ausführungsauftrag beginnt kein Produktcode ohne Entscheidung zum roten/unvollständigen Baseline-Gate. |

## 4. Ehrliche Taskstatusmatrix

| Mastertask | TeeBotus-Anteil | Status | Gate/Evidenz |
|---:|---|---|---|
| 1 | Worktree/Plan/Baseline | `complete-local` | Basis `9c7971c8`; Fullsuite: 5032 passed, 3 skipped, 17 subtests, Exit 0 in 478.18 s; lokales `origin/main` liegt 197 Commits zurück. |
| 7 | Atomare Account-State-Mutation | `complete-local-root-reviewed` | Replaycommits `248d5412` und `96ffbbd7`; 433 geforderte Tests plus expliziter Primary-Bytevertragstest; Code-Spec und Qualität im Rootreview ohne offene Findings. |
| 8 | Fotoaction, Kommandos, Callback-Idempotenz | `complete-local-root-reviewed` | Replayquelle `ab276fcc`; aktuelle Integrationsmatrix: 392 passed, 17 subtests; Code-Spec und Qualität im Rootreview ohne Produktcode-Findings. |
| 9 | Generischer RuntimeFeature-Hook | `complete-local-root-reviewed` | Replayquelle `f54db8b8`; aktuelle Integrationsmatrix: 749 passed, 17 subtests; T9-FEATURE-01 bis T9-FEATURE-04 sowie Code, Security und Lifecycle im Rootreview ohne Produktcode-Findings. |
| 10 | Config, State, Models, Copy, Beispielinstanz | `complete-local-root-reviewed` | Replay `9b18258a`, Härtung `efc9d6d1`, Securityfix `d01e1535`; aktuelle Integrationsmatrix: 648 passed; Root-Re-Review sauber, 1/5 Findings geschlossen. |
| 11 | Sicherer Generatorclient | `pending` | Cross-Repo-Vertrag/Fixtures mit Generatortrack synchronisieren. |
| 12 | Verschlüsselter JobStore/Worker | `pending` | Auf bestehendem Vault/Lock aufbauen. |
| 13 | Rebuildbarer Release-only-Katalog | `pending` | Alte Git-PNG-Annahme vollständig verworfen. |
| 14 | Menü, Callbacks, Persönlichkeit | `pending` | Abhängig von Tasks 7–13. |
| 15 | Storyfluss und Quote | `pending` | Nach Grundlagenblock. |
| 16 | Zufall/Repo/Hub/Archivlink | `pending` | Drei Links sauber trennen. |
| 17 | Subscription/DST | `pending` | Nach Grundlagenblock. |
| 18 | Restartfähiger Digest | `pending` | Ausschließlich manifestierte Storymedien. |
| 19 | Storyexport | `pending` | Manifestzuordnung + Releaseassets. |
| 20 | Geheimagent/Delete-Queue | `pending` | Getrennter Release-Namensraum erforderlich. |
| 21 | Status/Datenschutz/Recovery | `pending` | Keine Identitäten/Routes/Secrets in Status. |
| 22 | Cross-Repo-E2E/Doku | `pending` | Keine echten Netz-/Provideraufrufe. |

## 5. Requirements- und Fixturevertrag

### 5.1 TeeBotus-Grundlagen

- `T7-STATE-01`: genau eine accountbezogene Sperrgrenze für Lesen, Mutator und Schreiben.
- `T7-STATE-02`: Mutatorfehler schreibt nichts; vorhandener Zustand bleibt entschlüsselbar.
- `T7-STATE-03`: Datei-, SQLite- und konfigurierte Collectionpfade behalten dieselbe Semantik.
- `T8-PHOTO-01`: `SendPhoto` serialisiert Bytes und Schutzflags verlustfrei durch das Dispatch-Journal.
- `T8-PHOTO-02`: Telegram nutzt `sendPhoto`; bestehende Attachments bleiben `sendDocument`.
- `T8-CB-01`: Callbackdaten über 64 Bytes werden abgelehnt statt abgeschnitten.
- `T8-CB-02`: Callback-Query-ID ist die Event-ID; frühes Ack bleibt vor Enginearbeit.
- `T8-CMD-01`: maximal 100 eindeutige, validierte ASCII-Kommandos.
- `T9-FEATURE-01`: Feature läuft nach Identitätsauflösung und Instruktionsladegate, vor generischen Produkt-/LLM-Pfaden.
- `T9-FEATURE-02`: `None` ist nicht zuständig; Featurefehler wird redigiert und beendet nicht Polling.
- `T9-FEATURE-03`: Start/Stop exakt einmal und in umgekehrter Stopreihenfolge.
- `T9-FEATURE-04`: Signal und Matrix ohne Features bleiben unverändert.

### 5.2 Wirtelprimpf-Grundlagen

- `T10-CONFIG-01`: standardmäßig aus; nur Instanz `WirtelprimpfBot` und Kanal Telegram.
- `T10-CONFIG-02`: Generatorpfad zeigt auf `Wirtelprimpf-generator`; Repo-URL ist `https://github.com/H234598/Wirtelprimpf-generator`.
- `T10-CONFIG-03`: Hubdefault ist `https://wirtelprimpf.telacore.org/`; Archivlink nur aus validiertem Katalog.
- `T10-STATE-01`: Wirtelprimpf verändert nur `agent_state["wirtelprimpf"]` und überschreibt kein unbekanntes zukünftiges Schema.
- `T10-COPY-01`: `/start` beginnt mit `Miau`; Erfolgsschnurren genau einmal; Hilfetext behauptet kein View-once.
- `T11-CLIENT-01`: feste argv, `shell=False`, private Request-/Resultdateien, minimale Environment-Allowlist.
- `T11-CLIENT-02`: Timeout beendet Prozessgruppe; Logs sind größenbegrenzt/redigiert.
- `T11-CLIENT-03`: Resultat, Request-ID, Schema, lokale Artefakte und Publikationsstatus werden streng geprüft.
- `T12-JOB-01`: Jobs verschlüsselt, geleast, idempotent und kapazitätssicher; keine Medienbytes im Store.
- `T12-JOB-02`: Polling wartet nie auf Generator, Medienfetch, Export oder Löschung.
- `T12-JOB-03`: vorhandenes valides Resultat setzt nach Restart bei Delivery fort.
- `T13-CATALOG-01`: Source of truth sind `publication-catalog.json`, `archive-manifest.json`, `media-manifest.json` und private bestätigte Stagingrecords.
- `T13-CATALOG-02`: URL/Repo/Release/Asset/MIME/Bytezahl/SHA werden validiert; keine Git-PNG-Scans.
- `T13-CATALOG-03`: Geheimagenten werden aus normalen Queries ausgeschlossen.
- `T14-UI-01`: vollständiges Hauptmenü, opaque `wp1:`-Tokens, Account-/Chatbindung, Ablauf und consume-once.
- `T14-UI-02`: Repo, Hub und aktives Archiv sind semantisch getrennt.

### 5.3 Kanonische lokale Testfixtures

Alle Fixtures sind klein, secretfrei, ohne echte Account-/Chatdaten und ohne Netzwerkzugriff:

```text
tests/fixtures/wirtelprimpf/
├── contract-capabilities-v1.json
├── story-success-v1.json
├── secret-agent-success-v1.json
├── publication-catalog-v1.json
├── archive-manifest-v1.json
├── media-manifest-v1.json
├── media-manifest-invalid-hash-v1.json
├── media-manifest-secret-agent-v1.json
└── runtime/
    ├── bin/python
    ├── generator/Sourcecode/wirtelprimpf_generator.py
    └── assets/
```

Fixture-Invarianten:

- `publication-catalog-v1.json` enthält genau ein verifiziertes aktives Archiv `Wirtelprimpf-0001` und die Domain `wirtelprimpf-0001.telacore.org`.
- `archive-manifest-v1.json` verwendet Schema `1.0.0`, Story 1–50, Buch 1–5 und zehn Storys je Buch.
- `media-manifest-v1.json` enthält mindestens ein normales Storyasset mit Original und 640er WebP-Variante; URL und Assetname stimmen bytegenau überein.
- Secret-Agent-Fixture verwendet getrennten Typ/Namensraum und wird in normalen Katalogqueries nicht sichtbar.
- Fakegenerator schreibt ausschließlich in ein temporäres Testroot und zeichnet argv/Environment secretfrei auf.
- Fakeassetloader liefert kontrollierte Bytes; er testet Redirect-, Übergrößen-, MIME- und Hashfehler ohne Internet.

## 6. Ausführungsblöcke

### Block A – Task 1: Plan und Baseline

- [x] Integrationsworktree, Branch und Basis gegen lokales `main@9c7971c8` verifiziert; `origin/main` liegt 197 Commits zurück.
- [x] Masterplan vollständig gelesen, einschließlich Abschnitt 24.
- [x] Keine zusätzlichen Repo-Anweisungsdateien im Worktree gefunden.
- [x] Repo-Ausführungsplan auf aktuelle Architektur rebaselined.
- [x] Dedizierte ignorierte `.venv` mit System-Site-Packages und editable TeeBotus `1.10.0` ohne Dependency-/Netzinstallation eingerichtet.
- [x] `.venv/bin/python -m pytest -q -p no:cacheprovider`: 5032 passed, 3 skipped, 17 subtests, Exit 0 in 478.18 s.
- [x] Historischen repositoryweiten Ruff-Lauf vom 1. August mit 52 bereits damals vorhandenen Befunden unten unverändert dokumentiert.
- [ ] `python -m mypy TeeBotus`.
- [ ] `python -m pip_audit`.
- [x] Baselinezahlen, Laufzeiten und Befunde hier eingetragen.

> [!success] Aktuelle Integrationsbaseline vom 3. August 2026
> Der netzisolierte Lauf im aktuellen Integrationsworktree bestand mit
> **5032 passed, 3 skipped, 17 subtests passed in 478.18 s**, Exitcode 0.
> Basis war das lokale `main@9c7971c811b33a669431454ed40927481ecaec5b`;
> das frisch geprüfte `origin/main` lag zu diesem Zeitpunkt 197 Commits zurück.

> [!warning] Historische Baseline-/Gateentscheidung vom 1. August 2026
> Die folgende Evidenz gehört zum alten Worktree und zur alten Basis; sie bleibt als
> unveränderte Ausführungshistorie erhalten und ist nicht die aktuelle Baseline.
>
> `python -m pytest -q` lief mit dem vorhandenen `/home/teladi/TeeBotus/.venv-py313/bin/python`
> vollständig durch: **4670 passed, 3 skipped, 17 subtests passed in 769.31 s**.
>
> `/home/teladi/.local/bin/ruff check .` endete mit Exitcode 1 und **52 Befunden** in bereits
> unveränderten Dateien. Beispiele: bestehende E402-Blöcke in `TeeBotus/admin/codex_history.py`,
> unbenutzte Imports, F541/E731/F841 sowie eine vom Ruff-Python-3.11-Parser beanstandete
> f-String-Syntax in `weather_context.py`. Dieser Track verändert diese fremden Altbefunde nicht.
>
> Der vorhandene Python-3.13-Venv enthält weder `mypy` noch `pip_audit`; die alten Launcher unter
> `/home/teladi/.local/bin/` brechen jeweils mit `ModuleNotFoundError` ab. Auftragsgemäß wurde nichts
> installiert. Root hat Entscheidung A freigegeben: Die 52 unveränderten Altbefunde bleiben als
> bestehende globale Schuld dokumentiert. Ab jetzt müssen alle von diesem Track geänderten
> Python-Dateien zieldateibezogen Ruff-grün sein; fokussierte Tests, passende Nachbartests und am Ende
> ein erneuter vollständiger pytest-Lauf sind verbindlich. Es wird keine neue globale Ruff-Schuld
> erzeugt.

### Block B – Task 7: Atomare Accountmutation

- [x] RED: Konkurrenztest mit mehreren Prozessen verliert keine Inkremente.
- [x] RED: Mutatorexception und ungültiges Rückgabeobjekt verändern Primary/Fallback nicht.
- [x] RED: Domainwert wird zurückgegeben; fremde Statekeys bleiben erhalten.
- [x] RED: SQLite-/Collectionbackend nutzt dieselbe Sperrgrenze.
- [x] GREEN: `_read_agent_state_unlocked()` und `_write_agent_state_unlocked()` extrahiert.
- [x] GREEN: `mutate_agent_state()` unter bestehendem Account- und Backendlock.
- [x] REFACTOR: keine Wirtelprimpf-Fachlogik in `accounts.py`.
- [x] Geforderte AccountStore-/Migrations-/Runtime-State-Matrix: 433 passed; zieldateibezogenes Ruff grün.
- [x] Review-Fixrunde 1: expliziter Test belegt, dass ein Mutationsfehler weder den nichtleeren Primary ersetzt noch dessen entschlüsselten State verändert; 1 passed, Ruff grün.
- [x] Replaycommits `248d5412` und `96ffbbd7` mit Evidenz; Rootreview sauber.

### Block C – Task 8: Telegram-Primitiven

- [x] RED: `SendPhoto`-Verhalten und Journal-Roundtrip.
- [x] RED: Callbacküberlänge, Callback-Event-ID und früher Ack.
- [x] RED: `setMyCommands`-Validierung und Serialisierung.
- [x] GREEN: Action, Adapter, API und Journal ergänzt.
- [x] REFACTOR: bestehende Attachment-/Text-/Replypfade unverändert gehalten.
- [x] Adapter-/Runner-/Journalregressionen und zieldateibezogenes Ruff grün; mypy gemäß Gateentscheidung nicht installiert.
- [x] Replayquelle `ab276fcc` integriert; aktuelle Pflichtmatrix: 392 passed, 17 subtests; Rootreview sauber.

### Block D – Task 9: RuntimeFeature

- [x] RED: handled, `None`, Fehlerisolation, Reihenfolge und Lifecycle.
- [x] RED: Signal/Matrix ohne Features unverändert.
- [x] GREEN: `TeeBotus/features/base.py`, Enginehook, Context und Bridge-Lifecycle.
- [x] REFACTOR: kein Wirtelprimpf-Import im Core/Engine.
- [x] Engine-/Runnerregressionen und zieldateibezogenes Ruff grün; mypy gemäß Gateentscheidung nicht installiert.
- [x] Replayquelle `f54db8b8` integriert; aktuelle Pflichtmatrix: 749 passed, 17 subtests; Rootreview sauber ohne Produktcode-Findings.

### Block E – Task 10: Config/State/Copy

- [x] RED: Defaults, Instanzgate, Wertebereiche, Pfad-/URL-Sicherheit; Kanalgate bleibt in der Feature-Fabrik von Task 14.
- [x] RED: State-Migration/future-schema-fail-closed, fremde Keys und read-only Fast-Path.
- [x] RED: beobachtbares Menü-/Hilfsverhalten nutzt zentrale Copy.
- [x] GREEN: Models, Config, State, Copy und secretfreie Beispielinstanz.
- [x] `.env.example` dokumentiert Generatorrepo, Hub und alle aktuellen Operatorwerte ohne Secret; Archivlinks bleiben kataloggeführt.
- [x] Fokussierte/Nachbartests und zieldateibezogenes Ruff grün; mypy gemäß Gateentscheidung nicht installiert; kleiner Task-10-Commit.
- [x] Funktionale `.git`-Härtung: Fake-Verzeichnis und Fake-`gitdir:` fail-closed; echte Haupt-/linked-Worktrees akzeptiert; fremde Unterordnergrenze abgelehnt.
- [x] Rootreview-Fixrunde 1: `GIT_DIR`/`GIT_WORK_TREE` und untrusted `PATH` isoliert; Finding geschlossen, Root-Re-Review sauber.

### Block F – Tasks 11–13: Client, Worker, Release-only-Katalog

- [ ] Contractfixtures mit Generatortrack synchronisieren; Schemaabweichung vor Code klären.
- [ ] Task 11 vollständig RED/GREEN/REFACTOR.
- [ ] Task 12 vollständig RED/GREEN/REFACTOR.
- [ ] Task 13 vollständig RED/GREEN/REFACTOR gegen reale Manifestform `1.0.0`.
- [ ] Downloader/Fakeassetloader deckt SSRF, Redirect, Hash, MIME und Limits ab.
- [ ] Je Task ein kleiner verifizierter Commit.

### Block G – Task 14: Menü, Tokens, Persönlichkeit

- [ ] CallbackTokenStore unter Accountmutation und Parallelität.
- [ ] Menü-/Befehls-/Privatchat-/Gruppengrenzen.
- [ ] Miau/Schnurr/Kraulpolicy mit injizierbarer Uhr/RNG.
- [ ] Generatorrepo, Hub und verifiziertes Archiv getrennt darstellen.
- [ ] Fabrik bleibt bei deaktiviertem Feature nebenwirkungsfrei.
- [ ] Tests, Ruff, mypy; kleiner Commit.

### Block H – spätere Mastertasks 15–22

- [ ] Storyquote/Delivery.
- [ ] Zufall/Links.
- [ ] Subscription/DST.
- [ ] Digest.
- [ ] Exporte.
- [ ] Geheimagent/Delete-Queue.
- [ ] Status/Privacy/Recovery.
- [ ] Cross-Repo-Fixtures/E2E/Runbook und vollständiges Gate E.

## 7. Evidenzledger

> [!note] Historische Ledgergrenze
> Alle Zeilen vom 1. August 2026 gehören zum alten Worktree
> `/home/teladi/codex_worktrees/TeeBotus-wirtelprimpf-bot`, Branch
> `agent/wirtelprimpf-bot`, Basis `75917fa9`. Sie bleiben erhalten; die aktuelle
> Integrationsausführung beginnt mit den Zeilen vom 3. August 2026.

| Zeitpunkt | Block | Befehl/Test | Ergebnis | Commit/Befund |
|---|---|---|---|---|
| 2026-08-01 | Worktree | `git rev-parse HEAD`, `git rev-parse origin/main`, `git status --short --branch` | identisch bei `75917fa9`, sauber | Planstart |
| 2026-08-01 | Planreview | vollständiger Masterplan 4781 Zeilen | Abschnitt 24 rebaselined alte Katzenbilder-/Git-PNG-Annahmen | dieser Plan |
| 2026-08-01 | Baseline | `/home/teladi/TeeBotus/.venv-py313/bin/python -m pytest -q` | Exit 0; 4670 passed, 3 skipped, 17 subtests; 769.31 s | Testbaseline grün |
| 2026-08-01 | Baseline | `/home/teladi/.local/bin/ruff check .` | Exit 1; 52 vorbestehende Befunde | Repositorygate rot |
| 2026-08-01 | Baseline | Python-3.13 `mypy`/`pip_audit` Verfügbarkeit | Module nicht installiert; keine Installation vorgenommen | Gate unvollständig |
| 2026-08-01 | Gateentscheidung | Root: Entscheidung A | Fortsetzung mit zieldateibezogenem Ruff, fokussierten/Nachbartests und finalem Full-pytest | Tasks 7–14 freigegeben |
| 2026-08-01 | Task 7 RED | `pytest tests/test_wirtelprimpf_state.py -vv` vor Implementation | 7 erwartete Fehlschläge: `mutate_agent_state` fehlt | RED bestätigt |
| 2026-08-01 | Task 7 GREEN | `pytest tests/test_wirtelprimpf_state.py -vv` | 7 passed | atomare Mutation |
| 2026-08-01 | Task 7 Regression | `pytest tests/test_account_store.py -q` | 331 passed | AccountStore |
| 2026-08-01 | Task 7 Regression | Engine-/Migration-/SQLite-Backup-Nachbartests | 300 passed, 1 skipped | keine Regression sichtbar |
| 2026-08-01 | Task 7 Ruff | `ruff check TeeBotus/runtime/accounts.py tests/test_wirtelprimpf_state.py` | Exit 0 | keine neue Ruff-Schuld |
| 2026-08-01 | Task 8 RED | fokussierte Primitiven-/Journal-/Callbacktests vor Implementation | Collectionfehler: `SendPhoto` fehlt | RED bestätigt |
| 2026-08-01 | Task 8 GREEN | Primitiven, Journal und Callback-Ack/-ID | 11 passed | Foto/Commands/Idempotenz |
| 2026-08-01 | Task 8 Regression | Adapter, Journal, Bot und TelegramRunner | 377 passed, 17 subtests | bestehende Telegrampfade stabil |
| 2026-08-01 | Task 8 Ruff | alle 7 geänderten Python-/Testdateien | Exit 0 | keine neue Ruff-Schuld |
| 2026-08-01 | Task 9 RED | `pytest tests/test_runtime_features.py -vv` vor Implementation | erwarteter Collectionfehler: `TeeBotus.features` fehlt | RED bestätigt |
| 2026-08-01 | Task 9 GREEN | `pytest tests/test_runtime_features.py -q` | 13 passed | Hookvertrag, Fehlerisolation, Flagtreue und Lifecycle |
| 2026-08-01 | Task 9 Security-Review | Log-Capture für Process/Start/Stop | Secretähnliche Exceptiontexte fehlen in Antwort und Logs; kein `exc_info` | nur Phase, Feature-/Fehlerklasse; Startfehler sanitisiert |
| 2026-08-01 | Task 9 Regression | RuntimeFeature, EngineIdentity, Bot und TelegramRunner | 518 passed, 17 subtests | leere Featureliste sowie Signal/Matrix stabil |
| 2026-08-01 | Task 9 Ruff | Featurepaket sowie alle geänderten Runtime-/Testdateien | Exit 0 | keine neue Ruff-Schuld |
| 2026-08-01 | Task 10 RED | Config-/State-/Copytests vor Implementation | erwartete Collectionfehler: `TeeBotus.features.wirtelprimpf` fehlt | RED bestätigt |
| 2026-08-01 | Task 10 GREEN | `pytest tests/test_wirtelprimpf_config.py tests/test_wirtelprimpf_state.py -q` | 87 passed | Defaults, Grenzen, Pfade, URLs, Copy, Migration und No-op-Read |
| 2026-08-01 | Task 10 Regression | AccountStore und Instructions | 349 passed | Verschlüsselungs-/Instruktionsnachbarn stabil |
| 2026-08-01 | Task 10 Ruff | Wirtelprimpf-Paket und beide Task-10-Testdateien | Exit 0 | keine neue Ruff-Schuld |
| 2026-08-03 | Integrationsbasis | Fetch, Branch-/Worktree- und Divergenzprüfung | Basis `9c7971c8`; `origin/main@75917fa9` liegt 197 Commits zurück | Worktree `/home/teladi/codex_worktrees/TeeBotus-wirtelprimpf-integration`; Branch `agent/wirtelprimpf-bot-current-main` |
| 2026-08-03 | Aktuelle Baseline | `.venv/bin/python -m pytest -q -p no:cacheprovider` | Exit 0; 5032 passed, 3 skipped, 17 subtests; 478.18 s | netzisoliert; TeeBotus-Metadaten `1.10.0` |
| 2026-08-03 | Task 7 Replay | Cherry-pick `12d3e2b3`, danach `c84d6c60` | konfliktfrei; stabiler Task-7-Patch-ID unverändert | `248d5412`, `96ffbbd7` |
| 2026-08-03 | Task 7 Regression | `pytest` für Wirtelprimpf-State, AccountStore, Account-Migration und Runtime-State | Exit 0; 433 passed; 33.97 s | `complete-local-root-reviewed` |
| 2026-08-03 | Task 7 Review-Fixrunde 1 | `pytest -q tests/test_wirtelprimpf_state.py::test_mutation_failure_never_replaces_primary_with_empty_state` | Exit 0; 1 passed | Primary bleibt nach Mutatorausnahme bytegleich, nichtleer und logisch unverändert; kein Produktionscode nötig |
| 2026-08-03 | Task 7 Qualität | targeted Ruff und `git diff --check` | Exit 0; getrackter Status sauber | keine neue Ruff-Schuld; Rootreview sauber |
| 2026-08-03 | Task 8 Replay | Cherry-pick `ab276fcc` | Konflikte in Runtimeimport, Journaltest und Plan semantisch aufgelöst | aktuelle Main-Sicherheits-/Dispatchersemantik erhalten |
| 2026-08-03 | Task 8 Regression | fünf geforderte Telegram-Primitiven-/Adapter-/Journal-/Bot-/Runner-Testdateien | Exit 0; 392 passed, 17 subtests; 21.43 s | netzisoliert; `complete-local-root-reviewed` |
| 2026-08-03 | Task 8 Ruff | alle 7 geänderten Pythonfiles | Exit 0 | keine neue Ruff-Schuld |
| 2026-08-03 | Tasks 7/8 Rootreview | Code-Spec- und Qualitätsreview | Task 7 sauber; Task 8 ohne Produktcode-Findings; Doku-Finding in Fixrunde 1 geschlossen | beide `complete-local-root-reviewed` |
| 2026-08-03 | Task 9 Preflight | Engine-/Bot-/Telegram-/Signal-/Matrix-Nachbartests vor Replay | Exit 0; 720 passed, 17 subtests; 54.10 s | netzisolierte Basis `da89c881` |
| 2026-08-03 | Task 9 Replay | Cherry-pick `f54db8b8` | Konflikte in Engine und Plan semantisch aufgelöst | aktuelle Main-Produkt-/Securitypfade erhalten |
| 2026-08-03 | Task 9 Konflikt-TDD | aktiver RouteTo-Pending-State gegen Featurepriorität | RED: RouteTo lief vor Feature; GREEN: 1 passed | Feature nach Instruktionsgate, vor generischem RouteTo/LLM; leere Featureliste unverändert |
| 2026-08-03 | Task 9 Regression | RuntimeFeature, Engine, Bot, TelegramRunner, Signal, Matrix und RouteTo | Exit 0; 749 passed, 17 subtests; 62.18 s | netzisoliert; `complete-local-root-reviewed` |
| 2026-08-03 | Task 9 Ruff | alle 6 geänderten Pythonfiles | Exit 0 | keine neue Ruff-Schuld |
| 2026-08-03 | Task 9 Rootreview | T9-FEATURE-01 bis T9-FEATURE-04; Code-/Security-/Lifecycle-Review | vollständig erfüllt; 0 Produktcode-Findings | `complete-local-root-reviewed`; keine Fixes am Produktcode |
| 2026-08-03 | Task 10 Preflight | Wirtelprimpf-State, AccountStore/-Migration, Runtime-State/-Config, LLM-/HF-Config und Instructions | Exit 0; 563 passed; 31.59 s | netzisolierte Basis `fed6135f` |
| 2026-08-03 | Task 10 Replay | Cherry-pick `e580bc45` | Plan-Konflikt semantisch aufgelöst; Tasks 7–9 reviewed und aktuelle Evidenz erhalten | Replaycommit `9b18258a` |
| 2026-08-03 | Task 10 Git-Härtung RED | echte Haupt-/linked-Worktrees plus Fake-Verzeichnis, Fake-`gitdir:` und fremder Unterordner | 2 erwartete Fehlschläge, 3 passed; Fake-Marker wurden akzeptiert | RED bestätigt |
| 2026-08-03 | Task 10 Git-Härtung GREEN | funktionales `git rev-parse --show-toplevel` mit exakter Resolve-Grenze, Timeout und Outputlimit | 5 passed; 0.54 s; Config/State anschließend 91 passed | Härtungscommit `efc9d6d1` |
| 2026-08-03 | Task 10 Regression | Task-10-, Account-, Migration-, Config-, State- und Instructions-Pflichtmatrix | Exit 0; 646 passed; 23.46 s | netzisoliert; später `complete-local-root-reviewed` |
| 2026-08-03 | Task 10 Qualität | Ruff über 7 geänderte Pythonfiles; Diff-, Secret-, Pfad- und Shellscan | Exit 0 | keine neue Ruff-Schuld; keine Secrets/Altpfade/unsicheren Shellaufrufe |
| 2026-08-03 | Task 10 Rootreview Fixrunde 1 RED | fremdes echtes `.git` plus `GIT_WORK_TREE=<fake repo>`; zusätzlich untrusted `PATH` | Reproduktion `BYPASS_ACCEPTED`; Regression: 2 failed, 2 passed | 1 Security-Finding bestätigt |
| 2026-08-03 | Task 10 Rootreview Fixrunde 1 GREEN | Git via `shutil.which("git", path=os.defpath)`, Subprozess mit leerem Environment | 4 passed; Config/State 93 passed | Securityfix `d01e1535` |
| 2026-08-03 | Task 10 Fixrunden-Regression | vollständige Task-10-Pflichtmatrix; Ruff; Diff-/Secret-/Pfad-/Shellscan | 648 passed in 22.33 s; alle Qualitätsgates Exit 0 | Finding technisch geschlossen |
| 2026-08-03 | Task 10 Root-Re-Review | Override-Reproduktion und Git-/Repo-Grenztests | Reproduktion `REJECTED`; Root: 14 Tests grün; lokal breiter Git-/Repo-Subset 19 passed | 1/5 Findings geschlossen; `complete-local-root-reviewed` |

## 8. Stop- und Eskalationsbedingungen

- Baseline rot: Befund dokumentieren und Root informieren, bevor Produktcode beginnt.
- Generatorfixture/Contract widerspricht dem Generatortrack: keine lokale Fantasieschnittstelle; synchronisieren.
- Bestehende Nutzeränderungen im Worktree: nicht überschreiben, Root informieren.
- Ein Test erfordert echte Netz-/Provideraufrufe: Testdesign korrigieren.
- Ein Pfad würde Secretwerte lesen oder loggen: sofort stoppen.
- Aufgaben außerhalb dieses Worktrees oder Push/Deploy werden nicht ausgeführt.
