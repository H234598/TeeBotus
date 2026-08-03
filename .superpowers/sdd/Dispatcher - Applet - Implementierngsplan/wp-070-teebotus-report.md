# WP-070 TeeBotus Report

## Status

Complete. TeeBotus now supports signed preview/apply authorization for one
eligible private Telegram recipient and a dedicated bounded provider-v2 canary
path. No live Dispatcher/provider or Telegram call was made. No runtime state
was changed.

## Commit

- `6005c4f9` - `feat: add signed WP-070 Telegram canary`

## Design

- `wp070-canary preview` resolves exactly one authorized, non-opted-out private
  Telegram admin route, emits only hashes/enums/timestamps, and signs a
  five-minute canonical authorization receipt with domain-separated HMAC.
- `wp070-canary apply` verifies schema, digest, HMAC, time window, instance,
  recipient, sender availability, and a freshly resolved route fingerprint
  before constructing the Dispatcher bridge.
- Provider-v2 claim accepts the server's strict `canary` body while preserving
  the normal claim body when canary mode is absent. Response validation binds
  recipient, receipt, deterministic event, fixed project, and empty successful
  or open references.
- Dedicated worker performs one heartbeat, one `limit=1` claim, one
  registration, one lease renewal, at most one Telegram send, one result, one
  completion, and one terminal empty claim. Empty or uncertain send results are
  `possible_duplicate`; no retry, broad claim, flush, reclaim, or legacy
  fallback exists.
- Telegram raw message reference is accepted only as a bounded scalar, sent to
  the encrypted provider callback path required by the server contract, and
  exposed only as SHA-256 in rollout evidence.
- Status-auth output now redacts account/identity/chat/secret/token/raw-route
  values. Contract fixture is byte-identical to History-Dispatcher commit
  `74db5fb`, SHA-256
  `0fdcad612e3198f68d42dbdc746dc18ac419c8a1c09de7b31dd1a2f5c542786a`.
- Release bumped from `1.11.1` to `1.12.0`; changelog, provider-v2 docs, and
  Plan 2 test inventory updated. No dependency added.

## TDD Evidence

- Provider contract RED: `12 failed` after adding fixture digest, canary request,
  mapping, and rejection tests; GREEN: `13 passed, 6 deselected`.
- Dedicated worker RED: `4 failed` because canary worker was absent; GREEN:
  `9 passed` after implementing bounded operation order and uncertainty rules.
- Admin command RED: registration failed first; behavior suite then had
  `11 failed`; runtime wiring suite had `4 failed`. GREEN: `12 passed`, then all
  wiring tests passed.
- Status-auth RED: `2 failed` because raw chat/route data leaked. GREEN:
  focused status-auth suite `4 passed`.

## Verification

```text
python -m pytest -q tests/test_history_dispatcher_bridge.py \
  tests/test_history_dispatcher_provider_v2.py \
  tests/test_history_dispatcher_provider_v2_worker.py \
  tests/test_history_dispatcher_provider_v2_worker_faults.py \
  tests/test_history_dispatcher_provider_v2_worker_rebind_metadata.py \
  tests/test_history_dispatcher_provider_v2_reconciliation_boundary.py \
  tests/test_history_dispatcher_provider_v2_rebind.py \
  tests/test_history_dispatcher_provider_v2_codex_cutover.py \
  tests/test_wp070_canary.py tests/test_admin_accounts.py
184 passed in 4.76s

python -m pytest -q \
  --deselect tests/test_pyproject_metadata.py::test_visible_teebotus_distributions_match_source_version
5550 passed, 3 skipped, 1 deselected, 22 subtests passed in 184.62s

python -m ruff check <all changed Python files>
All checks passed.

git diff --check
clean

fixture SHA-256/cmp
byte-identical; expected digest matched

changed-diff secret signature scan
no Telegram token, private-key, or AWS-key signatures
```

Unfiltered full suite first produced `5549 passed, 3 skipped, 2 failed`.
Adding `tests/test_wp070_canary.py` to the explicit Plan 2 acceptance inventory
fixed one real failure. Remaining environment-only failure is
`test_visible_teebotus_distributions_match_source_version`: local user site has
stale `/home/teladi/.local/lib/python3.14/site-packages/teebotus-1.10.0.dist-info`
while source correctly reports `1.12.0`. It was not modified because brief
forbids runtime-state changes; remaining source metadata tests pass (`7 passed,
1 deselected`).

## Concerns

- `recipient_id_hash` is contract-required plain SHA-256. It prevents raw-ID
  disclosure but remains guessable for a small numeric account-ID space.
- Deployment environment must refresh installed TeeBotus distribution metadata
  to `1.12.0`; source, dynamic pyproject version binding, and changelog are
  already aligned.
