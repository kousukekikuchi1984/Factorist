# Offline request mediation contract (P12-MD01)

Status: MD01 specification + synthetic harness only. This document
defines **TARGET BEHAVIOR** for the MD02-MD07 implementation steps.
It grants no trial authority. Issue #39 remains OPEN / BLOCKED /
NO-GO. D1-D7 remain unproved for live use. No live trial was run.

## 1. Purpose and ownership

A controlled route may send only through a host-owned, per-trial
sender. The host (Factorist product process on the owner-controlled
host) owns:

- the trial generation identity and its protected policy/binding
  digests,
- durable slot allocation and send-start markers,
- the sole active sender capability handed to the adapter for one
  supervised attempt,
- stop state and expiry checks, and
- reconciliation from independently recorded arrivals.

The adapter is untrusted for counting: anything it claims about
sends, arrivals, or billing is a claim, never evidence. The
independent endpoint (oracle) is owned by the host/harness, is not
writable by the adapter except by invoking the sender capability,
and is the only source of "arrived" counts. The F01-F12 test host
is not product authority and is not reused as one here.

Trust follows `docs/trust-boundaries.md`: a grant answers who may
request, protected policy determines limits, the host controls
whether an effect can occur, an independent record substantiates
what occurred, and a verifier decides artifact acceptance. None of
these substitutes for another. Synthetic clocks and principals in
tests stand in for host configuration; they are not live clocks,
accounts, or credentials.

## 2. Operations

| Operation | Caller / owner | Trusted inputs (host-verified, never adapter-supplied) | Effect on success | Refusal outcomes |
|---|---|---|---|---|
| `open` | Host operator (protected config) | generation id, cap, warning threshold, approved plan/policy digest, host adapter binding digest/version, expiry bound, allowance key/windows | Generation becomes open; exactly one generation is active per trial at a time | `already_open`, `cap_unproven`, `unknown_enforcement`, `adapter_identity_mismatch`, `route_not_approved` |
| `submit` | Supervised attempt (via host service) | request identity (operation-scoped), current generation, current policy/binding digests, stop state, synthetic/host clock | Durable slot allocated (1-based slot number). Submission alone sends nothing | `not_open`, `duplicate`, `stop_active`, `expired`, `cap_exhausted`, `authority_drift`, `insufficient_capacity` |
| `begin_send` (send-start) | Host sender only, immediately before invoking the endpoint | allocated slot, unconsumed single-use permit, no other in-flight request, no stop, not expired, digests still current | Send-start marker persisted; permit consumed; this becomes the sole in-flight request | `unknown_request`, `in_flight_active`, `permit_consumed`, `stop_active`, `expired`, `authority_drift`, `fanout_unenforceable` |
| `stop` | Owner/operator or automatic protective stop | stop reason (minimal, durable) | New send-starts refused; independent stops survive resume until explicitly cleared by an authorized resume decision. Stop never sends or retries | — (stop itself is recorded; unauthorized stop/resume actors are refused by existing authority checks) |
| `resume` | Authorized owner decision (existing grant) | reason, current policy/window identity, competing stops, exposure | Clears the latch/stop it is scoped to so future sends may be re-evaluated. **Resume starts no work and consumes no slot** | `authority_drift`, `latch_origin_unbound`, `active_stop`, `exposure_unknown`, `allowance_resume_reason_missing` |
| `sender_return` | Host sender | in-flight identity, exceptions from the endpoint call | Records sink return separately from arrival; clears in-flight | `not_in_flight` (harness invariant) |
| `reconcile` | Host (independent observation) | independent endpoint arrivals, durable started/returned markers | Bills/settles only independently arrived counts; ambiguous started-but-unreturned exposure remains unknown, never zero | `outcome_unknown` where evidence is contradictory or missing; never auto-resend |

Rules that hold across all operations:

- One supervised attempt, one active sender, **at most one
  in-flight request**. A second `begin_send` while one is in
  flight is refused (`in_flight_active`).
- **No reusable send permit.** The permit is consumed at the
  send-start marker. Replaying `begin_send` for the same request
  after return or crash is refused (`permit_consumed`); identical
  resubmission is a `duplicate`, not a retry.
- No database write transaction is held while waiting for a
  sender/endpoint response. Resolve and pin evidence, then write
  in a short transaction, then invoke, then record the outcome.
- Revalidate stop, expiry, authority digests, and cap immediately
  before send-start, serialized with stop/resume/settlement on
  separate connections where the store requires it (existing
  SQLite transaction boundary).

## 3. Distinct lifecycle counts

These counts are never conflated:

| Count | Meaning | Source of truth |
|---|---|---|
| `submitted` | Unique requests accepted for allocation | Host submission record |
| `allocated` | Durable slots granted (slot numbers 1..cap) | Host slot record |
| `started` | Send-start markers persisted (permit consumed) | Host marker |
| `sink_returned` | Sender invocation returned (with or without exception observed by host) | Host sender wrapper |
| `arrived` | Independently recorded endpoint arrivals | Independent endpoint/oracle only |
| `billed` | Reconciled/settled counts derived from `arrived` | Host reconciliation over endpoint records |
| `refused` | Attempts refused before send-start (or sender-boundary cap refusals counted separately by the harness) | Host refusal records with durable reasons |
| `unknown_exposure` | `started - sink_returned` (ambiguous in-flight/crashed sends) | Host markers; never inferred as zero |

Slot rule (target and allowance-observed): slots are 1-based.
Under cap 100, slot 100 remains eligible unless another stop
intervenes; slot 101 cannot cross (`cap_exhausted` /
`insufficient_capacity` at the allowance boundary). Warning
thresholds (e.g. allocation reaching the warning level) admit
with a warning and do not latch unless the configured policy is
pause-on-threshold; hard-cap crossing still refuses.

State transitions (target):

```text
submitted -> allocated -> sending -> arrived -> billed
                         |        -> returned_no_arrival
                         |-> ambiguous (crash after marker, no return)
allocated --(stop/drift/expiry at begin_send)--> allocated (refused, unstarted)
```

## 4. Mapping to existing product boundaries

| Contract element | Existing surface (observed today) | MD step that persists/extends it |
|---|---|---|
| Host binding / enforcement proof | `HostAdapterBinding`, `CountingSender`, `adapter_fanout_capability` in `src/factorist/execution.py`; opaque/observer-only held (`fanout_unenforceable`) | MD03 |
| Allowance slot/cap/warning | Allowance reservations, thresholds, latches in `src/factorist/store.py` (admission, pause/resume, settlement) | MD04 |
| Durable attempt/launch/invocation records | ExecutionService attempt records, launch markers, reconciliation evidence | MD02/MD06 |
| Serialized dispatch vs stop/resume | Final-gate revalidation + TB07 deterministic race barriers | MD05 |
| Independent arrival oracle | Harness FakeSink / endpoint oracle in tests (TB03/TRUST §3.4) | MD01 harness; MD06 persistence |
| Reconciliation/billing separation | Observed-settlement paths (billing from independently joined facts, `block_work` preserved, acceptance separate) | MD06 |

Existing opaque-route denial stays observable: observer-only and
opaque adapters are held before invocation with zero launches and
zero sink arrivals. MD01 changes no product behavior; MD02-MD07
own persistence, binding, allocation, serialization, and recovery.

## 5. Refusal reasons (minimum durable set)

Route/enforcement: `unknown_enforcement`, `fanout_unenforceable`,
`fanout_unverified`, `fanout_exceeded`, `adapter_identity_mismatch`,
`route_not_approved`, `cap_unproven`, `cap_exhausted`.
Allocation: `insufficient_capacity`, `threshold_pause`,
`threshold_pause_latched`, `stale_evidence`, `window_conflict`.
Authority: `policy_revision_mismatch` / `authority_drift`,
`route_authority_missing`, `latch_origin_unbound`,
`active_stop` / product-paused denial, `exposure_unknown`,
`allowance_resume_reason_missing`.
Harness/target: `not_open`, `already_open`, `duplicate`,
`unknown_request`, `in_flight_active`, `permit_consumed`,
`expired`, `not_in_flight`.
Outcome: `outcome_unknown` (ambiguous), never auto-resend.

## 6. Vectors

Frozen target vectors live in `tests/fixtures/mediation-vectors.json`
and are executed by `MediationOracleVectorTest` in
`tests/test_product_mediation_md01.py`: normal lifecycle,
slot 100/101, warning threshold, duplicate + permit reuse,
stop/resume, authority drift, ambiguous crash, adapter-claim
cannot manufacture arrival, and expiry. Each vector asserts exact
counts, states, and refusal sequences.

Product probes in the same module are labeled OBSERVED PRODUCT
BEHAVIOR and exercise current surfaces: mediated cap with three
actual sender entries (1 arrival, 2 refusals), silent-claim adapter
(claimed success, 0 arrivals), opaque denial (0 invocations),
observer-only denial, allowance slot 100 admitted / slot 101
denied `insufficient_capacity`, duplicate admission replay and
conflicting replay refusal, policy-drift denial
(`policy_revision_mismatch`), warning-only admission without latch,
stop before dispatch (zero launches), and crash-after-marker
exposure preservation after reopen.

## 7. Non-goals and limits

- No product-code change in MD01; the oracle is a test harness
  reference model, not a shipped sender.
- No live transport, provider discovery, credentials, billing,
  listeners, tunnels, OAuth, component/pin/workflow changes, or
  trial-candidate changes.
- Switching a real opaque route to mediated, or bypassing a
  denial, is out of scope and forbidden by this contract.
- D1-D7 remain unproved for live use. Final independent
  acceptance remains with Astra and the owner.
