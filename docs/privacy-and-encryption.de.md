# Datenschutz und Verschluesselung

TeeBotus stellt von Telegram-Sender-Erinnerungen auf accountweite Erinnerungen um. Die fachliche Grenze ist jetzt die TeeBotus-Account-ID innerhalb einer Instanz.

## Account-ID und Kommunikationswege

- Die Account-ID ist ein 128 Zeichen langer SHA-512-Hexwert aus Zufallsbytes.
- Die Account-ID ist kein Passwort, wird aber nicht in Gruppenchats ausgegeben.
- Telegram-User-IDs, Signal-UUIDs, Signal-Nummern und spaetere Kanaele werden als Kommunikationswege eines Accounts gespeichert.
- Zum Verknuepfen eines neuen Kommunikationswegs braucht man Account-ID plus Account-Secret.

## Account-Secret

- Das Account-Secret wird bei `/register` erzeugt und nur einmal im Privatchat gezeigt.
- Das Klartext-Secret wird nicht gespeichert.
- Gespeichert wird nur ein HMAC-SHA512-Verifier.
- Der HMAC-Pepper kommt pro Instanz aus dem Secret Service via `secret-tool`.
- `/rotate_secret` invalidiert das alte Secret.

## Verschluesselte Dateien

Strukturierte Account-Dateien werden mit AES-256-GCM verschluesselt. Die Schluessel liegen instanzgebunden im Secret Service.

Identity- und Account-Mapping nutzen den separaten Zweck:

```text
account-identity-mapping-key
```

Strukturierte Account-Memory nutzt den separaten Zweck:

```text
account-structured-memory-key
```

Verschluesselte strukturierte Memory-Dateien:

- `User_Memory_Index.json`
- `User_Memory_Entries.jsonl`
- `LLM_State.json` (`OpenAI_State.json` wird als Legacy-Name migriert)
- `Agent_State.json`
- `Proactive_Outbox.jsonl`
- `Proactive_Audit.jsonl`
- `Proactive_Dispatch_Results.jsonl`

Wenn das SQL-Account-Memory-Backend aktiv ist, werden strukturierte Memory-Zeilen und proactive JSONL-Collections in verschluesselten SQL-Zeilen statt als aktive JSONL-Dateien gespeichert; Exporte behalten die JSON/JSONL-Namen aus Kompatibilitaetsgruenden.

Auch Account-Index, Identity-Mapping, Secret-Verifier, Profile und Tombstones werden verschluesselt gespeichert.

## Interne operatorgepflegte Hinweise

Interne operatorgepflegte Hinweise sind eine separate Vertrauensebene. Sie werden Usern nicht mit internem Dateinamen offengelegt und sind nicht Teil der oben beschriebenen strukturierten verschluesselten Memory-Dateien.

## Was geschuetzt ist

Reiner Dateizugriff sieht bei strukturierten Dateien Ciphertext. Interne operatorgepflegte Hinweise und Runtime-Zugriff sind eigene Vertrauensebenen. Wer Zugriff auf den laufenden Prozess, Secret Service oder Debugger hat, kann weiterhin Plaintext erreichen, weil der Bot Daten zum Arbeiten entschluesseln muss.

## WirtelprimpfBot-Daten

- Accountbezogener Wirtelprimpf-State liegt unter `wirtelprimpf` in der verschluesselten `Agent_State.json`. Gespeichert werden Zeitzone, Digest-Abo, Quota-/Cooldown-Metadaten sowie kurzlebiger Dialog-/Callback-State.
- Generierungs-, Digest-, Storyexport- und Telegram-Loeschjobs liegen im verschluesselten instanzlokalen Vault `data/runtime/wirtelprimpf/jobs.json`. Aktive Jobs koennen Account-IDs, Lieferrouten, Message-IDs und Recovery-Checkpoints enthalten.
- Generator-`.meta.json`-Sidecars und der rebuildbare `catalog.sqlite3` enthalten Artefaktmetadaten, aber keine Account-, Chat-, Username-, Routen-, Prompt- oder Storyinhaltsfelder.
- Der Accountexport ergaenzt einen redigierten Abschnitt `wirtelprimpf` mit Abo, Zeitzone, Quota-Aggregaten und Loeschumfang. Callbackwerte, Job-IDs, Routen und Message-IDs werden ausgeschlossen.
- `Meine Wirtelprimpf-Daten löschen` verlangt eine ausdrueckliche consume-once-Bestaetigung. Passende Jobs werden zuerst markiert, danach wird der Accountsubstate entfernt und zuletzt die Jobbereinigung finalisiert. Startup-Recovery setzt eine unterbrochene Loeschung fort. Queued/admitting Jobs werden abgebrochen, laufende Lieferungen zur Stornierung markiert und faellige Geheimagenten-Loeschjobs nur bis zu ihrem Telegram-Loeschversuch behalten.
- Die Wirtelprimpf-Loeschung entfernt weder den TeeBotus-Account noch andere Account-Memory, gemeinsame Repositorymedien oder bereits zugestellte Telegramnachrichten. Nur geplante Geheimagenten-Loeschungen bilden eine Ausnahme.
- Geschuetzte Inhalte, Spoiler und die 60-Sekunden-Loeschqueue verhindern keine Screenshots, Client-Caches, Benachrichtigungskopien oder fruehere Downloads. Es gibt keine View-once-Garantie.
- Verschluesselte Backups benoetigen weiterhin ihre urspruenglichen Instanzschluessel und bleiben sensibel. Loeschen der Livedaten schreibt vorhandene Backups nicht um; Aufbewahrung und sichere Ablaufloeschung liegen beim Operator. Nach Restore muss Startup-Recovery vor Wiederaufnahme der Worker laufen.
- `teebotus-wirtelprimpf status` liest redigierte Snapshots. `doctor` prueft Pfade und Generatorvertrag live mit festem Zeitlimit. Beide geben weder Secrets, Account-IDs, Routen, Prompts noch Inhalte aus.
