# Changelog

## 1.13.34 - 2026-08-11

- Reject provider-v2 claims that report a recipient as successful while the
  current registration state is still open; stop before send or completion.

## 1.13.33 - 2026-08-11

- Reject provider-v2 reclaim claims with malformed provider or binding schema
  versions before callback replay.

## 1.13.32 - 2026-08-11

- Reject provider-v2 mutation and heartbeat responses without exact API schema
  version `2` before treating them as successful.

## 1.13.31 - 2026-08-11

- Validate provider-v2 RPC claim attempt and schema fields without numeric
  coercion before the claim can reach the worker.

## 1.13.30 - 2026-08-11

- Reject malformed provider-v2 `attempt_no` and canary `claim_token` values
  before registration; fail closed instead of coercing bridge data.

## 1.13.29 - 2026-08-11

- Validate provider-v2 claim tokens before recipient registration so malformed
  bridge claims fail closed without reaching the send path.

## 1.13.19 - 2026-08-11

- Read proactive scheduler source metadata through no-following directory
  descriptors, closing the check-to-stat symlink race without reading account
  contents.

## 1.13.18 - 2026-08-11

- Bound proactive scheduler marker-directory scans to 1,024 markers per
  instance; oversized directories fail closed into the existing heavy-check
  path instead of making the fast path unbounded.

## 1.13.17 - 2026-08-11

- Reject symlinked proactive scheduler source paths before revision probing so
  external metadata cannot influence fast-path work decisions.

## 1.13.16 - 2026-08-11

- Bound proactive scheduler heavy-runner exceptions to a failed run report so
  one provider crash preserves the prior checkpoint for the next retry.

## 1.13.15 - 2026-08-11

- Show `provider_v2` transport/source roles consistently in runtime status, chat status, and Cinnamon project-history labels while keeping local Legacy-v1 queue warnings visible.

## 1.12.6 - 2026-08-04

- Fix WP070 Telegram canary authorization to read configured SQL account state instead of stale legacy JSON state.

## 1.12.5 - 2026-08-04

- Pass generated Secret-Service values to `secret-tool store` instead of creating empty secret items.

## 1.12.4 - 2026-08-04

- Bind WP-070 output to a fully validated root-to-parent directory descriptor chain and reject writable non-sticky ancestors.
- Preflight owner-only output paths before preview/apply can reach provider claims or Telegram sends.

## 1.12.3 - 2026-08-04

- Bind WP-070 atomic output replacement to the fsynced temporary inode and restore prior evidence on commit mismatch.
- Reject FIFO and other non-regular output destinations through nonblocking no-follow classification.

## 1.12.2 - 2026-08-04

- Restrict public status-auth count maps to fixed proactive status codes and coalesce unknown persisted statuses.
- Write WP-070 authorization and evidence JSON through owner-only, no-follow, crash-safe atomic replacement.
- Cover Codex-History dispatch-result writes in WP-070 production-wiring no-artifact proof.

## 1.12.1 - 2026-08-04

- Block WP-070 canaries before heartbeat or claim when encrypted provider callbacks remain unresolved or the spool cannot be proven empty.
- Bind signed canary authorization to keyed Telegram sender credential identity and reject same-slot token rotation before bridge creation.
- Add owner-only canary authorization/evidence output, strict status-auth public schemas, and production-path no-outbox coverage.

## 1.12.0 - 2026-08-04

- Add signed, owner-authorized one-recipient Telegram canary preview/apply flow for paused History-Dispatcher rollout verification.
- Bind canary claims to exact recipient, authorization receipt, deterministic event, one send, terminal completion, and empty second claim.
- Redact account, identity, chat, secret, token, and raw-route values from status-auth text and JSON reports.

## 1.11.1 - 2026-08-03

- Pin Wirtelprimpf catalog rebuilds to the published Git revision and verify original byte counts.
- Bind cached canonical stories to their Git-derived digest and size before export.
- Reject forged or duplicate media identities and inconsistent release-shard metadata before indexing.

## 1.11.0 - 2026-08-03

- Integrate the Wirtelprimpf Telegram runtime, contract fixtures, and offline deployment preflight.
- Index release-only archive manifests and verify immutable GitHub media assets before delivery.

## 1.9.214 - 2026-07-12

- Handle contracted audibility failures, German confirmation evidence, and past uncertainty.

## 1.9.213 - 2026-07-12

- Preserve contracted negation scope for past notification actions.

## 1.9.212 - 2026-07-12

- Recognize simple-past notification actions without reclassifying status phrases.

## 1.9.211 - 2026-07-12

- Classify able/unable notification actions without confusing current ability with completion.

## 1.9.210 - 2026-07-12

- Use current states after past attempts and intentions.

## 1.9.209 - 2026-07-12

- Scope failed-action detection to notification-related actions.

## 1.9.208 - 2026-07-12

- Distinguish attempted, failed, and successful notification actions in English and German.

## 1.9.207 - 2026-07-12

- Keep contradictory notification states undecided while preserving compatible mixed states.

## 1.9.206 - 2026-07-12

- Treat punctuation markers as real clause boundaries in cross-subject conflict checks.

## 1.9.205 - 2026-07-12

- Reject pause, standby, duty, and app-location idioms as notification states.

## 1.9.204 - 2026-07-12

- Preserve punctuation-aware clause boundaries for notification negation.

## 1.9.203 - 2026-07-12

- Avoid treating generic chat activity as notification loudness state.

## 1.9.202 - 2026-07-12

- Reject location and transport qualifiers that mimic notification on/off states.

## 1.9.201 - 2026-07-12

- Keep clause-scoped negation and reject ambiguous transport/status phrases.

## 1.9.200 - 2026-07-12

- Prefer the current temporal clause over stale historical notification states.

## 1.9.199 - 2026-07-12

- Distinguish English temporal `still` from German quiet-state `still` and preserve temporally modified non-assertive intents.

## 1.9.198 - 2026-07-12

- Recognize hidden, visible, and suppressed notification states.

## 1.9.197 - 2026-07-12

- Recognize notification visibility and delivery reports.

## 1.9.196 - 2026-07-12

- Recognize notification bells and inaudible states.

## 1.9.195 - 2026-07-12

- Recognize negative notification sound reception reports.

## 1.9.194 - 2026-07-12

- Recognize positive notification sound reports.

## 1.9.193 - 2026-07-12

- Recognize negative notification sound reports.

## 1.9.192 - 2026-07-12

- Keep negated English intentions undecided.

## 1.9.191 - 2026-07-12

- Keep additional English modal intentions undecided.

## 1.9.190 - 2026-07-12

- Block German modal loudness action variants.

## 1.9.189 - 2026-07-12

- Keep modal intentions out of notification-state detection.

## 1.9.188 - 2026-07-12

- Recognize positive audibility without a time adverb.

## 1.9.187 - 2026-07-12

- Keep obligations and plans out of completed-state detection.

## 1.9.186 - 2026-07-12

- Handle perfect never-actions without changing habitual present tense.

## 1.9.185 - 2026-07-12

- Recognize variable English completed notification actions.

## 1.9.184 - 2026-07-12

- Recognize inactive, deactivated, and quiet notification states.

## 1.9.183 - 2026-07-12

- Recognize short pending notification-status replies.

## 1.9.182 - 2026-07-12

- Recognize demonstrative pending pronoun replies.

## 1.9.181 - 2026-07-12

- Respect negation in full-volume status phrases.

## 1.9.180 - 2026-07-12

- Respect progress and negation in volume adjustments.

## 1.9.179 - 2026-07-12

- Recognize notification volume states and completed adjustments.

## 1.9.178 - 2026-07-12

- Recognize unmute noun phrasing.

## 1.9.177 - 2026-07-12

- Handle idiomatic unmute negations.

## 1.9.176 - 2026-07-12

- Recognize chat, conversation, and thread notification subjects.

## 1.9.175 - 2026-07-12

- Keep partial set quantifiers undecided.

## 1.9.174 - 2026-07-12

- Handle absolute negative quantifier variants across languages.

## 1.9.173 - 2026-07-12

- Handle partial and absolute notification-state quantifiers safely.

## 1.9.172 - 2026-07-12

- Recognize inverted current notification status sentences.

## 1.9.171 - 2026-07-12

- Keep conflicting message and notification clauses undecided.

## 1.9.170 - 2026-07-12

- Recognize prefixed pending pronoun status replies.

## 1.9.169 - 2026-07-12

- Recognize modified pending pronoun status replies.

## 1.9.168 - 2026-07-12

- Recognize German notification-sound compound nouns.

## 1.9.167 - 2026-07-12

- Reject extended uncertainty phrasing in loudness replies.

## 1.9.166 - 2026-07-12

- Recognize negative current notification states with modifiers.

## 1.9.165 - 2026-07-12

- Recognize positive and negative notification audibility reports.

## 1.9.164 - 2026-07-12

- Recognize current positive notification states with modifiers.

## 1.9.163 - 2026-07-12

- Recognize explicit unmute and disabled-silence-mode confirmations.

## 1.9.162 - 2026-07-12

- Keep uncertain short completion replies undecided.

## 1.9.161 - 2026-07-12

- Recognize recent negative loudness changes as declined.

## 1.9.160 - 2026-07-12

- Recognize recent just-enabled loudness changes.

## 1.9.159 - 2026-07-12

- Recognize recent completed loudness changes despite past-tense wording.

## 1.9.158 - 2026-07-12

- Handle negated certainty and conviction statements.

## 1.9.157 - 2026-07-12

- Ignore modal loudness intentions and obligations.

## 1.9.156 - 2026-07-12

- Handle indirect inability-to-know loudness statements.

## 1.9.155 - 2026-07-12

- Handle inability-to-confirm loudness statements.

## 1.9.154 - 2026-07-12

- Ignore hope, wish, and prayer loudness statements.

## 1.9.153 - 2026-07-12

- Ignore ongoing loudness action progress statements.

## 1.9.152 - 2026-07-12

- Ignore ongoing loudness-check intentions.

## 1.9.151 - 2026-07-12

- Ignore memory/recall uncertainty in loudness responses.

## 1.9.150 - 2026-07-12

- Ignore whether/theoretical loudness statements.

## 1.9.149 - 2026-07-12

- Keep contradictory loudness alternatives undecided.

## 1.9.148 - 2026-07-12

- Ignore indirect loudness questions and requests.

## 1.9.147 - 2026-07-12

- Recognize current `been on` and `auf laut` status forms.

## 1.9.146 - 2026-07-12

- Ignore additional epistemically uncertain loudness statements.

## 1.9.145 - 2026-07-12

- Recognize completed set/make loudness forms.

## 1.9.144 - 2026-07-12

- Ignore additional uncertain loudness statements.

## 1.9.143 - 2026-07-12

- Ignore additional first-person present loudness actions.

## 1.9.142 - 2026-07-12

- Ignore present leave/let/lassen loudness actions.

## 1.9.141 - 2026-07-12

- Ignore first-person negated mute/keep/turn intentions.

## 1.9.140 - 2026-07-12

- Respect positive unmute phrases without misclassifying requests.

## 1.9.139 - 2026-07-12

- Keep punctuated pronoun questions undecided.

## 1.9.138 - 2026-07-12

- Complete pending pronoun polarity coverage for loudness states.

## 1.9.137 - 2026-07-12

- Recognize exact pending pronoun status replies.

## 1.9.136 - 2026-07-12

- Recognize German loudgeschaltet and entstummt completion forms.

## 1.9.135 - 2026-07-12

- Recognize active, turned-on, and unmuted notification states.

## 1.9.134 - 2026-07-12

- Recognize completed English enabled-notification statements.

## 1.9.133 - 2026-07-12

- Treat neither/weder as clause-wide loudness quantifiers.

## 1.9.132 - 2026-07-12

- Extend loudness negation scope to clause-bound quantifiers.

## 1.9.131 - 2026-07-12

- Ignore unscoped loudness and off-state subject statements.

## 1.9.130 - 2026-07-12

- Ignore unrelated loudness statements without notification context.

## 1.9.129 - 2026-07-12

- Respect negation in short affirmative loudness replies.

## 1.9.128 - 2026-07-12

- Normalize typographic apostrophes in loudness responses.

## 1.9.127 - 2026-07-12

- Ignore loudness tag questions without question punctuation.

## 1.9.126 - 2026-07-12

- Normalize umlaut-bearing historical and habitual loudness markers.

## 1.9.125 - 2026-07-12

- Reject non-private routes in notification-loudness outbox items.

## 1.9.124 - 2026-07-12

- Restrict loudness route refresh to account-owned identities.

## 1.9.123 - 2026-07-12

- Ignore inverted loudness questions without question marks.

## 1.9.122 - 2026-07-12

- Avoid treating no-longer notification states as current.

## 1.9.121 - 2026-07-12

- Ignore habitual notification-loudness statements as current state.

## 1.9.120 - 2026-07-12

- Ignore negated keep/leave requests as completed loudness states.

## 1.9.119 - 2026-07-12

- Ignore conditional notification-loudness statements.

## 1.9.118 - 2026-07-12

- Avoid treating historical notification status as current.

## 1.9.117 - 2026-07-12

- Distinguish present notification actions from completed states.

## 1.9.116 - 2026-07-12

- Ignore future notification-loudness intentions as completed states.

## 1.9.115 - 2026-07-12

- Ignore notification-loudness requests as completed states.

## 1.9.114 - 2026-07-12

- Recognize explicit English uncertainty markers in loudness replies.

## 1.9.113 - 2026-07-12

- Recognize contracted uncertainty in loudness status replies.

## 1.9.112 - 2026-07-12

- Recheck loudness account ownership inside state locks.

## 1.9.111 - 2026-07-12

- Recognize affirmation variants with explicit notification context.

## 1.9.110 - 2026-07-12

- Reject negated positive notification status substrings.

## 1.9.109 - 2026-07-12

- Prioritize explicit negated mute status over generic English refusals.

## 1.9.108 - 2026-07-12

- Handle contracted English negations in loudness replies.

## 1.9.107 - 2026-07-12

- Recognize completion synonyms in loudness replies.

## 1.9.106 - 2026-07-12

- Recognize message and push context in loudness status replies.

## 1.9.105 - 2026-07-12

- Recognize concise pending loudness action replies.

## 1.9.104 - 2026-07-12

- Enforce account ownership for notification-loudness events.

## 1.9.103 - 2026-07-12

- Respect negated loudness completion phrases.

## 1.9.102 - 2026-07-12

- Distinguish status fragments from inverted loudness questions.

## 1.9.101 - 2026-07-12

- Ignore notification-loudness questions and requests as confirmations.

## 1.9.100 - 2026-07-12

- Do not treat loudness imperatives as completed confirmations.

## 1.9.99 - 2026-07-12

- Avoid deciding notification loudness from uncertain status statements.

## 1.9.98 - 2026-07-12

- Preserve punctuation clause boundaries in loudness negation parsing.

## 1.9.97 - 2026-07-12

- Prevent notification-loudness negation leakage across clauses.

## 1.9.96 - 2026-07-12

- Fix notification-loudness negation precedence for compound status phrases.

## 1.9.95 - 2026-07-12

- Preserve negation when parsing disabled notification statuses.

## 1.9.94 - 2026-07-12

- Recognize English notification status and mute replies.

## 1.9.93 - 2026-07-12

- Recognize natural on/off and loud notification status replies.

## 1.9.92 - 2026-07-12

- Distinguish negated mute phrases in notification-loudness replies.

## 1.9.91 - 2026-07-12

- Revalidate notification-loudness outbox routes before dispatch.

## 1.9.90 - 2026-07-12

- Repair inconsistent terminal notification-loudness stop metadata.

## 1.9.89 - 2026-07-12

- Repair malformed activation flags on terminal notification-loudness states.

## 1.9.88 - 2026-07-12

- Fail closed on malformed explicit notification-loudness route statuses.

## 1.9.87 - 2026-07-12

- Fail closed on malformed notification-loudness outbox statuses.

## 1.9.86 - 2026-07-12

- Restrict active notification-loudness outbox items to live statuses.

## 1.9.85 - 2026-07-12

- Normalize notification-loudness system-item tokens case-insensitively.

## 1.9.84 - 2026-07-11

- Recheck current notification-loudness routes inside serialized state updates.

## 1.9.83 - 2026-07-11

- Do not queue notification-loudness prompts for stale identity routes.

## 1.9.82 - 2026-07-11

- Fail closed on inconsistent notification-loudness outbox routes.

## 1.9.81 - 2026-07-11

- Fall back from malformed notification-loudness outbox route keys to valid routes.

## 1.9.80 - 2026-07-11

- Preserve notification-loudness negation precedence without pending state.

## 1.9.79 - 2026-07-11

- Handle mixed-type notification-loudness prompt-window keys safely.

## 1.9.78 - 2026-07-11

- Treat explicit null notification-loudness activation flags as inactive.

## 1.9.77 - 2026-07-11

- Fail closed on malformed legacy notification-loudness cooldown timestamps.

## 1.9.76 - 2026-07-11

- Recognize natural muted notification-loudness replies.

## 1.9.75 - 2026-07-11

- Recognize natural notification-loudness completion and negation phrases.

## 1.9.74 - 2026-07-11

- Reject notification-loudness routes with invalid adapter slots.

## 1.9.73 - 2026-07-11

- Skip adaptive contact timing until a notification-loudness prompt is actually due.

## 1.9.72 - 2026-07-11

- Respect legacy notification-loudness `next_check_at` cooldowns.

## 1.9.71 - 2026-07-11

- Derive legacy notification-loudness outbox route keys from stored routes.

## 1.9.70 - 2026-07-11

- Fail closed on malformed explicit notification-loudness activation flags.

## 1.9.69 - 2026-07-11

- Fail closed when notification-loudness account state storage is unavailable.

## 1.9.68 - 2026-07-11

- Skip non-private routes before evaluating adaptive contact timing.

## 1.9.67 - 2026-07-11

- Let terminal notification-loudness states win over duplicate route-key variants.

## 1.9.66 - 2026-07-11

- Prevent incoming messages from resurrecting inactive notification-loudness checks.

## 1.9.65 - 2026-07-11

- Avoid duplicate notification-loudness prompts while one is dispatching.

## 1.9.64 - 2026-07-11

- Prioritize explicit negations in notification-loudness free-text replies.

## 1.9.63 - 2026-07-11

- Stop notification-loudness queueing when checks are inactive.

## 1.9.62 - 2026-07-11

- Fail closed on malformed notification-loudness state payloads.

## 1.9.61 - 2026-07-11

- Normalize naive notification-loudness timestamps as UTC.

## 1.9.60 - 2026-07-11

- Fail closed on invalid loudness route slots and boolean state values.

## 1.9.59 - 2026-07-11

- Canonicalize proactive dispatch route fields before sending.

## 1.9.58 - 2026-07-11

- Normalize padded IDs in proactive planner and limit helpers.

## 1.9.57 - 2026-07-11

- Normalize padded proactive outbox IDs during worker claims.

## 1.9.56 - 2026-07-11

- Report malformed proactive health payloads instead of crashing.

## 1.9.55 - 2026-07-11

- Fail loudness dispatches visibly when post-claim state cannot be read.

## 1.9.54 - 2026-07-11

- Normalize naive proactive scheduler timestamps as UTC.

## 1.9.53 - 2026-07-11

- Prevent string false values from bypassing proactive contact policies.

## 1.9.52 - 2026-07-11

- Parse persisted proactive boolean values instead of treating false strings as true.

## 1.9.51 - 2026-07-11

- Preserve falsy MCP mappings in runtime policy resolution.

## 1.9.50 - 2026-07-11

- Fail closed when a known MCP tool override has an invalid shape.

## 1.9.49 - 2026-07-11

- Strip control characters from visible status titles.

## 1.9.48 - 2026-07-11

- Make set-valued status labels deterministic without reordering lists.

## 1.9.47 - 2026-07-11

- Preserve valid falsy MCP mappings in status output.

## 1.9.46 - 2026-07-11

- Respect explicit empty environments in proactive status diagnostics.

## 1.9.45 - 2026-07-11

- Report unreadable account directories instead of treating them as empty.

## 1.9.44 - 2026-07-11

- Keep account-memory health diagnostics available when fallback metadata fails.

## 1.9.43 - 2026-07-11

- Keep status output available when a memory backend diagnostic property fails.

## 1.9.42 - 2026-07-11

- Sanitize runtime status counter labels before rendering them.

## 1.9.41 - 2026-07-11

- Report malformed per-tool MCP configurations instead of silently applying
  defaults.

## 1.9.40 - 2026-07-11

- Reject non-finite memory values when estimating JSON payload size.

## 1.9.39 - 2026-07-11

- Handle infinite runtime and identity counters as unknown in status output.

## 1.9.38 - 2026-07-11

- Preserve falsy malformed MCP configurations for status validation.

## 1.9.37 - 2026-07-11

- Reject invalid account-memory backend payload shapes in status size
  diagnostics.

## 1.9.36 - 2026-07-11

- Normalize unknown or malformed Codex-History status tokens before rendering
  machine-readable status lines.

## 1.9.35 - 2026-07-11

- Keep identity status diagnostics alive when the report lacks an instances
  list.

## 1.9.34 - 2026-07-11

- Sanitize the visible status heading before rendering it.

## 1.9.33 - 2026-07-11

- Surface malformed Codex-History backend rows as warnings instead of silently
  dropping them from totals.

## 1.9.32 - 2026-07-11

- Mark skipped or otherwise non-successful Codex-History entries as status
  warnings.

## 1.9.31 - 2026-07-11

- Use one consistent empty-state representation for Codex-History status.

## 1.9.30 - 2026-07-11

- Normalize invalid identity health status tokens to unknown.

## 1.9.29 - 2026-07-11

- Keep null and empty status counters distinguishable from a real numeric zero.

## 1.9.28 - 2026-07-11

- Show malformed runtime and identity counters as unknown instead of zero in
  status diagnostics.

## 1.9.27 - 2026-07-11

- Diagnose malformed MCP status configuration instead of raising during
  status formatting.

## 1.9.26 - 2026-07-11

- Redact secrets and credentials from account-memory health error lines.

## 1.9.25 - 2026-07-11

- Keep status memory-size diagnostics alive when backend data is not JSON
  serializable.

## 1.9.24 - 2026-07-11

- Distinguish unreadable memory files from readable unencrypted files in status
  diagnostics.

## 1.9.23 - 2026-07-11

- Report unavailable memory-file sizes instead of crashing or returning partial
  totals when directory reads fail.

## 1.9.22 - 2026-07-11

- Report unreadable account directories as broken instead of treating them as
  an empty memory store.

## 1.9.21 - 2026-07-11

- Include the memory recovery command when account metadata is broken before
  any account directory exists.

## 1.9.20 - 2026-07-11

- Do not treat invalid explicit account IDs as resolved in status output.

## 1.9.19 - 2026-07-11

- Treat malformed fallback-model configuration as an empty fallback list in
  status output.

## 1.9.18 - 2026-07-11

- Keep status output alive when optional LLM client attributes fail during
  inspection.

## 1.9.17 - 2026-07-11

- Keep identity status diagnostics alive when warning_count contains invalid
  data.

## 1.9.16 - 2026-07-11

- Validate and normalize instance names in Codex-History status diagnostics.

## 1.9.15 - 2026-07-11

- Validate and normalize instance names consistently in identity and secret
  health diagnostics.

## 1.9.14 - 2026-07-11

- Use the validated instance name consistently in account-memory health output.

## 1.9.13 - 2026-07-11

- Reject invalid instance and account identifiers before resolving status
  memory paths.

## 1.9.12 - 2026-07-11

- Do not mask unreadable JSON account memory with its raw file size in
  `/status`.

## 1.9.11 - 2026-07-11

- Keep account-memory health diagnostics alive when fallback status resolution
  fails.

## 1.9.10 - 2026-07-11

- Keep `/status` diagnostic when account-memory backend resolution fails.

## 1.9.9 - 2026-07-11

- Do not report legacy JSON sizes when the configured account-memory backend is
  unavailable or returned partial data.

## 1.9.8 - 2026-07-11

- Reject path-traversal instance names in account-memory health checks.

## 1.9.7 - 2026-07-11

- Fail closed when callback spool delivery responses lack a valid inner
  success object.

## 1.9.6 - 2026-07-11

- Persist generated callback event IDs inside spool payloads so retries retain
  delivery idempotency.

## 1.9.5 - 2026-07-11

- Keep callback spool files when the Dispatcher RPC succeeds transport-wise but
  reports an inner delivery failure.

## 1.9.4 - 2026-07-11

- Accept both `recipient_id` and legacy `account_id` fields when skipping
  already delivered bridge recipients.

## 1.9.3 - 2026-07-11

- Preserve already delivered History-Dispatcher recipients when a bridge claim
  has no remaining open recipient.

## 1.9.2 - 2026-07-11

- Preserve the documented `dispatch-limit 0` semantics across the
  History-Dispatcher bridge so all queued history entries can be queried and
  claimed.

## 1.9.1 - 2026-07-10

- Made scheduling, activity profiles, and notification wake windows use one
  deterministic configurable local timezone (`TEEBOTUS_TIMEZONE`).
- Hardened temporary-file cleanup against symlink replacement races and made
  the first memory-backend fallback warning visible on fresh runtimes.

## 1.9.0 - 2026-07-10

- Added the optional History-Dispatcher bridge and shadow migration path.
- Added the optional full Dispatcher section to the TeeBotus Cinnamon applet.
- Kept the legacy AccountStore readable while Dispatcher claims and receipts
  are exchanged over a bounded owner-only Unix socket.
- Hardened applet snapshot reads, action argv validation, subprocess timeouts,
  generation guards, and removal-time cancellation.
