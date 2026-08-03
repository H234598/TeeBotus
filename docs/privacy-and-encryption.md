# Privacy and Encryption

TeeBotus is moving from Telegram-sender memory to account-scoped memory. The stable privacy boundary is now the TeeBotus account ID inside one instance.

## Account Identity

- A TeeBotus account ID is a 128-character SHA-512 hex token generated from random bytes.
- The account ID is not a password, but the bot does not print it in group chats.
- Telegram users, Signal UUIDs, Signal numbers, and future channel identities are stored as communication identities linked to an account.
- Account linking requires account ID plus account secret.

## Account Secret

- The account secret is generated once during registration and shown only in private chat.
- The plaintext secret is never stored.
- TeeBotus stores an HMAC-SHA512 verifier derived from the secret and a per-instance pepper.
- The pepper comes from Secret Service via `secret-tool`.
- Secret rotation invalidates the previous secret.

## Encrypted Files

The account store encrypts structured files with AES-256-GCM envelopes and instance-scoped Secret Service keys.

Identity and account metadata use the separate purpose:

```text
account-identity-mapping-key
```

Structured account memory uses the separate purpose:

```text
account-structured-memory-key
```

Encrypted structured memory files:

- `User_Memory_Index.json`
- `User_Memory_Entries.jsonl`
- `LLM_State.json` (`OpenAI_State.json` is migrated as a legacy name)
- `Agent_State.json`
- `Proactive_Outbox.jsonl`
- `Proactive_Audit.jsonl`
- `Proactive_Dispatch_Results.jsonl`

When the SQL account-memory backend is enabled, structured memory rows and proactive JSONL-style collections are stored in encrypted SQL rows instead of active JSONL files; exports keep the JSON/JSONL labels for compatibility.

Encrypted account files include identity mappings, account index, account secrets/verifiers, account profiles, and tombstones.

## Plaintext Markdown

Operator-maintained internal notes are a separate trust level. They are not exposed to users by internal filename and are not part of the structured encrypted memory files described above.

## What This Protects

Disk-only access sees ciphertext for encrypted structured files. Disk-only access still sees plaintext Markdown notes. Runtime access with process, Secret Service, or debugger access can still reach plaintext because the bot must decrypt data to operate.

## Short User Reply

Structured user memory is encrypted at rest. In the account runtime, structured account memory is encrypted with instance-scoped Secret Service keys. The account secret is not stored, only an HMAC verifier is. Operator-maintained internal notes are a separate trust level. The running bot can still decrypt what it needs while processing messages.

## WirtelprimpfBot Data

- Account-scoped Wirtelprimpf state is stored below `wirtelprimpf` in encrypted `Agent_State.json`. It contains timezone, digest subscription, quota/cooldown metadata, and short-lived dialog/callback state.
- Generation, digest, story-export, and Telegram deletion jobs are stored in the encrypted instance-local vault `data/runtime/wirtelprimpf/jobs.json`. Active jobs can contain account IDs, delivery routes, message IDs, and recovery checkpoints.
- Generator `.meta.json` sidecars and rebuildable `catalog.sqlite3` contain artifact metadata, not account, chat, username, route, prompt, or story-content fields.
- Account export adds a redacted `wirtelprimpf` section with subscription, timezone, quota aggregates, and deletion scope. Callback values, job IDs, routes, and message IDs are excluded.
- `Meine Wirtelprimpf-Daten löschen` requires an explicit consume-once confirmation. It marks matching jobs first, removes the account substate, then finalizes job cleanup. Startup recovery resumes an interrupted deletion. Queued/admitting jobs are cancelled, running delivery work is marked for cancellation, and due secret-agent deletion jobs remain only until their Telegram deletion attempt.
- Wirtelprimpf deletion does not remove the TeeBotus account, unrelated account memory, shared repository media, or already delivered Telegram messages. Scheduled secret-agent deletion is the only message-deletion exception.
- Protected content, spoilers, and the 60-second deletion queue do not prevent screenshots, client caches, notification copies, or prior downloads. No view-once guarantee is made.
- Encrypted backups still require their original instance keys and remain sensitive. Deleting live data does not rewrite existing backups; backup retention and secure expiry remain operator responsibilities. After restore, run normal startup recovery before resuming workers.
- `teebotus-wirtelprimpf status` reads redacted snapshots. `doctor` performs bounded live path and generator-contract checks. Neither command prints secrets, account IDs, routes, prompts, or content.
