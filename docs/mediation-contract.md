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
| `submit` | Supervised attempt (via host service) | request identity (operation-scoped), current generation, current policy/binding digests, stop state, synthetic/host clock, unresolved-exposure state | Durable slot allocated (1-based slot number). Submission alone sends nothing. Authority drift is rejected **before** allocation, consuming no slot | `not_open`, `duplicate`, `unresolved_exposure`, `unresolved_delivery`, `stop_active`, `expired`, `cap_exhausted`, `authority_drift`, `insufficient_capacity` |
| `begin_send` (send-start) | Host sender only, immediately before invoking the endpoint | allocated slot, unconsumed single-use permit, no other in-flight request, no unresolved exposure, no stop, not expired (expiry is exclusive: `now >= expires_at` refuses), digests still current (re-checked here, not only at submit) | Send-start marker persisted; permit consumed; this becomes the sole in-flight request | `unknown_request`, `in_flight_active`, `permit_consumed`, `unresolved_exposure`, `unresolved_delivery`, `stop_active`, `expired`, `authority_drift`, `fanout_unenforceable` |
| `stop` | Owner/operator or automatic protective stop | distinct stop reason (minimal, durable); stops are a set, not a flag | New submissions/send-starts refused while any stop remains. Independent stops survive resume until that specific reason is cleared by an authorized resume decision; clearing one never clears another. Stop never sends or retries | — (stop itself is recorded; unauthorized stop/resume actors are refused by existing authority checks) |
| `resume` | Authorized owner decision (existing grant) | reason, current policy/window identity, competing stops, exposure | Clears only the named stop reason it is scoped to. **Resume starts no work and consumes no slot.** Resume is refused while unresolved exposure exists | `unresolved_exposure`, `unresolved_delivery`, `authority_drift`, `unknown_stop`, `latch_origin_unbound`, `active_stop`, `exposure_unknown`, `allowance_resume_reason_missing` |
| `endpoint_crossing` | Independent endpoint (harness/host-owned) | matching started request (still in flight, or already returned but not yet confirmed arrived — delayed independent confirmation) | Records an independent arrival for that request. This is the **only** arrival-recording path; a sender return never implies it | `not_in_flight` (harness invariant) |
| `sender_return` | Host sender | in-flight identity, exceptions from the endpoint call | Records sink return separately from arrival; never infers arrival or zero exposure; clears in-flight | `not_in_flight` (harness invariant) |
| `billing_fact` | Independent synthetic billing source (host resolver) | request identity, billing id | Records a separate billing fact for later identity join; duplicate billing ids are refused. A fact alone bills nothing | `duplicate_billing_fact` |
| `reconcile` | Host (independent observation) | independent endpoint arrivals, durable started/returned markers, billing facts joined by request identity | Bills only arrivals with a matching unconsumed billing fact, and binds settlement to `(request, arrival)` exactly once: a second fact or reconcile replay (explicit or bulk) is held as `duplicate_settlement` with the extra fact preserved unconsumed as conflicting evidence. Arrival without a fact is `billing_missing`, a fact without arrival is `billing_without_arrival`. Ambiguous started-but-unreturned exposure remains unknown, never zero, and blocks further allocation/start/resume | `billing_missing`, `billing_without_arrival`, `duplicate_billing_fact`, `duplicate_settlement`, `outcome_unknown`; never auto-resend |

Rules that hold across all operations:

- One supervised attempt, one active sender, **at most one
  in-flight request**. A second `begin_send` while one is in
  flight is refused (`in_flight_active`).
- **No reusable send permit.** The permit is consumed at the
  send-start marker. Replaying `begin_send` for the same request
  after return or crash is refused (`permit_consumed`); identical
  resubmission is a `duplicate`, not a retry.
- **Ambiguous exposure blocks everything downstream.** After a
  crash following the send-start marker (started but not
  returned), all further submissions, send-starts (including
  for already-allocated requests) and resumes are refused with
  `unresolved_exposure`. The crashed request keeps its slot and
  its spent permit; there is no implicit replay. Billing an
  independently confirmed arrival does not clear return
  ambiguity.
- A sender return without an independent endpoint crossing
  leaves delivery **unresolved** (`unresolved_delivery`): the
  slot is retained and later submit/begin/resume are refused
  until the endpoint independently confirms the crossing
  (delayed confirmation resolves it; the return itself never
  does, and never proves non-delivery either).
- Authority drift is checked at `submit` (before any slot is
  consumed) and again at `begin_send`. Expiry is exclusive:
  `now >= expires_at` refuses both submission and send-start;
  `now == expires_at - 1` may still proceed.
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
| `arrived` | Independently recorded endpoint arrivals (`endpoint_crossing` for the matching started request) | Independent endpoint/oracle only; never the sender return or an adapter claim |
| `billed` | Reconciled/settled counts: arrivals joined to a matching billing fact by request identity, at most once per arrival | Host reconciliation over endpoint records + independent billing facts; arrival alone never bills; a second fact/replay is `duplicate_settlement` |
| `refused` | Refused attempts (pre-send-start refusals, sender-boundary cap refusals, and post-start reconciliation holds such as `billing_missing` / `billing_without_arrival` / `duplicate_billing_fact` / `duplicate_settlement`) | Host refusal records with durable reasons |
| `unknown_exposure` | `started - sink_returned` (ambiguous in-flight/crashed sends). While > 0 from a crash, allocation/start/resume are blocked. A normal return makes this 0 even when delivery is still unconfirmed — that separate state is `unresolved_delivery`, never inferred as delivered | Host markers |
| `unresolved_delivery` | Requests that returned without an independent endpoint crossing. A return alone cannot prove non-delivery, so delivery stays unresolved (distinct from `unknown_exposure`) and blocks allocation/start/resume until an independent endpoint confirmation (`endpoint_crossing`, possibly delayed) resolves it | Endpoint records; the slot is retained while unresolved |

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
                                      |-> arrived_no_return (crash after crossing, before return)
                         |-> returned_no_arrival (return without endpoint crossing)
                         |-> ambiguous (crash after marker, no return, no arrival)
allocated --(stop/drift/expiry/unresolved at submit or begin_send)--> allocated (refused, unstarted, no slot/permit consumed)
sending --(crash)--> ambiguous/arrived_no_return: blocks all later submit/begin_send/resume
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
`unresolved_exposure`, `unresolved_delivery`, `unknown_stop`, `billing_missing`,
`billing_without_arrival`, `duplicate_billing_fact`, `duplicate_settlement`,
`expired`, `not_in_flight`.
Outcome: `outcome_unknown` (ambiguous), never auto-resend.

## 6. Vectors

Frozen target vectors (schema v2) live in `tests/fixtures/mediation-vectors.json`
and are executed by `MediationOracleVectorTest` in
`tests/test_product_mediation_md01.py`: normal lifecycle,
slot 100/101, warning threshold, duplicate + permit reuse,
distinct-stop resume, authority drift at submit and begin_send,
ambiguous crash blocking all downstream work, adapter-claim
cannot manufacture arrival, exclusive-boundary expiry,
arrival-then-crash without return, return without arrival
(blocking unresolved delivery), delayed billing (positive),
duplicate billing fact, wrong-request billing, double-settlement
held (second fact and explicit+bulk replay), two facts before
settlement, and delayed-crossing resolution of return-only
unresolved delivery (positive control) — 17 scenarios. Each vector asserts exact counts, states,
and refusal sequences, plus intermediate checkpoints where listed. A mandatory
vector-set test in the same module pins the scenario IDs,
required events with ordered distinct-occurrence counts (e.g.
V4's duplicate submit, in-flight attempt, and post-return
permit-reuse attempt are three separate ordered occurrences),
and critical pinned outcomes (counts + refusal sequences)
independently of the editable fixture, including the original
nine scenarios; a mutation test proves the reduced V4 reuse case
(delete post-return begin_send, decrement refused, drop
`permit_consumed`) is rejected. Deleting, duplicating, or
gutting a mandatory scenario therefore fails CI.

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

## 8. MD02 persistence (implemented)

Schema v22 adds the mediation ledger to the Factorist store:
`mediation_generations` (one trial per approval/trial ref and one
supervised attempt per admission, bound to product, principal, plan
revision digest, policy digest, admission, reservation, allowance
key/window, route digest, generation and expiry),
`mediation_requests` (unique `(generation, request)` identity with
monotonic `allocated_seq`, at most one `active` request per
generation enforced by a partial unique index), and append-only
`mediation_events` (per-generation monotonic `seq`, bounded reason
codes, payload digests only — no prompts, responses, secrets or raw
account identifiers; UPDATE/DELETE are trigger-rejected).
Existing reservations/attempts remain authoritative; opening or
registering writes no allowance debit. Dispatch is not enabled by
MD02 (MD05 owns serialized delivery).

## 9. MD03 protected opening (implemented)

`MediationService` (`src/factorist/mediation.py`) is the internal
offline opening path in front of the MD02 ledger. The caller
payload is deep-copied and frozen before checking (unknown keys and
caller trust/override/redirect/batch/retry/fallback-style keys are
rejected at any nesting depth). Validation re-checks, fail-closed
and before any ledger write: the run-approval grant (owner
decision), plan revision + policy digests, admission/reservation
scope, every applicable allowance window at decision time,
trusted-time freshness, exclusive sender ownership via a mediated
host binding, and an independently resolved `mediation_route_binding`
fact (synthetic-host authority only) binding destination digest,
exact model + variant, free-only synthetic account, zero-charge
guarantee, and mediation exclusivity. Generation expiry is the
earlier of approval + 24 hours (exclusive) and attempt completion.
Real opaque adapters remain unavailable (`fanout_unenforceable`);
denied opens write no generation and cause zero invocations.
Serialized delivery remains MD05.

## 10. MD04 atomic slot allocation (implemented)

`allocate_mediation_request` commits, in one `BEGIN IMMEDIATE`
transaction: idempotency check, generation/stop/expiry/policy
revalidation, product-pause check, every reserved-window balance
projection against the tighter cap (denominator/hard limit), the
`registered -> allocated` transition, the `request_allocated`
event, and exactly one durable `slot_warning_emitted` event when
the warning slot (80 in the synthetic reference policy) is
allocated. Allocation never activates a sender: the send-start
marker remains separate (MD05). Identical command replay returns
status only; conflicting command reuse durably stops the trial
(`generation_stopped`, reason `conflicting_reuse`). Slot 100 can
allocate; slot 101 is refused (`cap_exhausted` /
`insufficient_capacity`) before any marker, and the durable
allocated count cannot be refreshed by reopen, reconnect, or
window rollover.

## 11. MD05 serialized delivery (implemented)

`MediationService.begin_send` freezes the send payload, re-resolves
the route fact and recomputes its digest (must equal the generation
route digest from opening), rechecks applicable-window coverage at
crossing time, then persists the send-start marker in one store
write transaction that also revalidates generation state, distinct
active stops, exclusive expiry, outstanding reservation, allocated
state, and single-in-flight ownership (partial unique index).
`raise_mediation_stop` / `resume_mediation_generation` record
distinct stop reasons as append-only events; resume clears exactly
one named reason, launches nothing, and never clears independent
stops. Stop and send-start serialize on the SQLite write lock:
stop-first yields zero arrivals; send-first permits only the
already-started request to cross. `complete_mediation_send`
records sender return (`active -> returned`) separately from any
independent arrival; MD06 owns arrival/billing reconciliation.

## 12. MD06 recovery and reconciliation (implemented)

Schema v23 adds `mediation_arrivals` (independent endpoint records,
unique per request), `mediation_billing_facts` (versioned,
correctable before settlement, immutable history), and
`mediation_settlements` (unique per request). Recovery is an
explicit scan after reopen: in-flight sends become `arrived` (when
an independent arrival exists) or `ambiguous`; exposure is derived
from durable events, so a started-not-returned send blocks further
allocation/send/resume even after its arrival is billed, and a
returned-without-arrival request blocks as `unresolved_delivery`
until a delayed independent crossing resolves it. Release requires
an independently resolved no-start proof bound to the request and
never recycles its sequence. Settlement binds one effective
billing fact to one arrival exactly once (`duplicate_settlement`
held thereafter); mediation settlement settles no allowance
reservation and grants no acceptance.

## 13. MD08 bookkeeping transition table (implemented)

`set_mediation_request_active` is ledger bookkeeping only and
must never mint a send permit or rewind delivery state:

| From \\ Op | activate=True | activate=False |
|---|---|---|
| `registered` | refused (`mediation_activation_requires_allocation`) | recorded no-op (command consumed) |
| `allocated` | refused (`mediation_activation_not_authorized` — a slot is not permission to send; use `begin_mediation_send`) | recorded no-op, state unchanged |
| `active` | recorded no-op | refused rewind (`mediation_rewind_refused`) |
| `returned` / `arrived` / `ambiguous` | refused rewind | refused rewind |
| `billed` / `released` | refused rewind (no revival) | refused rewind |

Only `begin_mediation_send` authorizes a fresh crossing.
Compatibility: the MD02 bookkeeping primitive can no longer
create the `active` state at all (activation from `registered`
refused for missing allocation; from `allocated` refused
because a slot is not permission to send). Callers must use the
protected delivery path (`begin_mediation_send`) to start.
Recorded no-ops for already-active / not-yet-active requests
keep MD02 command-consumption guarantees. No schema change;
existing sequences and immutable history are preserved. MD09
additionally requires durable send-start evidence at the
arrival/settlement readers for historical rows.

## 14. MD09 send-start evidence at consumers (implemented)

Arrival recording, settlement, and generation closure now require
authentic committed send-start evidence: a durable `send_started`
event scoped to the same generation and request (and, when an
arrival exists, an `arrival_recorded` event ordered after it).
A mutable `active` flag, bookkeeping activation, sender return, or
billing fact cannot substitute. Historical rows lacking that
evidence are preserved untouched for diagnosis and refuse with
`send_start_missing`; no markers are inferred or retroactively
edited. Settlement rechecks the prerequisite inside its
transaction and binds at most one effective billing fact to the
arrival.

## 15. MD10 durable exposure derivation (implemented)

Unresolved exposure is derived from scoped durable events, never
from the mutable state label alone: a committed `send_started`
without `sender_returned` (and without a verified non-start
release) is `unresolved_exposure` even after arrival/billing; a
`sender_returned` without an independent arrival row is
`unresolved_delivery` even if a historical label was rewound to
`registered`. Allocation, send-start, resume, release and closure
all consult the same derivation; release additionally refuses
when send-start evidence contradicts the non-start proof
(`contradictory_evidence`). Delayed independent arrival resolves
only the matching request's delivery uncertainty.

## 16. MD11 provenance boundary (implemented)

Provenance principals differ by fact: the **requester** (actor)
undergoes authorization but cannot attest delivery; the
**protected endpoint observer** (synthetic endpoint authority)
supplies arrival facts; the **billing source** (synthetic billing
authority) supplies billing facts; the store verifies and persists
both. Arrival recording (schema v24 adds `arrival_ref`) and
billing-fact recording resolve typed facts through the host
evidence resolver at write time — scope, generation, request,
endpoint/billing identity, digests, amount/currency, and timing
must match exactly, authority must be the synthetic endpoint/
billing source, and missing/unavailable evidence fails closed
(`arrival_provenance_unverified` / `billing_provenance_unverified`).
Settlement re-verifies both facts at point of use inside its
transaction. Enforced inside Factorist: resolver-bound,
field-exact verification and fail-closed refusal. Still dependent
on a future external host: real endpoint observation, real billing
source, and any live enforcement — all unavailable offline; no
live compatibility or enforcement is claimed.

## 17. MD13 consistent arrival-evidence rule (implemented)

Delivery uncertainty (`unresolved_delivery`) resolves only on
verified arrival evidence, using the same scoped rules at every
consumer (allocation, send-start, resume, release, recovery,
settlement, closure): a matching committed `send_started` event, a
correctly ordered `arrival_recorded` event, and independently
verified provenance re-checked at the point of use (the stored
`arrival_ref` resolves to a synthetic-endpoint fact matching
generation, request, endpoint identity/digest and stored timing).
An arrival row alone — including historical row-only fixtures with
no event or no verified reference — never resolves uncertainty and
is retained for diagnosis. Missing, stale, conflicting,
unavailable, foreign or out-of-order evidence keeps
`unresolved_delivery` and blocks progress; no proof is invented,
edited or backfilled. A confirmed arrival without a sender return
keeps crash exposure (`unresolved_exposure`); a verified delayed
arrival resolves only the matching request; a verified non-start
release still resolves its request. Compatibility: historical
rows keep their stored form; stores whose resolver cannot verify
an arrival fail closed until matching evidence is available.
