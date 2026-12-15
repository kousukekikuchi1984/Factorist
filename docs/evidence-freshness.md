# Admission freshness and availability boundaries (target specification, D6–D7)

Basis: managing revision `bcf6d8f2d26a74dec392f7eab60f99335b800c0dc`
(P12-H merged). This specifies the time and readiness checks that
must hold **in addition to** identity checks
([route identity checks](route-identity-checks.md)) before
admission, against today's `src/factorist/admission.py`.
**No runtime behavior changes here**: the test-only reference
evaluator in `tests/test_evidence_freshness.py` implements the
target on synthetic cases only.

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
fixed synthetic clock per case (integer epoch seconds); real
deployments must use a single monotonic wall-clock source for
admission time and treat Allocist timestamps as untrusted input.

## Freshness policy

- Maximum snapshot age `max_age` (seconds) is **operator
  Factorist policy**, not an Allocist contract value. No real
  policy value is specified or endorsed here.
- Target: the policy is **required**. Missing, non-integer,
  boolean, non-finite, or negative configuration denies
  `freshness_policy_missing` (fail closed). Today the CLI does
  not configure it and the check is disabled (D6).
- Age is `admission_time − evaluation_time`. Deny
  `stale_snapshot` iff `age > max_age`: exactly at the bound
  (`age == max_age`) is admissible, matching today's strict
  `>` comparison. Just below, at, and just above are all tested.

## Deterministic rejection reasons (target)

All applicable reasons are reported in this order; the primary
reason is the first. Missing authorities suppress dependent
comparisons (an invalid evaluation time suppresses age/expiry
comparisons that need it).

1. `freshness_policy_missing` — max-age policy absent/invalid.
2. `evaluation_time_invalid` — evaluation time missing,
   non-numeric, boolean, non-finite, or negative.
3. `future_evaluation` — evaluation time > admission time.
   (Today unchecked: negative age silently passes.)
4. `stale_snapshot` — age > max_age.
5. `availability_evidence_missing` — availability entry absent
   or malformed.
6. `availability_expiry_missing` — availability `expires_at`
   missing/invalid/non-finite.
7. `availability_stale` — availability `expires_at <= evaluation_time`
   (equality means expired).
8. `availability_expired_by_admission` — evaluation <
   availability `expires_at` <= admission time.
9. `availability_unavailable` — availability `value` is not
   `ready`.
10. `discovery_evidence_missing` — discovery entry absent or
    malformed.
11. `discovery_expiry_missing` — discovery `expires_at`
    missing/invalid/non-finite.
12. `discovery_stale` — discovery `expires_at <= evaluation_time`.
13. `discovery_expired_by_admission` — evaluation <
    discovery `expires_at` <= admission time.
14. `resource_unavailable` — an operator-supplied resource list
    exists and does not contain the resource. This is an
    additional constraint only (see below), never readiness
    evidence.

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
| expires_at == admission_time | Expired by admission (`<=`) |
| evaluation_time == admission_time | Not future; age 0 |
| evaluation_time > admission_time | `future_evaluation` |

## Existing behavior vs target

| Check | Today (`admission.py`) | Target (this spec) |
| --- | --- | --- |
| Snapshot age | Only when `max_snapshot_age_seconds` configured; CLI never passes it (D6) | Required policy; missing denies |
| Expiry vs evaluation | Only when both timestamps numeric; missing/non-numeric skipped (D7) | Missing/invalid expiry denies per kind |
| Expiry vs admission | Not checked (evidence fresh at evaluation but expired by admission admits) | Denies `*_expired_by_admission` |
| Future evaluation | Unchecked (negative age passes) | Denies `future_evaluation` |
| Non-finite/boolean timestamps | `isinstance` admit bools; inf/nan comparisons pass | Invalid; deny |
| Availability value | Never read unless operator list supplied (D7) | Must be `ready`; absent entry denies |
| Operator resource list | Overrides nothing, but is the only availability gate when supplied | Additional constraint only; never sufficient |

Existing characterization tests remain evidence of today's gaps:
`test_missing_expiry_evidence_admitted_characterization`,
`test_availability_value_ignored_characterization`, and
`test_stale_snapshot_denied_when_configured` (plus
`test_snapshot_age_exactly_at_bound_admitted` for the strict-`>`
boundary the target retains). They pin current behavior and must
be updated in the same change that ever implements this target.

## Still unverified

Real Allocist/host timestamp semantics beyond the pinned fixture
shapes (units are seconds in the fixture; other producers could
differ), clock synchronization between Allocist evaluation and
Factorist admission hosts, and any justified clock-skew allowance
for `future_evaluation`. The policy source for max age is an
operator decision reserved outside Git; no value is endorsed here.
