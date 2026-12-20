# Provider-neutral entitlement evidence contract (target specification)

Basis: managing revision `b88fe3b4b90d89243f23e450033d4c6e38ce2136`
(P12-E merged). This is a **target specification** for deciding
whether a subscription allowance is measurable at all, before any
route is considered. It changes no runtime behavior: the current
product records `entitlement_consumed` only as `unsupported` from
Delegist worker reports (see [evidence rules](evidence-rules.md)),
and no provider entitlement API is known or probed. Synthetic
fixtures under `tests/fixtures/entitlement-evidence.json` and the
test-only reference classifier in
`tests/test_entitlement_evidence.py` exercise this contract
offline; passing them proves nothing about any real provider.

## Principles

- **Entitlement ≠ charge ≠ tokens.** Charge (currency) and
  entitlement (allowance units) are separate evidence kinds with
  separate units, sources, and windows, never converted into each
  other by the host. Token counts are usage telemetry: they can
  never establish subscription consumption, remaining capacity, or
  overage prevention.
- **No denominator, no capacity.** Remaining capacity exists only
  when the allowance denominator, unit, and window are known and
  consumption is measured over the whole attempt scope.
- **Presence is not proof.** A price label, a final-message usage
  figure, a token count, or an absent billing line cannot
  establish whole-attempt entitlement use.
- **Opaque keys.** Allowance and account references are opaque
  identifiers (digests or provider-opaque tokens) — never embedded
  account numbers, personal data, or credentials in Git.

## Contract fields

One entitlement observation is a record with these fields
(machine-readable shape in the fixture file):

| Field | Meaning | Rules |
| --- | --- | --- |
| `allowance_key` | Opaque allowance identity | Required, non-empty string; no account content |
| `sharing` | `shared` or `independent` | Shared = one allowance consumed by multiple actors/attempts |
| `scope_id` | Opaque scope the allowance covers | Required; consumption outside this scope does not count |
| `unit` | Entitlement unit (e.g. `request`, `token`, `credit`) | Required; must match the observation unit and, for capacity, the denominator unit. Currency units belong to charge evidence, never here |
| `denominator` | Total allowance in `unit` per window, or `null` | Integer ≥ 0 when present; `null` ⇒ no capacity claim is possible |
| `window` | `fixed`, `rolling`, or a non-empty list of such entries (P12-RM04) | Fixed: half-open `[start, end)`, canonical UTC, `end > start`. Rolling: `anchor_at` + positive `duration_seconds`; the active period containing the decision time is derived arithmetically. A list states several simultaneously applicable windows; every listed entry must contain the decision (and observation) instant |
| `observed_at` | When consumption was observed | Canonical UTC timestamp; not after the decision time |
| `expires_at` | When this observation stops being usable evidence | Must be present for fresh evidence; `expires_at <= decided_at` (or missing) makes the observation stale |
| `status` | `measured`, `estimated`, `unavailable`, `unsupported` | Same semantics as the measurement contract: unavailable = expected but absent (null value + reason); unsupported = source cannot supply it (null value + reason); measured zero is a real measurement |
| `value` | **This attempt's own** consumed amount in `unit`, or `null` | Integer ≥ 0 iff measured/estimated; `null` iff unavailable/unsupported. For shared allowances this excludes other actors (see `other_consumption`); a provider window total must be split before use, never subtracted again |
| `coverage` | `whole_attempt` or a partial scope label | Only `whole_attempt` can support attempt-level capacity claims; final-message and prompt-only scopes are partial |
| `source_kind` | Evidence origin | `provider_entitlement` is the only kind that can establish entitlement consumption; `worker_usage`, `final_message`, `token_count`, `price_label`, and `billing_line` cannot (the last is charge evidence) |
| `other_consumption` | Consumption by **everyone else** in the same shared allowance/window/scope, or `null` | Required-known (integer ≥ 0) for shared capacity arithmetic; unknown ⇒ attribution is ambiguous. In the fixture file this observation field sits at case level next to `allowance`/`observation` |
| `enforcement` | Overage-prevention evidence level | `provider_enforced`, `host_reserved` (specified in
[allowance reservation](allowance-reservation.md)), `observation_only`, or `none`. Only the first two can support a `verified_zero`/`measurable_complete` outcome. The enum names the claimed level; real admissibility additionally requires its evidence record — a provider-side limit observation for `provider_enforced`, live reservation records for `host_reserved` — an asserted label alone is not evidence |
| `charge` | Separate charge observation, if any | Recorded alongside, never merged: `{value, currency, status}`; its source and window are recorded with any real charge observation |

## Per-window attribution (P12-AC04)

When a policy has multiple applicable windows, each active window needs
independent trusted attribution: identity, coverage (`whole_attempt`), unit,
usage (`value` and, for shared allowances, `other_consumption`), and cutoff
(`observed_at`, with `expires_at`). Missing/stale/ambiguous attribution denies.

Evidence may provide this as `per_window` observations keyed by window key (or
list entries with `window_key`). A shared aggregate may be used only when it
explicitly proves coverage for each affected window (`covers_all_windows: true`
or `covers_windows` listing every applicable window key) and the same
observation is valid inside each window.

> **P12-TB05 amendment (design, #172):** `docs/trust-boundaries.md` §4
> supersedes this Boolean acceptance for the TB chain: a `covers_all_windows`
> flag alone is insufficient; independently verified per-window
> enumeration/proof is required. Until #172 lands, the product behavior remains
> as described above; the frozen vector TB-V04 marks the expected change.

Single-window legacy evidence remains accepted when its attribution is
self-contained (the existing single-observation shape).

Dispatch rechecks stored per-window coverage/expiry/cutoff before
launch/reconciliation transitions that rely on the reservation.

## Outcome and reason taxonomy

The reference classifier evaluates one case at a synthetic
`decided_at` and returns `(outcome, reasons, remaining_capacity)`.
Reasons are collected independently; the **primary outcome** is
the first applicable reason in this precedence order:

1. `unsupported_source` — status `unsupported`, or the source kind
   cannot establish entitlement use (`token_count`, `price_label`,
   `billing_line`, `final_message` as sole source).
2. `stale_evidence` — `expires_at` missing, or `expires_at <= decided_at`.
3. `incompatible_unit` — observation unit ≠ allowance unit.
4. `missing_denominator` — denominator absent; capacity undefined.
5. `partial_coverage` — coverage is not `whole_attempt`.
6. `unknown_consumption` — status `unavailable`, or a
   measured/estimated status carrying no value.
7. `estimated_consumption` — status `estimated`: an estimate is
   never a verified measurement (in particular an estimated 0 is
   **not** `verified_zero`) and cannot support capacity claims.
8. `ambiguous_sharing` — shared allowance with unknown
   `other_consumption`; consumption cannot be attributed.
9. `unsupported_enforcement` — complete evidence but enforcement
   is `observation_only` or `none`: measurable, yet overage cannot
   be prevented, so the route is not admissible on this evidence.

If no reason applies, the outcome is `verified_zero` when the
**measured** value is exactly 0, else `measurable_complete`.
`verified_zero` has the same evidential strength as any other
complete measurement — it is never conflated with `unknown`.

`remaining_capacity` is derived only for `verified_zero` /
`measurable_complete`:

- independent: `denominator − value`
- shared: `denominator − value − other_consumption`

In every other outcome it is `null`, with the reasons above
carrying the explanation. Negative remaining capacity is reported
as-is (over-consumed), never clamped silently.

## Worked synthetic examples

The fixture file carries machine-readable versions of:

- **Shared allowance, two fictional actors** (`synthetic-actor-a`
  is the measured attempt; `synthetic-actor-b` is the other
  consumer named in the fixture's `actors` list): denominator
  100 requests per fixed monthly window; actor A measured 30
  whole-attempt, B known 20 ⇒ `measurable_complete`, remaining 50.
- **Independent allowance**: denominator 10 000 tokens, measured
  4 000 ⇒ `measurable_complete`, remaining 6 000.
- **Rolling window**: anchor + 30-day duration containing the
  synthetic decision time ⇒ window arithmetic, not a calendar
  assumption.
- One case per failure reason (unsupported source via token count
  and via price label/billing line, stale, missing expiry,
  incompatible unit, missing denominator, partial final-message
  coverage, unknown consumption, estimated consumption, ambiguous
  sharing, observation-only and absent enforcement), plus a
  measured-zero case, an over-consumed case (negative remaining
  capacity reported as-is), and a rolling-window rollover case
  whose decision time falls in the second anchored window.

## Plan-bound policy (P12-RM01, schema v19)

Since P12-RM01 the canonical policy is persisted on the
approved plan revision (`plans.allowance_policy_json` +
`allowance_policy_digest`), covering windows, sharing,
thresholds, units, evidence source, enforcement, fallback
posture, and the monetary currency bound by the plan budget.
Plan approval therefore binds the policy terms themselves:
admission uses the stored policy, a payload restatement must
match its canonical digest exactly (`policy_revision_mismatch`
for edits under the same budget digest), and fresh scoped
evidence for the stored terms is required before routing
(`allowance_evidence_missing`, `unsupported_source` for
self-asserted provenance, `unbounded_fallback` rejected at
plan creation). A plan may instead record an explicit
approved exemption (`allowance_exempt`); supplying a policy
for such a plan denies (`allowance_exempt_conflict`). Legacy
plans with neither are historical only (P12-RM01-F below).

## Product implementation (P12-L)

`src/factorist/entitlement.py` implements this contract as a
product decision: `normalize_allowance_policy` binds a
host-supplied policy to the approved plan budget revision
(`policy_revision_mismatch` otherwise) and distinguishes
`windowed` allowances (fixed half-open or rolling windows) from
`fixed_request_count` policies (a total cap with no window).
`evaluate_entitlement` applies the taxonomy above to one
host-supplied evidence observation, with several product-side
extensions ranked by the module's precedence:
`evidence_policy_mismatch` (claimed allowance disagrees with
the normalized policy), `unbounded_fallback`, and
`evidence_malformed` / `observation_time_invalid` /
`outside_window` for malformed or mistimed evidence. Only
`provider_entitlement` source evidence can establish
consumption (allowlist, not blacklist), and amounts/statuses
are validated before any arithmetic.
`AdmissionService.admit` invokes the evaluator whenever the
approved plan carries a policy (authoritative terms, payload
restatement optional): policy/evidence failures deny admission
before routing with the primary reason, and no reservation is
created. P12-RM01-F closes the legacy class: creation, amendment
resolution, admission and dispatch now require an approved policy
or an explicit approved exemption. Plans with neither (both v19
columns empty) are historical rows only — readable, with
unresolved exposure intact — and deny admission/dispatch with
`allowance_authorization_missing` even when a caller supplies a
payload policy; a fresh authorized revision (amend + approve) is
required for new work. An amend that omits the allowance fields
inherits an authorized base revision's policy/exemption while the
budget digest is unchanged, is rejected under a changed budget,
and must declare terms explicitly when the base is legacy. The budget digest binds the
plan's money cap/currency document, and the policy currency
is checked against the approved plan currency at plan
creation. Note: command payload digests for plan creation now
include the allowance keys on allowance-carrying revisions, so
a pre-upgrade command id for such a revision retried after
upgrade fails closed with `ChangedPayload` instead of
replaying; legacy no-allowance creations/amendments now deny
instead of replaying a granted revision (fail-closed). Remaining capacity is computed by the evaluator
but not yet enforced here — capacity accounting against
reservations arrives with P12-O/P. No provider semantics are
claimed; enforcement levels remain asserted labels until the
P12-G/H reservation and identity work hardens them in the
product.

## Existing behavior vs target behavior

| Aspect | Existing product (today) | This target contract |
| --- | --- | --- |
| `entitlement_consumed` source | `unsupported` from Delegist reports | `provider_entitlement` observations only |
| Charge | `unsupported` from worker reports; billing is external | Separate charge records; never converted to entitlement units |
| Capacity/remaining | Not computed | Derived only under the rules above |
| Overage prevention | Not enforced by Factorist | Requires `provider_enforced` or host reservation evidence (P12-G) |
| Token usage | Recorded as measured tokens | Telemetry only; cannot establish entitlement use |

## What still requires external proof

- Whether any real provider exposes entitlement consumption,
  denominators, windows, or enforcement hooks in any form — and
  their exact semantics (per-account? per-key? per workspace?).
- Whether allowance keys/scopes align across reasoning and coding
  routes, or are independent per route.
- Any provider-side deduplication, caching, or retry semantics
  that affect who is charged for a logical attempt.

Until such evidence exists (separately authorized, outside this
repository's offline scope), every real route's entitlement
evidence is `unsupported_source` by default.
