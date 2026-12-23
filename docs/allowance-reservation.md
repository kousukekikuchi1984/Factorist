# Reservation, pause and settlement for shared allowances (target specification)

Basis: managing revision `803f8e11fde3a3b741a015b77b67f871cbbb08fa`
(P12-F merged). This specifies a deterministic offline reference
model — exercised only by the test-only classifier in
`tests/test_allowance_reservation.py` — for admitting one bounded
operation against a shared allowance without double-counting.
**No production ledger exists today**: Factorist admission is
single-slot with a plan-budget digest check, and Allocist remains
the recommender. Factorist would own the reservation boundary
described here. All threshold values in tests are invented.
Passing synthetic tests proves no production enforcement.

Inputs follow the [entitlement evidence contract](entitlement-evidence.md):
one allowance (opaque key, unit, denominator, fixed or rolling
window), many actors, separate grants per actor.

## Quantities

All amounts are integers in the allowance unit. For the window
containing the decision time:

- `confirmed` — settled consumption in this window.
- `outstanding` — sum of max bounds of reservations not yet
  settled or released in this window, including carried
  reservations from earlier windows (see Rollover).
- `projected(op)` — `confirmed + outstanding + op.max_bound`.
- `safe_remaining` — `denominator − confirmed − outstanding`.
- `headroom` — `min(denominator, hard_limit) − confirmed − outstanding`:
  the proven upper bound any next operation's max bound must fit
  within. If any reservation's effect is unknown, balances report
  `headroom: null` with `effects_unknown: true` (the nominal
  `safe_remaining` arithmetic is not a dispatchable bound) and no
  new reservation is admissible.
- Per-actor subtotals (`per_actor_outstanding`,
  `per_actor_confirmed` for the current window) are reported in
  every balance snapshot alongside the pooled totals.

Settlement converts outstanding → confirmed atomically in one
transition, so projected totals never double-count and never gap:
settling with actual `a` against bound `b` changes projected by
exactly `a − b` (and records `overrun` when `a > b`). Amounts
must be non-negative integers and the settlement window key
must be well-formed; both are validated after existence/actor
checks. Any retained-unknown reservation blocks new
reservations for that allowance (`unknown_effects_outstanding`)
until explicitly resolved. Since P12-RM04 balance
`outstanding` is window-scoped: a bound counts only against
windows it was reserved for (plus the rolling rollover carry
into later aligned periods until settled), and per-window
reporting is exact for each applicable window.

P12-AC04 binds attribution to each active window: each reservation
stores per-window observation attribution (`window_observations_json`:
identity, coverage, unit, usage, observed_at/expires_at cutoff) and
admission/dispatch use the matching window's cutoff/consumption.
Dispatch denies when a stored observation is missing for the active
window key (for example a rolling rollover to a new period) or when
coverage/expiry attribution is stale/ambiguous.
Legacy multi-window reservations with a NULL/ambiguous aggregate keep no new
dispatch rights; resolution path is explicit operator reconciliation/release or
a fresh reservation with per-window evidence (no automatic invented allocation).

## Latched pauses and resume (P12-RM05)

Warning-only policies never pause. With `pause_on_threshold`,
reaching the warning threshold inside an admission or dispatch
transaction durably latches `(allowance_key, window_key)`
(schema v20 `allowance_latches`, additive): later requests —
even smaller ones that would fit — deny
`threshold_pause_latched` until an authorized resume
(`set_pause` operation, auditable reason; CLI `resume-allowance`)
clears the latch. Before clearing, resume revalidates authority/scope,
retained-unknown exposure, and reservation context (active windows,
pending exposure/capacity, hard limits, and evidence validity) inside
the same transaction; it does not clear threshold pause when those
conditions block. Resume creates no retry: dispatch still rechecks
authority, windows, pending exposure, and hard limits at the final
dispatch boundary, and the hard cap always applies. Latches survive
restart and serialize against competing admissions through the same
transactions.

**TB06 (#173) origin binding and legacy-latch handling:** new latches
record protected origin metadata in `allowance_latch_bindings`
(binding marker, allowance-policy revision digest, scope/pool context,
product, period key, generation) while keeping the legacy
`allowance_latches` 5-column row shape compatible. Latches without
verifiable policy revision/scope origin metadata are not marked bound.
Resume clears only bound latches whose origin metadata is present and
consistent with current authoritative state (period still valid, no
stale generation, no allowance-policy replacement or ambiguous
outstanding reservation context). Unbound legacy latch rows (no
verifiable origin binding) are preserved with stable reason
`unbound_legacy_latch` and are never auto-cleared or
auto-reauthorized. A verifiable bound latch with no outstanding
reservation may still clear when authorized; resume never starts work
and preserves independent stops. An explicit audited repair path
(`repair-allowance-latch` / `repair_allowance_latch`, `set_pause`
authority + reason) records repair history/fact and may bind verified
origin metadata for a subsequent authorized resume; it does not clear
the latch, does not reauthorize automatically, and does not launch
work.

## Thresholds (configurable, exact boundaries)

Policy: warning threshold `W` and hard limit `H`, integers with
`0 <= W <= H` (invalid policy is a configuration error, rejected
before any evaluation). Both compare against `projected`:

| Projected vs threshold | Outcome |
| --- | --- |
| `< W` | Admit, no warning |
| `W <= projected <= H` | Admit with `warning` (both boundaries inclusive) |
| `> H` | Deny `hard_limit_exceeded` |

A single operation whose bound crosses a threshold is judged on
its projected total, not its starting position. Denial precedence
(first match wins, evaluated in this order):

1. `unknown_maximum_cost` — the operation has no proven max bound.
2. `unbounded_fallback` — the operation would fall back to an
   unbounded paid path; unbounded work is never admissible.
3. `unknown_effects_outstanding` — a retained reservation's effect
   is unknown (see Interruption); blocks all further work.
4. `hard_limit_exceeded` — projected > H.
5. `insufficient_capacity` — projected > denominator (possible
   when H > denominator).
6. `paused` — operator pause gate is set. Pause is an additional
   restriction only: it can never admit work beyond the hard
   limit, and hard-limit denial is reported first.
7. `threshold_pause` / `threshold_pause_latched` (P12-RM05) —
   a pause-on-threshold policy reached its threshold (latching
   the window durably), or the window is already latched.
   Latched windows deny even smaller follow-ups until an
   authorized resume (`set_pause` + reason, product-scoped to
   every latched product) clears them; resume never overrides
   the hard limit above. Rolling-window latches are keyed by
   period: reaching the threshold in a later period re-latches
   that period; a prior period's latch does not carry into a
   new period (the new period starts unlatched, with fresh
   capacity).
8. `duplicate_request_conflict` — same operation id replayed with
   different parameters (identical replays return the original
   reservation and count once).

Otherwise the reservation is admitted, with `warning` iff
projected >= W.

## Reservation lifecycle

| Transition | Effect | Exactly-once / error behavior |
| --- | --- | --- |
| `reserve(actor, operation_id, max_bound)` | Creates an outstanding reservation under that actor's separate grant, against the shared pool | Identical replay returns the original reservation, no double count; changed-parameter replay ⇒ `duplicate_request_conflict` |
| `settle(reservation_id, actual, actor)` | outstanding −= bound; confirmed += actual. `actual > bound` settles with an `overrun` flag — the consumption already happened and is accounted, not hidden. Cannot settle a retained-unknown reservation | Second settle ⇒ `already_settled`, balances unchanged; retained ⇒ `retained_unknown` (use `resolve_unknown`) |
| `release(reservation_id, actor)` | outstanding −= bound; reservation closed unused | Settled/released reservations cannot be released again |
| `mark_unknown(reservation_id, actor)` | Reservation retained as-is; effect unknown | Blocks every new `reserve` (`unknown_effects_outstanding`) until resolved |
| `resolve_unknown(reservation_id, actual, actor)` | Settles exactly once (as `settle`) | Only exit from the retained state; never a silent reset |

Unknown reservation ids return the single reason
`unknown_reservation` from every transition; state-specific
reasons apply only to existing reservations. Check ordering for
every lifecycle transition is: existence (`unknown_reservation`)
→ actor ownership (`actor_mismatch`) → lifecycle state
(`already_settled`, `retained_unknown`, `invalid_transition`, …).
The product store additionally validates settlement
amount/window between the actor and state checks; the P12-G
reference model validates state first. Both deny with zero
mutation — only the reported reason differs for doubly-invalid
calls.
In the reference model the `actor` argument is optional for test
convenience — omitting it means *unchecked*; the target behavior
requires presenting the owning actor. `release` on a retained
reservation denies `unknown_effects_outstanding`;
`mark_unknown` on a non-outstanding reservation denies
`invalid_transition`.

Shared allowance, separate grants: capacity is pooled, but every
reservation keeps its actor grant, per-actor subtotals appear in
every balance snapshot, and `settle`/`release`/`resolve_unknown`/
`mark_unknown` presented with a non-owning actor are denied
`actor_mismatch`. One actor's reservations never settle or
release another actor's.

Request identity and replay: `operation_id` is a **global**
idempotency key within the allowance (another actor reusing it
conflicts). Identity is `(actor, operation_id, max_bound,
fallback_unbounded)` with exact types — amounts must be true
integers, so `True`/`1.0` never replay as `1`. An identical replay creates nothing and
returns the original reservation with its current lifecycle
status (`outstanding`, `settled`, …) — pause, unknown-effect, and
threshold gates for *new* work do not apply to it, and it is
counted exactly once. Any identity change follows the denial
precedence above and may end at an earlier denial (e.g. `paused`
or `unbounded_fallback`) or in `duplicate_request_conflict`.

## Rollover

Windows are fixed half-open or rolling-anchored per the evidence
contract. At rollover, `confirmed` for the new window starts at
0, but outstanding reservations from earlier windows **carry
over** and still count in `outstanding` until settled/released —
rollover never silently resets exposure. Settling a carried
reservation credits the current window's `confirmed` while
removing its outstanding bound, keeping projected totals
continuous (conservative, no double count, no gap).

## Contention and interruption traces (tested)

- Two actors race for the last capacity: the first reservation
  wins; the second is denied by projected thresholds with zero
  partial allocation.
- Duplicate request (same operation id, same bound): one
  reservation, counted once.
- Interruption after reserve, delayed reporting: reservation
  retained unknown; competing reservation denied; explicit
  resolution settles once; work resumes only afterward.
- Window rollover with an outstanding reservation: carried, not
  reset (above).

## Future atomicity boundary (not implemented)

When this model is ever implemented for real, reservation and
settlement transitions must execute as single atomic
compare-and-update transactions inside the Factorist store
(they read projected state and write the reservation/settlement
in the same transaction), with operation-id idempotency keys.
Allocist remains responsible for recommendation only; it never
reserves. That implementation is outside this offline phase: no
schema, ledger, or dispatch change is made here.

## Product implementation (P12-O)

Reservations are persisted in `allowance_reservations` (schema
v13) and committed atomically with the slot claim inside
`admit_reserved`'s transaction: capacity (confirmed in the
settlement window + outstanding including carried, per
applicable window) is rechecked under `BEGIN IMMEDIATE`, so
simultaneous claims across connections cannot both commit
against the last capacity. Each reservation binds the logical
operation id (globally unique per allowance), actor/grant,
approved budget digest, allowance key/unit/denominator, all
applicable windows, and the proven max bound. Settlement,
release, and unknown-resolution transitions are exactly-once
store operations with actor ownership checks; retained-unknown
reservations keep counting as outstanding (preserved exposure)
and settle only via explicit resolution. Warning/pause/hard
threshold *policy* enforcement at dispatch is P12-P; this step
persists the accounting boundary it will govern.

## Product implementation (P12-P)

Thresholds are policy fields bound at admission
(`warning_threshold`, `hard_limit`, `pause_on_threshold`,
`max_requests_per_operation`) and persisted on the reservation
(schema v14). Warning-only policies admit at/above the warning
threshold with an `allowance_warning` flag; pause-on-threshold
policies deny at/above it (`threshold_pause`) until exposure
drops via settle/release/rollover or the policy is amended —
resume (clearing an operator pause) revalidates grants,
exposure, and thresholds on the next admission and never
overrides them. The hard limit denies above it at admission
(pre-check and transactional recheck) and again at the
serialized dispatch gate (`allowance_dispatch_gate`, read under
`BEGIN IMMEDIATE` before workspace creation; the lock releases
before the Delegist subprocess runs, so concurrent admissions
or overrun settlements in between can still move projected
totals — bounded by their reservations except overruns).
Per-operation
fan-out is bounded by the declared `request_bound`: policies
with a cap refuse unbounded operations
(`fanout_unbounded`/`request_bound_exceeded`). Since P12-RM06
the caller-supplied internal-call estimate is advisory only
(malformed values still deny consistently through service and
CLI); enforcement is the trusted `CountingSender` at the
adapter boundary. P12-RM06-F1/AC01 strengthens the evidence standard:
a numeric bound alone does not prove per-request control below
the adapter. Controlled routes (a reservation exists) require
protected, version-bound capability evidence — `mediated`
adapters expose a sender hook and receive only a narrow
host-owned send capability;
each internal send is enforced before forwarding to a
host-owned sink guard, so the excess send does not reach the
sink. Since P12-TB03 the authority is a protected host binding
(`HostAdapterBinding`: exact launcher agent, adapter executable
and version as persisted on the admission row, plus the host's
verified egress scope), never an adapter declaration: for
`bounded` routes the HOST binding guarantees a maximum internal
requests per invocation for that exact identity and is admitted
only when that guarantee fits the bound; adapter-declared
maxima are not consulted. Observer-only/declaration-only
adapters and opaque adapters (including the pinned Delegist
binary, whose single subprocess invocation may contain many
provider requests) refuse before launch (`fanout_unenforceable`).
A host binding whose launcher, executable or version
contradicts the admitted catalog row is treated as opaque. Durable accounting stays
distinct: launches are attempts, invocations are adapter calls,
and `internal_calls` records actual internal sends for mediated
adapters (invocations otherwise — never a fabricated internal
count from a bound alone). Since P12-TB03, uncontrolled routes
(no reservation) without a host binding likewise keep opaque
invocation counting with unknown internal sends; with a
matching host binding they carry the verified mediated mode
for accounting, but no pre-invocation hold applies.

## Final dispatch decision (P12-RM05-F)

The allowance gate runs twice: an early gate before workspace
preparation and a durable final gate immediately before the
sender invocation, after preparation. Each gate is its own short
`BEGIN IMMEDIATE` transaction (no transaction is held across
workspace or sender work), so the final decision serializes
against competing admissions, pauses/latches, resumes, and
overrun settlements that land during preparation. Events
committing after the final gate are not ordered against the send
(no transaction spans sender work); the sender marker then
provides the durable exposure record. A final-gate
denial classifies the prepared attempt held with the gate reason
and zero internal calls. P12-RM06-F2 pins one no-start rule across
inspection, reconciliation readiness, and reservation release: a
positive durable sender marker (`internal_calls > 0`, which proves
the sender may have crossed — not proof of delivery) contradicts
any zero-launch claim (`sender_evidence_contradicts_no_start`)
and blocks release; verified no-start requires marker 0 (or a
legacy NULL marker plus full inspection proof: zero launches, no
changed paths, no report, receipt/dispatcher never crossed) and
releases slot/intent/reservation exactly once. Verified `never_started` reconciliation
then releases slot/intent/reservation exactly once. Resume is
bound to the allowance pool scope (every latched/reserved product
must be in the actor's products) and is blocked while any
reservation for the pool is `retained_unknown`; resume never
resubmits an attempt, clears product pauses, or overrides hard
limits (admission/final gate revalidate).

**P12-TB07 (#174) ordering proof:** `tests/test_product_tb07_dispatch_release_races.py`
exercises both orderings on separate connections with deterministic
barriers (resume vs dispatch decision, pause/overrun landing during
preparation, authority expiry and late sender markers versus
no-start release, and two competing release commands). Host-injected
named fault points bracket the final dispatch decision
(`before_dispatch_decision` / `after_dispatch_decision`, surrounding
the gate transaction) and the sender boundary (`sender_boundary`,
after durable launch/invocation intent and before `run_once`); they
are inert by default and only host/test code may supply them.
A late boundary/sender marker arriving after an attempt has been
reconciled is rejected (`attempt_already_reconciled`) so release and
a conflicting marker cannot both succeed; the reverse ordering
(marker first) blocks release with preserved unknown exposure.
Faults escape ordinary handling, leaving faithful durable state;
replaying the same command after reopen performs no implicit retry
or duplicate send.

## Multi-window capacity (P12-RM04)

A policy window may be a list of entries (fixed calendar and/or
rolling anchors); every entry active at decision time applies
and the slot + reservations for all of them commit atomically
or not at all. Trusted external consumption from the evidence
observation (`value`, plus `other_consumption` for shared keys —
the evaluator has already proved whole-attempt coverage and
window containment) is combined with confirmed local usage and
outstanding bounds without double counting. P12-RM04-F pins the
cutoff contract: the aggregate is total scope consumption as of
`observed_at` (persisted per reservation as
`external_observed_at`), attributed to every applicable window
containing the observation; local confirmed settlements are
counted only when settled at/after that cutoff (strictly-before
settlements are in the aggregate), so settlements already
reflected are counted exactly once and later ones count locally.
The cutoff applies only to shared keys: for independent keys the
aggregate is just this attempt's own value and cannot prove
inclusion of earlier settlements, so confirmed stays unfiltered.
Legacy reservations without a cutoff keep the unfiltered
confirmed sum (conservative). outstanding bounds
count only against windows they were reserved for, except the
rolling rollover carry, where an unsettled bound from the prior
anchored period still consumes the next period until settled.
No applicable window at decision time denies
(`outside_window`). Ambiguous coverage/units/bounds hold before
routing (`ambiguous_sharing`, `incompatible_unit`,
`unknown_maximum_cost`).

## Existing behavior vs this target

| Aspect | Today | Target (this spec) |
| --- | --- | --- |
| Slot control | Single-slot admission; duplicates rejected | Shared-pool reservations with proven max bounds |
| Budget | Plan-budget digest equality check at admission | Warning/hard thresholds over projected consumption |
| Unknown effects | Held attempt blocks the slot | Retained unknown reservations block the allowance |
| Settlement | Attempt classification/reconciliation | Exactly-once settle with overrun accounting |
| Windows | Entitlement unsupported from worker reports | Fixed/rolling windows per evidence contract |
