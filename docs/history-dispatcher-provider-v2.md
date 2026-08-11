# History-Dispatcher Provider-v2-Cutover

**Stand:** 4. August 2026
**Schnitte:** `TB-HD-01-provider-v2-adapter-foundation`, `TB-HD-02-provider-v2-cutover`, `WP-070`
**Serververtrag:** `History-Dispatcher/docs/contracts/telegram-worker-v2.md`
**Provider-Schema:** `2`

## 1. Zweck und Eigentümerschaft

TeeBotus ist ein explizit auswählbarer Telegram-Transportworker des zentralen
History-Dispatchers.

History-Dispatcher collects. TeeBotus besitzt keine aktive Codex-JSONL-Collection
mehr und transportiert nur, wenn `provider=teebotus` beziehungsweise der
explizite Modus `TEEBOTUS_HISTORY_DISPATCHER_MODE=provider_v2` gewählt wurde.
Der alte TeeBotus-Collector bleibt deaktiviert.

Der History-Dispatcher besitzt:

- Event und verschlüsselte Payload;
- Route-Plan und unveränderliche Providerbindung;
- Target- und Recipient-Deliveries;
- Claim, Lease und Attempt;
- Idempotenz, Retry, Backoff und Quarantäne;
- Aggregation und Reconciliation.

TeeBotus besitzt:

- private Account- und Messenger-Routen;
- die konkrete Telegramzustellung;
- lokale Auflösung autorisierter Admin-Accounts;
- den verschlüsselten Callback-Spool.

Der Adapter unterstützt genau:

```text
provider = teebotus
target = telegram
capability = history-dispatcher-telegram-v2
schema_version = 2
```

Ein TeeBotus-Worker claimt ausschließlich für `target=telegram` geplante
Deliveries über diese feste Providerbindung. Er kann weder andere Targets noch
einen frei gewählten Provider claimen. Es gibt keinen automatischen
Cross-Provider-, Bridge- oder Legacy-Fallback.

## 2. Aktivierung

Der produktive, explizite Modus lautet:

```bash
TEEBOTUS_HISTORY_DISPATCHER_MODE=provider_v2
```

Die bestehenden Modi bleiben unverändert:

```text
legacy
shadow
bridge
provider_v2
```

Unbekannte Werte fallen weiterhin auf `legacy`. Ein Fehler innerhalb von
`provider_v2` aktiviert jedoch keinen anderen Modus; der Lauf schlägt
fail-closed fehl oder bleibt durch den Callback-Spool blockiert.

Vor neuen Provider-v2-Claims leert der Worker kompatible Legacy-Events auf
demselben Bridge-Objekt. Ein fehlgeschlagener Legacy-Flush blockiert neue
Provider-Sends und erzeugt einen blockierten Heartbeat; kein Callback wird
stillschweigend verworfen oder umgangen.

Der Queuepoller ist von der Collection getrennt und standardmäßig nicht
aktiviert:

```bash
teebotus-history-provider-v2-systemd --repo-root /home/user/TeeBotus --print
teebotus-history-provider-v2-systemd --repo-root /home/user/TeeBotus --enable
```

Der Provider-v2-Timer startet ausschließlich:

```bash
python -m TeeBotus.admin codex-history dispatch \
  --instances-dir /home/user/TeeBotus/instances \
  --instance TeeBotus_Logger --limit 20
```

Er liest keine Codex-Sessiondateien und erzeugt keine lokale History. Zum
Stoppen gelten getrennte Befehle:

```bash
# Standardmäßige systemweite Legacy-Installation:
sudo systemctl disable --now \
  teebotus-codex-history-collector.service \
  teebotus-codex-history-collector.timer \
  teebotus-codex-history-collector-scan.service

# Nur bei einer früheren --user-unit-Installation:
systemctl --user disable --now teebotus-codex-history-collector.service \
  teebotus-codex-history-collector.timer \
  teebotus-codex-history-collector-scan.service
systemctl --user disable --now teebotus-history-provider-v2.timer \
  teebotus-history-provider-v2.service
```

Für die native Dispatcher-Providerwahl bleibt der Provider-v2-Timer aus; nur
bei einer bewusst gewählten `provider=teebotus`-Route wird er explizit gestartet.

## 3. Provider-v2-Operationen

```text
provider.v2.claim
provider.v2.reclaim
provider.v2.renew
provider.v2.register_recipients
provider.v2.record_recipients
provider.v2.complete
provider.v2.heartbeat
```

Alle Operationen laufen ausschließlich über Socketprotokoll v2. Der
Unix-Socket-Client übernimmt für diese Mutationen explizite Request-IDs.
Beim Replay wird exakt dieselbe Kombination aus Operation, Body und Request-ID
verwendet, bis ein gezielter Reclaim einen neuen Attempt und damit eine neue
phasen- und Attempt-gebundene Request-ID erzeugt.

Die Provideroperationen sind eine Kompatibilitätsfassade auf denselben
Target-/Recipient-Zeilen wie der kanonische Telegramvertrag. Es existiert keine
zweite Queue. Requestbodys sind digestgebunden, Replayantworten verschlüsselt
und Claimtokens im zentralen Store nur als Digest gespeichert.

## 4. Fail-closed Batchworker

Vor einem neuen Claim führt der Worker folgende Reihenfolge aus:

1. verschlüsselten Provider-Callback-Spool flushen;
2. bei unresolved Callback alle neuen Claims und Sends blockieren;
3. aktuell routbare private Recipientrefs lokal bestimmen;
4. ohne routbare Empfänger keinen Claim anfordern;
5. Workerheartbeat `polling` melden;
6. provider- und capabilitygebunden claimen;
7. opaque Recipientrefs unter dem Claim registrieren;
8. bereits erfolgreiche oder `possible_duplicate`-Empfänger ausschließen;
9. Lease vor jedem noch offenen Transport verlängern;
10. Telegramtransport ausführen;
11. Recipientresultate vor der Targetcompletion persistieren;
12. gespultes Recipientresultat blockiert Completion und Batch;
13. Targetcompletion melden;
14. gespulte Completion blockiert den Batch;
15. abschließenden Heartbeat melden.

Der Worker verwendet stabile, phasen-, Target- und Attempt-gebundene
Request-IDs. Ein Transportfehler wird in ein begrenztes Recipientresultat
übersetzt und beendet nicht unkontrolliert den Workerprozess.

Vor Schritt 6 prüft TeeBotus nochmals, dass mindestens eine autorisierte
private Telegramroute existiert. Ohne Route wird keine zentrale Delivery
geclaimt. HTTP 429 wird als `rate_limited` samt begrenztem
`retry_after_seconds` bis zur zentralen Completion weitergereicht.

## 5. Claimprüfung

`claim_provider_v2` setzt Target, Provider und Capability intern fest. Die
Antwort wird fail-closed geprüft:

- Provider-API-Schema muss `2` sein;
- Target muss `telegram` sein;
- Provider muss `teebotus` sein;
- Capability und Binding müssen `history-dispatcher-telegram-v2` enthalten;
- Worker-ID muss dem anfragenden Worker entsprechen;
- Target-Deliveries dürfen nicht doppelt vorkommen;
- Claimtoken muss formell gültig sein;
- Payload und Recipientlisten müssen die erwartete Struktur besitzen;
- doppelte Recipientrefs werden abgewiesen.

Der Claimtoken wird nur im Speicher oder AES-GCM-verschlüsselt im
Provider-Callback-Spool gehalten.

## 6. Opaque Recipientrouten

TeeBotus löst private Admin-/Accountrouten lokal auf. Gegenüber dem
History-Dispatcher erscheinen ausschließlich opaque Accountreferenzen. Rohe
Chat-IDs, Bot-Tokens und private Accountobjekte sind kein Teil des
Providervertrags.

Bereits erfolgreiche Recipientrefs werden vom zentralen Store getrennt
zurückgegeben und nicht erneut gesendet. Der Zustand `possible_duplicate`
autorisiert ebenfalls keinen neuen Send und bleibt bis zur Reconciliation
blockierend.

Telegram-Message-IDs werden vor der zentralen Persistenz in einen stabilen
opaque `message_ref_key` überführt.

## 7. Verschlüsselter Callback-Spool

Provider-Callbacks können Claimtokens enthalten. Dafür existiert ein eigener
`ProviderCallbackSpool`, getrennt vom Legacy-`CallbackSpool`.

Eigenschaften:

- separater per-instance Secret-Purpose
  `history-dispatcher-provider-v2-callback-spool`;
- exakt 32 Byte Secret;
- AES-256-GCM mit zufälligem 96-Bit-Nonce;
- Instanzname und Formatmagic als Additional Authenticated Data;
- Verzeichnis `0700`, Dateien `0600`;
- atomare owner-only Anlage und Verzeichnis-fsync;
- maximal 256 KiB Klartext pro Callback;
- identische Event-ID akzeptiert nur identischen entschlüsselten Inhalt;
- beschädigte, fremde oder nicht authentifizierbare Dateien werden nicht
  ausgeführt;
- erfolgreicher Replay löscht und synchronisiert die Spooldatei.
- verbleibende `.bin`-Dateien melden den Flush weiterhin als fehlgeschlagen,
  auch wenn die begrenzte Flush-Charge vollständig verarbeitet wurde.

Damit liegt ein Claimtoken niemals im Klartext auf Platte.

## 8. Callback-Rebind nach Leaseablauf

Nach einem externen Telegram-Accept kann der zugehörige Recipient- oder
Completioncallback länger als die Claim-Lease im verschlüsselten Spool liegen.
Der alte Claimtoken ist dann korrekt ungültig.

Jedes spoolbare Provider-v2-Envelope enthält deshalb zusätzlich:

```text
target_delivery_id
provider_id = teebotus
worker_id
capability_version = history-dispatcher-telegram-v2
previous_attempt_no
```

Der Flush versucht zunächst immer den exakten ursprünglichen Callback. Nur bei
eindeutigen Claimablauf-Fehlern wird `provider.v2.reclaim` verwendet:

```text
claim has expired
not actively claimed
claim maximum lifetime has elapsed
```

Andere Transport-, Berechtigungs- oder Protokollfehler lösen keinen Reclaim aus
und lassen den Spool unverändert blockierend bestehen.

Protocol v2 transportiert dafür nur die stabilen Reason-Codes
`claim_expired`, `claim_unavailable` und `claim_max_lifetime`. Interne
Exceptiontexte bleiben an der Servergrenze maskiert.

Ein erfolgreicher Reclaim muss:

- dieselbe Target-Delivery zurückgeben;
- Provider `teebotus` und passende Capability besitzen;
- exakt den nächsten Attempt liefern;
- `reconciliation_only=true` enthalten;
- einen neuen One-shot-Claimtoken liefern.

Anschließend wird die bestehende Spooldatei atomar und erneut verschlüsselt auf
folgenden Stand umgeschrieben:

- neuer Claimtoken;
- neue Attemptnummer;
- neue attemptgebundene Callback-Request-ID;
- unveränderte ursprüngliche Callbackoperation und Fachdaten.

Danach wird ausschließlich der ursprüngliche Recipient- oder
Completioncallback replayt. Ein `reconciliation_only`-Claim wird niemals an den
Sendadapter übergeben und autorisiert keinen neuen Telegram-Send.

Läuft ein Telegramclaim mit bereits registriertem offenem Empfänger ab, setzt
der zentrale Store diesen konservativ auf `possible_duplicate`. Ein normaler
Poll kann ihn damit nicht erneut senden. Nur der exakte Reclaim dieses
Callback-Envelopes darf den Zustand zur Reconciliation kurz claimen.

Scheitert der Callback nach erfolgreichem Rebind erneut, bleibt das bereits auf
den neuen Attempt umgeschriebene verschlüsselte Envelope bestehen. Ein späterer
Flush setzt damit am aktuellen Attempt fort, statt den alten Token erneut zu
verwenden.

## 9. Dry Run und Legacykompatibilität

Ein Dry Run des Codex-History-Pfads:

- fordert keinen Providerclaim an;
- berührt keinen Claimtoken;
- sendet keine Telegramnachricht;
- zeigt nur geplante beziehungsweise gespiegelte Zustände.

Die Modi `legacy`, `shadow` und `bridge` behalten ihre bisherigen Operationen
und Semantik. Der neue Provider-v2-Worker nutzt nicht das globale
`dispatch.claim` als Socketoperation und fällt bei Fehlern nicht darauf zurück.
Serverintern verwendet die Providerfassade jedoch absichtlich denselben
target-spezifischen Claimstore.

## 10. Gemeinsamer Fixture- und Fault-Korpus

```text
tests/fixtures/provider-v2/contract.json
```

Der Fixture ist byte-identisch zum History-Dispatcher-Vertrag und enthält
unter anderem `provider.v2.reclaim`. Er verwendet ausschließlich künstliche
opaque Referenzen.

Abgedeckte Fehlerfälle:

- kein Claim ohne routbare private Route;
- Provider-/Capability-/Binding-Mismatch;
- erfolgreicher Empfänger wird nicht erneut gesendet;
- `possible_duplicate` wird nicht erneut gesendet;
- `possible_duplicate` bleibt bei Completion erhalten und wird nicht falsch zu
  `delivered` hochgestuft;
- Partial- und Failed-Retries enden am zentralen `max_attempts` in Quarantäne;
- Telegram-`Retry-After` oberhalb des zentralen Backofflimits wird gekappt und
  blockiert keinen Callback;
- unresolved Callback-Spool blockiert neue Sends;
- gespulter Recipientcallback verhindert Completion;
- gespulte Completion blockiert den Batch;
- Claimablauf nach externem Accept;
- gezielter Reclaim derselben Target-Delivery;
- atomarer verschlüsselter Rebind auf neuen Token und Attempt;
- non-expiry Fehler lösen keinen Reclaim aus;
- leerer oder stale Reclaim lässt den ursprünglichen Callback blockiert;
- Worker übergibt die Attemptnummer an alle spoolbaren Callbacks;
- kein Claimtoken im Klartext auf Platte.

## 11. Signierter WP-070-Telegram-Canary

Der owner-autorisierte Canary ist ein separater Adminpfad und verwendet weder
den normalen Codex-History-Outboxpfad noch einen Legacy-/Breitclaim-Fallback:

```bash
python -m TeeBotus.admin wp070-canary preview \
  --instances-dir "$INSTANCES_DIR" --instance TeeBotus_Logger \
  --canary-id "$CANARY_ID" --recipient-id-hash "$RECIPIENT_ID_HASH" \
  --format json --output "$AUTHORIZATION_JSON"

python -m TeeBotus.admin wp070-canary apply \
  --instances-dir "$INSTANCES_DIR" --instance TeeBotus_Logger \
  --authorization-json "$AUTHORIZATION_JSON" --format json \
  --output "$EVIDENCE_JSON"
```

`preview` lädt die Projekt-Dotenv nur als Defaults, verlangt genau eine
status-auth-autorisierte, nicht abgewählte private Telegramroute mit
konfiguriertem Senderslot und führt keinen Claim, Send oder fachlichen Write
aus. `--output` erzeugt oder überschreibt ausschließlich eine owner-only
reguläre Einzel-Link-Datei ohne Symlinkfolge. Vor Route, Bridge, Claim oder Send
prüfen `preview` und `apply` den vollständigen Ausgabepfad. Der Pfad wird ab
Root mit `openat`, `O_DIRECTORY` und `O_NOFOLLOW` geöffnet; jede Komponente muss
Root oder der aktuellen UID gehören. Gruppen-/weltbeschreibbare Komponenten
sind verboten, außer Root-eigenen Sticky-Verzeichnissen mit `/tmp`-Semantik als
Vorfahren; der finale Parent muss der aktuellen UID gehören und darf nicht
gruppen-/weltbeschreibbar sein. Beim atomaren Write bleiben alle
Verzeichnisdeskriptoren gebunden, und jede Parent/Child-`dev`/`ino`-Zuordnung
wird direkt vor dem Replace erneut geprüft. Vertrauensgrenze: Root und Prozesse
derselben UID sind vertrauenswürdig; getrennte Benutzer erhalten entlang eines
akzeptierten Pfads kein Rename-Recht. Die Ausgabe enthält nur kanonische Hashes,
feste Enums und UTC-Zeitstempel.
Der HMAC-Schlüssel wird domain-separiert aus dem bestehenden verschlüsselten
Provider-Callback-Spool-Secret abgeleitet. Die Autorisierung läuft nach
höchstens fünf Minuten ab. Der Route-Fingerprint bindet außerdem eine
domain-separiert gehashte Telegram-Sender-Credential-Identität; ein Tokenwechsel
im selben Slot invalidiert die Autorisierung, ohne Tokenmaterial offenzulegen.

`apply` liest die signierte Autorisierung ausschließlich von stdin oder aus
einer owner-only regulären Datei. Vor dem ersten Providercall prüft es Schema,
HMAC, Ablauf, Zukunftsabweichung, Instanz, Status-Autorisierung, Senderslot und
den neu berechneten Route-Fingerprint. Danach beweist ein rein lesender Gate,
dass der verschlüsselte Provider-Callback-Spool leer ist. Pending, beschädigte
oder nicht prüfbare Einträge stoppen vor Heartbeat und Claim; der Canary flusht
keine fremden Callbacks. Erst danach erlaubt er ausschließlich den paused-only
`provider.v2.claim` mit `limit=1` und exakten Canary-Metadaten.

Der Worker registriert genau den gebundenen Recipient, erneuert genau einmal,
sendet höchstens einmal, meldet genau ein Recipientresultat und eine
Completion und verlangt anschließend einen frischen leeren zweiten Claim. Nur
ein erfolgreicher Telegramresultatwert mit nichtleerer Message-Referenz wird
als `delivered` akzeptiert. Die rohe Referenz wird sofort gehasht und nie in
Ausgabe oder Rollout-Evidenz übernommen. Leere, außergewöhnliche oder unklare
Resultate werden `possible_duplicate` und autorisieren keinen automatischen
zweiten Send. Erfolgreiche externe Zustellung bleibt irreversible
Audit-Evidenz; WP-070 definiert keinen Delete-Pfad.

## 12. Appletgrenze

Das TeeBotus-Applet zeigt Dispatcherstatus nur lesend. Collect, Config-Apply,
Retry, Delete und Dispatcher-Servicekontrolle sind dort entfernt. Zustands-
änderungen bleiben bei CLI, Backend und bestätigten Adminpfaden.

Dieser Cutover verwaltet keine History-Dispatcher-Bot-Credentials. TeeBotus
bleibt Besitzer privater Telegramrouten und Transportdaten.
