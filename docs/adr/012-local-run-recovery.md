# ADR-012 — Launcher-approved recovery of one enrolled run

**Proposed only. Native enablement is a no-go.** Extends [009](009-agent-run-lifecycle.md) under
[005](005-security-boundaries.md). Baseline 2eb2510 after #44.
No change to [AVIP v1](../protocols/avip-durable-runs-v1.md) or claim of
[M2 completion](../roadmap/milestones.md#m2-hermes-agent-integration-46-days).

## Decision and evidence

**Reject recovery of existing unbound paired runs.** Preserve legitimate
original-grant reads until expiry. If those grants are gone, let retention
retire the data. Never backfill from a run ID, owner prefix, file ownership,
CLI argument, voice session, request ID or provider handle.

| Current mechanism | What it establishes | Limit |
| --- | --- | --- |
| local_gateway.py | Private UID-owned directory, exclusive process lock, loopback listener, replaceable client.grant for configured --owner | State custody and a configured principal. No proof of who initiated a paired run. Even read-only startup runs backend workers. |
| pairing.py and workspace.js | Private pair.digest, 90 s file age, fresh random paired owner, memory-only trusted-text grant without cancel | A new pair is independent. File read then unlink is unsuitable for atomic, socket-bound recovery or restart invalidation. |
| durable_auth.py and durable_store.py | Live process-local bearer digest, owner and permissions. SQLite persists owner, scope, cursor and history | Reissuing an old owner grant could expose siblings. Owner checks alone do not constrain the selected run or backend. |

Choose a separate launcher approval channel and a server-held socket capability.
No portable recovery secret, owner grant export, URL secret, clipboard bearer,
cookie, browser storage or automatic fallback to another credential.

## Implementation order and gates

1. **Prove the local account first.** In src/avi/local_gateway.py and new
   src/avi/local_recovery.py require an explicit disabled-by-default flag,
   one locked private state directory and one process. Use a private AF_UNIX
   control socket (0600) inside it. Each endpoint must check its own
   real and effective UIDs are equal and non-root. Both endpoints compare
   the peer effective UID from macOS getpeereid with that local UID. The
   call reports peer effective credentials, never the peer real UID. Resolve
   the matched UID to a unique stable local account UUID via the OS account directory
   at enrollment and approval. Reject ambiguous, network, changed or unavailable
   identities, UID reuse and unverifiable peers. Check private path components,
   ACLs, owner, socket and database files without following links or accepting
   replacement races. Require independent evidence outside copyable state
   tying this installation to this database instance and its continuity.
   Compare enrollment with that evidence and the independently verified
   current gateway backend scope at selection, approval and read.
   A copied UUID, matching rows or a CLI label cannot prove continuity.
   Deny missing or conflicting proof, including unverified copies and
   restores. No native continuity verifier has been established. **Gate** on a
   reviewed native implementation and negative Mac tests. Python UID checks
   alone cannot enable this. Trust the single local account, launcher, gateway
   and browser origin. Malicious same-account code, root, compromised tabs,
   database rollback and shared accounts exceed this boundary. Where these
   are in scope leave disabled pending stronger proof and rollback protection.
2. **Enroll prospectively.** In pairing.py keep ordinary pairing unchanged.
   Offer a separate interactive launcher action to enroll a *fresh* paired
   socket using the confirmation ceremony below. Issue a new random paired
   principal with server-only enrollment metadata in core/durable_auth.py.
   Reserve the paired namespace against configured --owner impersonation in
   enabled mode. Never enroll an existing pair via its bearer. In
   core/durable_runs.py propagate authenticated enrollment into
   core/durable_store.py reserve. In the same write transaction as a new run,
   insert a versioned recovery binding keyed by run_id (FK cascade), original
   owner, installation, account UUID, backend scope and active flag. Abort
   both inserts on failure. Existing rows and idempotent hits never gain a
   binding. No owner updates. Keep the schema additive with an empty table
   on upgrade and a tested feature-off rollback.
3. **Approve one destination.** In main.py and core/avip_session.py negotiate
   a separate recovery_v1 capability on a new unauthenticated AVIP socket,
   with strict loopback peer, exact Host and Origin, no proxy trust. No
   provider or microphone required. Reject principal switching and mixed
   auth modes. Browser requests a pending reference with no run selector.
   Show a random 128-bit reference only on that connection. Launcher requires
   interactive TTY entry of the displayed reference, shows the matching
   purpose and fingerprint for comparison, lists up to 16 eligible runs
   from the verified account/installation/current scope with time, state and
   ID only, and requires explicit selection and confirmation. No unsolicited
   prompts, web approvals, stdin automation or auto-selection. Enrollment
   has a different purpose and explicit future-recovery consent.
4. **Consume once.** In local_recovery.py cap pending requests at 16, one per
   socket for 60 s, throttle attempts and bind to process epoch and purpose.
   Under one serialized transition recheck identity, consent, binding, live
   socket and deadline, consume the reference, rotate live access for
   that run and install one 120 s nonrenewable read capability on the original
   socket only. Use suspend-aware elapsed time and reject clock anomalies.
   Never return a token. A stolen reference cannot approve or redirect a read.
   A hijacked approved socket can read that run until revoked or expired.
   Rotation preserves other pending requests, each requiring confirmation.
   Explicit launcher revocation closes live access for the selected run
   and clears **all** pending references because they have no run yet.
   A fresh request and approval can restore access. Retirement
   durably disables the binding before acknowledgement and prevents reissue.
   Serialize both with approval and outbound authorization. On disconnect,
   crash or restart discard pending and live state, even after consumption
   before acknowledgement. Repeat the ceremony. Never restore grants from disk.
5. **Constrain every read.** In core/durable_controls.py route recovered
   sockets only to attach and result through a dedicated restricted reader
   in core/durable_runs.py. Never pass this capability to generic require,
   discovery, lookup, voice tools, evidence, submit or cancel. Enforce
   ATTACH+PROGRESS+RESULT for attach and RESULT for result. Join binding
   and run inside each SQLite read transaction, matching original owner,
   selected ID, scope, installation and account. Revalidate live authority
   after awaits and before every outbound frame including snapshot, result
   and resume. Drop queued data on revoke or expiry. Already sent data
   cannot be recalled. Uniform access_denied with null field before cursor
   validation for unauthorized targets. No backend calls from this path.
   Existing reconciliation and TTL maintenance stay independent.
6. **Replay explicitly.** In clients/browser/{avip-client,workspace,run-panel}.js
   isolate recovery from pairedGrant and takeGrant. Keep the approved socket
   open for user-initiated reads. Show selected ID only after approval. Start
   at zero after reload or accept a user-selected cursor. Deduplicate by
   (run_id,cursor), advance only after rendering, replace with snapshot on
   gaps, offer explicit reset for invalid cursors. Clear sensitive UI on
   loss. Never resubmit, cancel, speak or start capture. Preserve 128-event
   history, terminal +3600 s null/unretained result and +86400 s tombstone
   deletion with binding cascade. Do not retire unresolved work by age alone.

## Offline evidence and release blockers

From repository root with Python 3.12 or later run

    PYTHONPATH=src python3 -B docs/adr/examples/recovery_cases.py

The [executable model](examples/recovery_cases.py) uses real SQLite reserve,
observation, restart by reopen, replay and prune. Identity, consent, sockets,
time and the surviving binding map are simulated. Installation continuity
and current gateway scope are SIMULATED verified external inputs. The copy
test duplicates SQLite and bindings and rejects mismatched or absent inputs.
It cannot detect a copy presented with identical inputs. It tests serialized policy,
not native authentication, concurrency, atomic enrollment or AVIP integration.

Before enabling, add tests/test_local_recovery.py for real peer/account
failures, unsafe state, concurrent double approval (one winner), revoke
during streaming, rotation, retirement across restart, crash before/after
commit and uncertain dispatch with zero duplicate backend calls. Extend
tests/test_jev28_wire_contract.py and protocol fixtures for negotiation,
denied operations, indistinguishable errors and per-frame expiry. Extend
tests/browser-pairing-isolation.cjs for fresh tab, reload, no persisted
authority, original-pair isolation and no media or write traffic. Verify a
new voice session can explicitly attach without granting tools the result.
Review again before enabling, widening trust or changing retention. Disable
the flag and restart to invalidate recovery without touching durable owners.

## Gate 1 partial evidence — test only, recovery remains disabled

    python3 -B -m unittest discover -s tests -p test_macos_peer_credentials.py -v

On Darwin 27.2.0 arm64 with Python 3.9.6, all three standalone tests passed
outside the execution sandbox (sandbox bind returned EPERM). Other platforms
explicitly skip. The server and spawned client each checked equal, nonzero
local real and effective UIDs. Darwin getpeereid on the accepted and connected
AF_UNIX sockets returned the expected peer effective UID in both directions.
Neither endpoint learned the peer real UID.

The wrong expectation, invalid descriptor, missing result and unsafe local UID
pairs were injected. No second account was exercised. Disposable fixtures
showed 0700 directory and 0600 socket and regular file modes. Static lstat
checks rejected altered directory/file modes, final symlinks and a different
file inode while the original was retained.

Next gate requires independent review and negative Mac tests for race-safe
path and socket handling, ACLs, stable local account identity and independent
installation/database continuity. All remain unimplemented. Snapshots cannot
exclude substitution between checks and use. Keep recovery unavailable on
any missing proof. This harness issues no authority and has no runtime caller.
