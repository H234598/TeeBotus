# WP-070 TeeBotus Report

## Status

Complete. TeeBotus now supports signed preview/apply authorization for one
eligible private Telegram recipient and a dedicated bounded provider-v2 canary
path. No live Dispatcher/provider or Telegram call was made. No runtime state
was changed.

## Commit

- `6005c4f9` - `feat: add signed WP-070 Telegram canary`
- `b261e170` - `fix: harden WP-070 canary gates`
- `b4d65c5b` - `fix: complete WP-070 canary hardening`
- `216ac62e` - `fix: bind WP-070 output inode commits`
- `f431a566` - `fix: bind WP-070 output directory chain`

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

python -m ruff check --ignore E402 TeeBotus/__init__.py \
  TeeBotus/admin/codex_history.py TeeBotus/admin/status_auth_admin.py \
  TeeBotus/admin/wp070_canary.py TeeBotus/history_dispatcher_bridge.py \
  TeeBotus/history_dispatcher_provider_v2_worker.py \
  tests/test_admin_accounts.py tests/test_history_dispatcher_provider_v2.py \
  tests/test_history_dispatcher_provider_v2_worker.py \
  tests/test_wp070_canary.py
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
while source correctly reports `1.12.1`. It was not modified because brief
forbids runtime-state changes; remaining source metadata tests pass (`7 passed,
1 deselected`).

## Concerns

- `recipient_id_hash` is contract-required plain SHA-256. It prevents raw-ID
  disclosure but remains guessable for a small numeric account-ID space.
- Deployment environment must refresh installed TeeBotus distribution metadata
  to `1.12.4`; source, dynamic pyproject version binding, and changelog are
  already aligned.

## Fix Round 1

Commit: `b261e170` (`fix: harden WP-070 canary gates`).

All review findings are addressed:

- Canary performs a read-only fail-closed provider callback-spool gate before
  heartbeat/claim. Pending, tampered, unsafe, missing-proof, or unreadable state
  blocks; canary never flushes unrelated callbacks.
- Route fingerprint now includes a domain-separated keyed identity of the
  configured Telegram sender credential. Same-slot token rotation rejects
  before bridge creation without exposing token or identity digest.
- Public status-auth output is an exact projected schema. Account keys are
  casefold-redacted; arbitrary fields are dropped; exception strings and paths
  become stable `*_unavailable` codes.
- `preview` and `apply` support `--output` through a stable-directory,
  `O_NOFOLLOW`, owner, regular-file, single-link writer. New files are `0600`
  under umask `0022`; unsafe existing mode, symlink, and hard-link cases reject
  before truncation.
- Production wiring test uses real AccountStore, route resolution, runtime
  Telegram sender, claim-to-action conversion, production bridge, callback
  spool, and output writer. Only Dispatcher transport and Telegram adapter are
  faked. Normal Codex-History/status outbox writers are fail-fast tripwires and
  remain untouched.
- Canary stores use `memory_backend_enabled=False`; instance input is normalized
  once and reused. Security behavior release is `1.12.1`.

RED evidence:

```text
spool worker gate: 2 failed, 3 passed
real pending/tampered spool inspection: 2 failed
same-slot token rotation: 1 failed
strict status-auth public schema: 1 failed
safe --output: 4 failed
memory backend isolation: 1 failed, 1 passed
```

Changed files:

```text
CHANGELOG.md
TeeBotus/__init__.py
TeeBotus/admin/status_auth_admin.py
TeeBotus/admin/wp070_canary.py
TeeBotus/history_dispatcher_bridge.py
TeeBotus/history_dispatcher_provider_v2_worker.py
docs/history-dispatcher-provider-v2.md
tests/test_admin_accounts.py
tests/test_history_dispatcher_provider_v2.py
tests/test_history_dispatcher_provider_v2_worker.py
tests/test_wp070_canary.py
```

Fix-round verification:

```text
python -m pytest -q tests/test_history_dispatcher_bridge.py \
  tests/test_history_dispatcher_provider_v2.py \
  tests/test_history_dispatcher_provider_v2_worker.py \
  tests/test_history_dispatcher_provider_v2_worker_faults.py \
  tests/test_history_dispatcher_provider_v2_worker_rebind_metadata.py \
  tests/test_history_dispatcher_provider_v2_reconciliation_boundary.py \
  tests/test_history_dispatcher_provider_v2_rebind.py \
  tests/test_history_dispatcher_provider_v2_codex_cutover.py \
  tests/test_wp070_canary.py tests/test_admin_accounts.py \
  tests/test_pyproject_metadata.py \
  --deselect tests/test_pyproject_metadata.py::test_visible_teebotus_distributions_match_source_version
201 passed, 1 deselected in 4.94s

python -m pytest -q \
  --deselect tests/test_pyproject_metadata.py::test_visible_teebotus_distributions_match_source_version
5561 passed, 3 skipped, 1 deselected, 22 subtests passed in 199.42s

python -m ruff check --ignore E402 TeeBotus/__init__.py \
  TeeBotus/admin/codex_history.py TeeBotus/admin/status_auth_admin.py \
  TeeBotus/admin/wp070_canary.py TeeBotus/history_dispatcher_bridge.py \
  TeeBotus/history_dispatcher_provider_v2_worker.py \
  tests/test_admin_accounts.py tests/test_history_dispatcher_provider_v2.py \
  tests/test_history_dispatcher_provider_v2_worker.py \
  tests/test_wp070_canary.py
All checks passed.

python -m pytest -q tests/test_pyproject_metadata.py \
  --deselect tests/test_pyproject_metadata.py::test_visible_teebotus_distributions_match_source_version
6 passed, 1 deselected in 0.05s

git diff --check
clean

changed-diff token/private-key signature scan
clean
```

Ruff baseline treatment: `codex_history.py` has 11 existing `E402` findings at
base `cc8e6478`; fix round does not modify that file. Exact command above uses
`--ignore E402` reproducibly across complete WP-070 Python surface. Default
Ruff passes for every fix-round changed Python file.

## Fix Round 2

Commit: `b4d65c5b` (`fix: complete WP-070 canary hardening`).

All three re-review findings are addressed:

- Public status-auth count maps accept only the fixed proactive outbox status
  enum plus `unknown`. Unknown integer-count keys coalesce to `unknown` with a
  bounded count; non-integer, account-shaped, and secret-shaped values are
  omitted. Raw persisted unknown statuses also normalize to `unknown` before
  aggregation. JSON and text regressions cover account-shaped and
  secret-shaped keys and values.
- Canary output serializes fully before any destination access, opens the
  stable parent through no-follow directory descriptors, validates safe
  existing destinations, creates an exclusive same-directory `0600` temp,
  loops over short/interrupted writes, fsyncs temp, revalidates destination
  identity, replaces atomically with directory FDs, and fsyncs the directory.
  Temp cleanup runs on setup, write, fsync, and replace failures. Existing
  symlink, hard-link, mode, owner, regular-file, and single-link rejection is
  preserved.
- Production wiring now tripwires
  `write_codex_history_dispatch_results` and verifies that collection remains
  empty alongside Codex-History/status outboxes and status dispatch results.
- Security-visible post-`1.12.1` behavior bumps source version to `1.12.2` and
  adds matching changelog metadata.

RED evidence:

```text
initial selected run: 7 failed, 1 passed
writer failures: serialization, partial/write, fsync, replace, short-write/fsync proof
status-count review repro: account-shaped mapping key survived public JSON
```

Changed implementation/test files:

```text
CHANGELOG.md
TeeBotus/__init__.py
TeeBotus/admin/status_auth_admin.py
TeeBotus/admin/wp070_canary.py
tests/test_admin_accounts.py
tests/test_wp070_canary.py
```

Fix-round-2 verification:

```text
python -m pytest -q tests/test_history_dispatcher_bridge.py \
  tests/test_history_dispatcher_provider_v2.py \
  tests/test_history_dispatcher_provider_v2_worker.py \
  tests/test_history_dispatcher_provider_v2_worker_faults.py \
  tests/test_history_dispatcher_provider_v2_worker_rebind_metadata.py \
  tests/test_history_dispatcher_provider_v2_reconciliation_boundary.py \
  tests/test_history_dispatcher_provider_v2_rebind.py \
  tests/test_history_dispatcher_provider_v2_codex_cutover.py \
  tests/test_wp070_canary.py tests/test_admin_accounts.py \
  tests/test_pyproject_metadata.py \
  --deselect tests/test_pyproject_metadata.py::test_visible_teebotus_distributions_match_source_version
208 passed, 1 deselected in 4.48s

python -m pytest -q \
  --deselect tests/test_pyproject_metadata.py::test_visible_teebotus_distributions_match_source_version
5568 passed, 3 skipped, 1 deselected, 1 warning, 22 subtests passed in 183.35s

python -m ruff check --ignore E402 TeeBotus/__init__.py \
  TeeBotus/admin/codex_history.py TeeBotus/admin/status_auth_admin.py \
  TeeBotus/admin/wp070_canary.py TeeBotus/history_dispatcher_bridge.py \
  TeeBotus/history_dispatcher_provider_v2_worker.py \
  tests/test_admin_accounts.py tests/test_history_dispatcher_provider_v2.py \
  tests/test_history_dispatcher_provider_v2_worker.py \
  tests/test_wp070_canary.py
All checks passed.

python -m pytest -q tests/test_pyproject_metadata.py \
  --deselect tests/test_pyproject_metadata.py::test_visible_teebotus_distributions_match_source_version
6 passed, 1 deselected in 0.05s

git diff --check
clean

changed-diff Telegram token/private-key/AWS-key signature scan
clean
```

Ruff baseline remains exact and reproducible: only unchanged
`TeeBotus/admin/codex_history.py` needs the documented `E402` ignore. Default
Ruff passes all round-2 changed Python files. No live provider, Dispatcher, or
Telegram call ran; no runtime state was installed, restarted, or mutated.

## Fix Round 3

Commit: `216ac62e` (`fix: bind WP-070 output inode commits`).

Both final filesystem findings are addressed:

- Output parent is opened through the existing stable no-follow directory walk
  and must be owner-owned with no group/other write bits. The fsynced temporary
  descriptor remains open through commit. Immediately before replacement, the
  temp pathname must resolve to the recorded device/inode/owner/mode/link/size
  identity and exact serialized bytes. Immediately after replacement, the
  final pathname must resolve to that same identity and content before success.
- A deterministic replacement-boundary regression substitutes both an
  owner-only `0600` inode and attacker-controlled `0644` content. Both cases
  reject, restore prior evidence through the still-open original descriptor,
  leave final mode `0600`/single-link, and remove temporary debris. Restoration
  failure removes an unverified final rather than reporting success.
- Existing destination classification now opens with
  `O_NONBLOCK|O_NOFOLLOW`, validates by `fstat`, and closes explicitly. An
  owner-mode FIFO with no writer rejects in a timeout-bounded subprocess rather
  than blocking.
- Post-`1.12.2` security behavior bumps source version to `1.12.3` with matching
  changelog metadata.

RED evidence:

```text
python -m pytest -q \
  tests/test_wp070_canary.py::test_owner_only_json_rejects_temp_path_substitution_and_restores_existing_output \
  tests/test_wp070_canary.py::test_owner_only_json_rejects_group_writable_parent \
  tests/test_wp070_canary.py::test_owner_only_json_rejects_fifo_without_blocking
3 failed in 4.54s

Observed failures: substituted temp committed successfully and group-writable
parent was accepted. Initial FIFO subprocess bound also expired, but import-only
startup measured 2.49 seconds, exceeding that first two-second bound. Final
regression uses an eight-second bound; re-review's pre-fix subprocess repro is
the evidence that old FIFO classification remained blocked until termination.
```

Changed implementation/test files:

```text
CHANGELOG.md
TeeBotus/__init__.py
TeeBotus/admin/wp070_canary.py
tests/test_wp070_canary.py
```

Fix-round-3 verification:

```text
python -m pytest -q tests/test_history_dispatcher_bridge.py \
  tests/test_history_dispatcher_provider_v2.py \
  tests/test_history_dispatcher_provider_v2_worker.py \
  tests/test_history_dispatcher_provider_v2_worker_faults.py \
  tests/test_history_dispatcher_provider_v2_worker_rebind_metadata.py \
  tests/test_history_dispatcher_provider_v2_reconciliation_boundary.py \
  tests/test_history_dispatcher_provider_v2_rebind.py \
  tests/test_history_dispatcher_provider_v2_codex_cutover.py \
  tests/test_wp070_canary.py tests/test_admin_accounts.py \
  tests/test_pyproject_metadata.py \
  --deselect tests/test_pyproject_metadata.py::test_visible_teebotus_distributions_match_source_version
212 passed, 1 deselected in 6.90s

python -m pytest -q \
  --deselect tests/test_pyproject_metadata.py::test_visible_teebotus_distributions_match_source_version
5572 passed, 3 skipped, 1 deselected, 1 warning, 22 subtests passed in 219.93s

python -m ruff check --ignore E402 TeeBotus/__init__.py \
  TeeBotus/admin/codex_history.py TeeBotus/admin/status_auth_admin.py \
  TeeBotus/admin/wp070_canary.py TeeBotus/history_dispatcher_bridge.py \
  TeeBotus/history_dispatcher_provider_v2_worker.py \
  tests/test_admin_accounts.py tests/test_history_dispatcher_provider_v2.py \
  tests/test_history_dispatcher_provider_v2_worker.py \
  tests/test_wp070_canary.py
All checks passed.

python -m ruff check TeeBotus/__init__.py \
  TeeBotus/admin/wp070_canary.py tests/test_wp070_canary.py
All checks passed.

python -m pytest -q tests/test_pyproject_metadata.py \
  --deselect tests/test_pyproject_metadata.py::test_visible_teebotus_distributions_match_source_version
6 passed, 1 deselected in 0.06s

git diff --check
clean

changed-diff Telegram token/private-key/AWS-key signature scan
clean
```

Ruff baseline remains unchanged: only unmodified
`TeeBotus/admin/codex_history.py` needs documented `E402` suppression. Broad
suite warning remains the environment's Python 3.14/Pydantic-v1 compatibility
warning. No live provider, Dispatcher, or Telegram call ran; no runtime state
was installed, restarted, or mutated.

## Architecture Hardening

Commit: `f431a566` (`fix: bind WP-070 output directory chain`).

Conclusive writable-ancestor finding is addressed as one path-trust model:

- Output parent is opened from `/` one component at a time with parent-relative
  `os.open`, `O_DIRECTORY`, and `O_NOFOLLOW`. Every descriptor is retained for
  the write. Every component must be root/current-UID-owned and not
  group/other-writable; only root-owned sticky writable ancestors such as
  `/tmp` are accepted. Final parent is always current-UID-owned and private.
- Immediately before atomic replacement, every retained parent descriptor
  resolves its child name to the same `(st_dev, st_ino)` as the retained child
  descriptor, with ownership/mode policy rechecked. Final content verification
  is followed by the same complete chain-binding check.
- Threat boundary is documented in
  `docs/history-dispatcher-provider-v2.md`: root and same-UID processes are
  trusted; separate principals cannot rename any accepted chain component.
- `--output` is normalized once and preflighted before preview/apply route,
  bridge, claim, or send work. Preflight classifies an existing destination,
  creates/removes an exclusive owner-only probe, fsyncs the parent, and
  revalidates the chain. Policy failure therefore cannot follow an irreversible
  Telegram send.
- Deterministic review regression places a trusted `0700` parent and old
  evidence below a non-sticky `0777` ancestor. Writer rejects without touching
  evidence or leaving temp debris. Apply rejects the same chain before bridge
  creation. Private current-UID path below root-owned sticky `/tmp` remains a
  passing control.
- Post-`1.12.3` security behavior bumps source version to `1.12.4` with matching
  changelog metadata.

RED evidence:

```text
python -m pytest -q \
  tests/test_wp070_canary.py::test_owner_only_json_rejects_private_parent_below_writable_nonsticky_ancestor \
  tests/test_wp070_canary.py::test_owner_only_json_allows_private_chain_below_root_owned_sticky_tmp \
  tests/test_wp070_canary.py::test_wp070_apply_rejects_untrusted_output_chain_before_bridge_creation
2 failed, 1 passed in 2.19s

Observed failures: writer accepted the non-sticky writable ancestor; apply
reached bridge creation before output-policy rejection. Root-owned sticky
ancestor/private-parent control passed.
```

Changed implementation/test/doc files:

```text
CHANGELOG.md
TeeBotus/__init__.py
TeeBotus/admin/wp070_canary.py
docs/history-dispatcher-provider-v2.md
tests/test_wp070_canary.py
```

Architecture-hardening verification:

```text
python -m pytest -q tests/test_wp070_canary.py
35 passed in 4.75s

python -m pytest -q tests/test_history_dispatcher_bridge.py \
  tests/test_history_dispatcher_provider_v2.py \
  tests/test_history_dispatcher_provider_v2_worker.py \
  tests/test_history_dispatcher_provider_v2_worker_faults.py \
  tests/test_history_dispatcher_provider_v2_worker_rebind_metadata.py \
  tests/test_history_dispatcher_provider_v2_reconciliation_boundary.py \
  tests/test_history_dispatcher_provider_v2_rebind.py \
  tests/test_history_dispatcher_provider_v2_codex_cutover.py \
  tests/test_wp070_canary.py tests/test_admin_accounts.py \
  tests/test_pyproject_metadata.py \
  --deselect tests/test_pyproject_metadata.py::test_visible_teebotus_distributions_match_source_version
215 passed, 1 deselected in 8.05s

python -m pytest -q \
  --deselect tests/test_pyproject_metadata.py::test_visible_teebotus_distributions_match_source_version
5575 passed, 3 skipped, 1 deselected, 1 warning, 22 subtests passed in 219.18s

python -m ruff check --ignore E402 TeeBotus/__init__.py \
  TeeBotus/admin/codex_history.py TeeBotus/admin/status_auth_admin.py \
  TeeBotus/admin/wp070_canary.py TeeBotus/history_dispatcher_bridge.py \
  TeeBotus/history_dispatcher_provider_v2_worker.py \
  tests/test_admin_accounts.py tests/test_history_dispatcher_provider_v2.py \
  tests/test_history_dispatcher_provider_v2_worker.py \
  tests/test_wp070_canary.py
All checks passed.

python -m ruff check TeeBotus/__init__.py \
  TeeBotus/admin/wp070_canary.py tests/test_wp070_canary.py
All checks passed.

python -m pytest -q tests/test_pyproject_metadata.py \
  --deselect tests/test_pyproject_metadata.py::test_visible_teebotus_distributions_match_source_version
6 passed, 1 deselected in 0.06s

git diff --check
clean

changed-diff Telegram token/private-key/AWS-key signature scan
clean
```

Ruff baseline remains unchanged: only unmodified
`TeeBotus/admin/codex_history.py` needs documented `E402` suppression. Broad
suite warning remains the environment's Python 3.14/Pydantic-v1 compatibility
warning. No live provider, Dispatcher, or Telegram call ran; no runtime state
was installed, restarted, or mutated.
