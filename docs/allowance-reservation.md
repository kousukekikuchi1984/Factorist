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
  within. If any reservation's effect is unknown, the upper bound
  is **unknown** and no new reservation is admissible.

Settlement converts outstanding → confirmed atomically in one
transition, so projected totals never double-count and never gap:
settling with actual `a` against bound `b` changes projected by
exactly `a − b`.

## Thresholds (configurable, exact boundaries)

Policy: warning threshold `W` and hard limit `H`, integers with
`0 <= W <= H` (invalid policy is a configuration error, rejected
before any evaluation). Both compare against `projected`:

| Projected vs threshold | Outcome |
| --- | --- |
| `< W` | Admit, no warning |
| `== W` | Admit with `warning` (boundary is inclusive) |
| `W < projected <= H` | Admit with `warning` |
| `== H` | Admit with `warning` (hard limit is inclusive) |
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
7. `duplicate_request_conflict` — same operation id replayed with
   different parameters (identical replays return the original
   reservation and count once).

Otherwise the reservation is admitted, with `warning` iff
projected >= W.

## Reservation lifecycle

| Transition | Effect | Exactly-once / error behavior |
| --- | --- | --- |
| `reserve(actor, operation_id, max_bound)` | Creates an outstanding reservation under that actor's separate grant, against the shared pool | Identical replay returns the original reservation, no double count; changed-parameter replay ⇒ `duplicate_request_conflict` |
| `settle(reservation_id, actual)` | outstanding −= bound; confirmed += actual. `actual > bound` settles with an `overrun` flag — the consumption already happened and is accounted, not hidden | Second settle ⇒ `already_settled`, balances unchanged |
| `release(reservation_id)` | outstanding −= bound; reservation closed unused | Settled/released reservations cannot be released again |
| `mark_unknown(reservation_id)` | Reservation retained as-is; effect unknown | Blocks every new `reserve` (`unknown_effects_outstanding`) until resolved |
| `resolve_unknown(reservation_id, actual)` | Settles exactly once (as `settle`) | Only exit from the retained state; never a silent reset |

Shared allowance, separate grants: capacity is pooled, but every
reservation keeps its actor grant and per-actor subtotals are
queryable. One actor's reservations never settle or release
another actor's.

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

## Existing behavior vs this target

| Aspect | Today | Target (this spec) |
| --- | --- | --- |
| Slot control | Single-slot admission; duplicates rejected | Shared-pool reservations with proven max bounds |
| Budget | Plan-budget digest equality check at admission | Warning/hard thresholds over projected consumption |
| Unknown effects | Held attempt blocks the slot | Retained unknown reservations block the allowance |
| Settlement | Attempt classification/reconciliation | Exactly-once settle with overrun accounting |
| Windows | Entitlement unsupported from worker reports | Fixed/rolling windows per evidence contract |
