# Admission freshness and availability boundaries (target specification, D6–D7)

Basis: managing revision `bcf6d8f2d26a74dec392f7eab60f9235b800c0dc`
(P12-H merged). This specifies the time and readiness checks that
must hold **in addition to** identity checks
([route identity checks](route-identity-checks.md)) before
admission, against today's `src/factorist/admission.py`.
Implemented in admission/execution/CLI by P12-N (see Product
implementation below); the test-only reference evaluator in
`tests/test_evidence_freshness.py` remains the specification
oracle on synthetic cases.

## Clocks and units

Two distinct times are involved and must not be conflated:

- **Evaluation time** — Allocist-side `evaluated_at` from the
  routing input, epoch **seconds** (pinned fixture: integer).
  This is when the Allocist snapshot/evidence was evaluated.
- **Admission time** — Factorist-side decision time (the `now`
  of `AdmissionService.admit`, an ISO timestamp converted to
  epoch seconds). This is when Factorist would reserve.

Evidence freshness is judged at **both**: stale at evaluation is
useless, and evidence that expires between evaluation and
admission must not admit either. The reference model uses one
fixed synthetic clock per case (integer epoch seconds in the
fixtures; the evaluator also accepts finite numeric timestamps); real
deployments must use a single trusted clock source (wall clock
for epoch admission time, monotonic where elapsed time matters)
and treat Allocist timestamps as untrusted input.

## Freshness policy

- Maximum snapshot age `max_age` (seconds) is **operator
  Factorist policy**, not an Allocist contract value. No real
  policy value is specified or endorsed here.
- Target: the policy is **required** and must be a true
  `int` ≥ 0 (booleans and floats — even integral ones — are
  rejected). Missing/invalid configuration denies
  `freshness_policy_missing` (fail closed). Before P12-N no production
  caller configured it (neither the CLI nor the operations
  service passed the bound) and the check was disabled (D6).
- Age is `admission_time − evaluation_time`. Deny
  `stale_snapshot` iff `age > max_age`: exactly at the bound
  (`age == max_age`) is admissible, matching today's strict
  `>` comparison. Just below, at, and just above are all tested.

## Deterministic rejection reasons (target)

All applicable reasons are reported in this order; the primary
reason is the first. Missing authorities suppress dependent
comparisons (an invalid evaluation or admission time suppresses
age/expiry comparisons that need it; entry-level checks such as
availability `value` still report).

1. `admission_time_invalid` — admission clock missing,
   non-numeric, boolean, non-finite, or negative.
2. `freshness_policy_missing` — max-age policy absent/invalid.
3. `evaluation_time_invalid` — evaluation time missing,
   non-numeric, boolean, non-finite, or negative.
4. `future_evaluation` — evaluation time > admission time.
   (Before P12-N unchecked: negative age silently passed.)
5. `stale_snapshot` — age > max_age.
6. `availability_evidence_missing` — availability entry absent
   or malformed.
7. `availability_expiry_missing` — availability `expires_at`
   missing/invalid/non-finite.
8. `availability_stale` — availability `expires_at <= evaluation_time`
   (equality means expired).
9. `availability_expired_by_admission` — evaluation <
   availability `expires_at` <= admission time.
10. `availability_unavailable` — availability `value` is not
    `ready`.
11. `discovery_evidence_missing` — discovery entry absent or
    malformed.
12. `discovery_expiry_missing` — discovery `expires_at`
    missing/invalid/non-finite.
13. `discovery_stale` — discovery `expires_at <= evaluation_time`.
14. `discovery_expired_by_admission` — evaluation <
    discovery `expires_at` <= admission time.
15. `resource_unavailable` — an operator-supplied resource list
    exists (and is a list) and does not contain the resource, or
    is not a list at all. This is an additional constraint only
    (see below), never readiness evidence.

Availability and discovery are checked **independently**: each
needs its own present, unexpired entry. An operator-supplied
resource list can never substitute for underlying evidence — a
listed resource whose availability evidence is unavailable,
absent, or stale still denies (cases in the test suite).

On any denial the expected effect is zero: no reservation, no
dispatch, no fallback — the same posture as identity denials.

## Boundary summary

| Boundary | Semantics |
| --- | --- |
| age == max_age | Admissible (deny only above) |
| expires_at == evaluation_time | Expired (`<=`) |
| expires_at == admission_time (evaluation < admission) | Expired by admission (`<=`) |
| evaluation_time == admission_time | Not future; age 0 |
| evaluation_time > admission_time | `future_evaluation` |

## Product implementation (P12-N) vs prior behavior

Implemented in `AdmissionService.admit` (required configured
bound; per-kind evaluation at admission), `ExecutionService`
(pre-dispatch revalidation using the bound persisted on the
admission record — schema v12, falling back to the service
bound — when a bound exists or freshness evidence is
supplied; denial before workspace creation, launches stay 0,
intent stays prepared for the never-started path), and the
CLI (`--max-snapshot-age-seconds`
on `admit`/`execute-attempt`; omitting it denies admission
with `freshness_policy_missing`). Evaluation/expiry timestamps
must be numeric epoch seconds (ISO strings are accepted only
for the Factorist admission clock); huge integers classify
without float overflow. The characterization tests
were updated in the same change
(`test_missing_expiry_evidence_denied`,
`test_availability_value_not_ready_denied_despite_list`,
`test_missing_policy_future_and_between_expiry_denied`,
`test_cli_admit_requires_age_bound`,
`test_freshness_expired_by_dispatch_denied_no_launch`).

## Existing behavior (pre-P12-N) vs target

| Check | Today (`admission.py`) | Target (this spec) |
| --- | --- | --- |
| Snapshot age | Only when `max_snapshot_age_seconds` configured; no production caller passes it (D6) | Required policy; missing denies |
| Expiry vs evaluation | Only when both timestamps numeric; missing/non-numeric skipped (D7) | Missing/invalid expiry denies per kind |
| Expiry vs admission | Not checked (evidence fresh at evaluation but expired by admission admits) | Denies `*_expired_by_admission` |
| Future evaluation | Unchecked (negative age passes) | Denies `future_evaluation` |
| Non-finite/boolean timestamps | `isinstance` admits bools (compared as 0/1); NaN comparisons are always false | Invalid; deny |
| Availability value | Never read; only the operator list is checked when supplied (D7) | Must be `ready`; absent entry denies |
| Operator resource list | Overrides nothing, but is the only availability gate when supplied | Additional constraint only; never sufficient |

The pre-implementation characterization tests were updated in
the P12-N change to assert the new denials
(`test_missing_expiry_evidence_denied`,
`test_availability_value_not_ready_denied_despite_list`,
`test_stale_facts_denied`, `test_expired_discovery_facts_denied`,
`test_missing_policy_future_and_between_expiry_denied`,
`test_cli_admit_requires_age_bound`, plus
`test_snapshot_age_exactly_at_bound_admitted` for the strict-`>`
boundary retained).

## Launch-boundary recheck (P12-RM03)

Since P12-RM03 the dispatch freshness check runs twice: an
early gate before workspace creation, and again at the sender
boundary after workspace preparation, using a fresh trusted
reading at each gate. P12-RM03-F separates modes: the service
default is the live UTC clock (never the frozen `execute` caller
timestamp); an injected `trusted_now_fn` is read fresh per gate;
deterministic caller-`now` reuse requires explicit
`synthetic_clock=True` (synthetic operations only), and the CLI
`--now` override likewise requires `--synthetic`. Invalid or
absent clock readings deny `admission_time_invalid`. External
assumption (unstated by any live synchronization): Allocist
evaluation timestamps and the Factorist trusted clock share
epoch-second semantics; no skew allowance is granted
(`future_evaluation` denies). The persisted
admission bound remains authoritative. A launch-boundary
denial classifies the prepared attempt held with durable
no-launch proof (zero launches, no receipt/dispatcher
crossing, original receipt status preserved as none) and
records the stable freshness reason in `hold_reasons`; the
reservation/intent stay outstanding until an authorized
`never_started` reconciliation (with recorded inspection
attesting zero launches) releases them exactly once. Exact
equality at expiry denies (`<=`); one second before launches.

## Still unverified

Real Allocist/host timestamp semantics beyond the pinned fixture
shapes (units are seconds in the fixture; other producers could
differ), clock synchronization between Allocist evaluation and
Factorist admission hosts, and any justified clock-skew allowance
for `future_evaluation`. The policy source for max age is an
operator decision reserved outside Git; no value is endorsed here.
