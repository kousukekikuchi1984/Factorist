# Model, billing-account and usage evidence rules (offline)

The original P12-B snapshot (2026-12-15) used managing revision
`7c26f6fe6a0d08158994993f9aeed0096bc4e70a`. The later controls below
use synthetic fixtures only. No account lookup, real credentials,
live discovery or provider probes are involved. See the [LR plan](p12-live-readiness.md)
and [current live blockers](readiness-assessment.md#live-controls).
Live enforcement remains unverified for every route.

Roles are kept separate throughout: **requested** (what admission
bound and Delegist was told), **selected** (what the report says
was selected), **effective** (what the report says actually ran),
**approved account** (what the operator required before dispatch),
**observed account** (what the binding/report shows). Presence of
a report alone proves none of these identities.

## Mandatory evidence for admitting a route

A route is admissible for a live trial only if *all* of the
following hold at admission time. A route missing any item is
**excluded from the readiness assessment**, even where the current
product would still admit it (see divergences).

1. **Capsule binding complete**: Allocist `Selected` binding carries
   non-empty `resource`, `agent`, `model`, `selector`, `provider`,
   `account`, `profile`.
2. **Catalog match**: the catalog entry for the agent exists with
   `launcher_agent`, `adapter_executable`, `adapter_version`,
   `selector`, and the binding `selector` equals it. The recorded
   `adapter_version`/`profile` are the catalog/binding values.
3. **Exact-selection enforcement evidenced, not merely advertised**:
   the resource document declares `exact_selection: true` **and**
   fresh discovery reports `selection_supported: true` with the
   bound selector in `advertised`. Observation-only routes
   (either flag absent/false) are excluded.
4. **Freshness**: discovery and availability evidence have not
   expired at evaluation time (`expires_at > evaluated_at`), and
   the snapshot age is within the operator's configured bound.
5. **Approved account**: the approved billing account is stored
   in route authority on the approved plan revision (payload
   `required_account` is only a restatement hint) and the binding
   `account` equals it. Provider and account references are
   recorded verbatim into the admission.
6. **Resource identity**: the resource document's `agent` and
   `selector` equal the binding's, the discovery `adapter_version`
   and `profile` equal the catalog/binding values, and the
   resource is available (fresh availability evidence present and
   in-bounds, not merely an operator-supplied list).

## Expected vs observed matrix

"Expected" is the readiness rule above; "Observed" is current
product behavior, each row pinned by an offline test (the report
handling row cites the enforcing code inspections). Divergent
rows are blockers, not passes.

| Case | Expected (readiness) | Observed (product today) | Evidence |
| --- | --- | --- | --- |
| Fully matching synthetic route | Admit, reserve slot | Admit | `test_product_admission` happy path; P05 runner |
| `exact_selection: false` (observation-only) | Exclude | Denied `selection_unenforceable` | `test_unenforceable_selection_denied` |
| `exact_selection` absent | Exclude | Denied `selection_unenforceable` | `test_missing_exact_selection_denied` |
| Discovery `selection_supported: false` | Exclude | Denied `selection_unenforceable` | `test_observation_only_discovery_denied` |
| Discovery `selection_supported` absent | Exclude | Denied `selection_unenforceable` | `test_missing_selection_supported_denied` |
| Expired availability/discovery (`expires_at <= evaluated_at`) | Exclude | Denied `availability_stale`/`discovery_stale` (D7, since P12-N) | `test_stale_facts_denied`, `test_expired_discovery_facts_denied` |
| Expiry evidence missing entirely | Exclude | Denied `availability_expiry_missing` (D7, since P12-N) | `test_missing_expiry_evidence_denied` |
| Availability value says unavailable | Exclude | Denied `availability_unavailable` even when operator-listed (D7, since P12-N) | `test_availability_value_not_ready_denied_despite_list` |
| Snapshot older than configured bound | Exclude | Denied `stale_snapshot` when age > configured bound, `freshness_policy_missing` when unconfigured (D6, since P12-N); age exactly at the bound is admitted (`>` comparison) | `test_stale_snapshot_denied_when_configured`, `test_snapshot_age_exactly_at_bound_admitted` |
| Selector differs from catalog | Exclude | Denied `selector_mismatch` | `test_binding_denials` |
| Selector not advertised | Exclude | Denied `selector_not_advertised` | `test_binding_denials` |
| Binding field missing (e.g. `provider`) | Exclude | Persisted `invalid`/`malformed_decision` | `test_missing_binding_provider_invalid` |
| Binding account ≠ approved account, `required_account` supplied | Exclude | Denied `unapproved_account` (hint restatement, P12-RM02-F) | `test_account_mismatch_denied`, `test_binding_mismatches_denied_account_first` |
| Binding account ≠ approved, `required_account` **omitted** | Exclude | With stored route authority the hint resolves from the plan; without authority denied `route_authority_missing` before routing (P12-RM02-F) | `test_absent_hint_uses_trusted_binding`, `tests/test_product_route_authority.py`, `tests/test_product_route_binding_dispatch.py` |
| Binding provider/account/model/profile ≠ resource document | Exclude | Denied `account_mismatch`/`provider_mismatch`/`model_mismatch`/`profile_mismatch` (D2, since P12-M) | `test_binding_mismatches_denied_account_first`, `test_provider_model_profile_resource_account_mismatches_denied` |
| Resource document selector ≠ binding selector | Exclude | Denied `resource_selector_mismatch` (D2, since P12-M) | `test_resource_selector_mismatch_denied` |
| Discovery adapter version/profile ≠ catalog/binding | Exclude | Denied `profile_mismatch`/`adapter_version_mismatch` (D3, since P12-M) | `test_discovery_adapter_and_profile_mismatch_denied`, `test_provider_model_profile_resource_account_mismatches_denied` (adapter subcases) |
| Report names a different `selected_after` model | Hold; never publish | Held `model_substitution` | `test_model_substitution_held` |
| Report names a different `selected_before` model only | Hold | Held `model_substitution` + `selected_before_mismatch` (D4, since P12-Q) | `test_selected_before_mismatch_held_violation` |
| Report flags first effective-model mismatch | Hold | Held `model_substitution` | `test_effective_model_mismatch_held` |
| Worker usage names a different requested model | Hold | Held `model_substitution` | `test_usage_requested_model_mismatch_held` |
| Report file present but `model_selection` absent | Hold (identity unproven) | Held `missing_identity_evidence` + missing-field reasons (D4, since P12-Q) | `test_report_without_model_selection_held_insufficient` |
| Report absent entirely | Hold | Held `missing_identity_evidence` | `test_missing_identity_evidence_held` |
| Presence of a report, by itself | Proves nothing | Sets `identity_evidence: present` only as "a report was found"; identity comes from the field comparisons above (D4) | `execution.py` report handling |

## Post-execution reconciliation mapping

Every attempt must reconcile 1:1 before anything further is
dispatched. Keys recorded by the product: `attempt_id`,
`admission_id` (intent), request/plan/work IDs, `receipt_digest`,
`report_ref`/`report_digest`, dispatcher/adapter exits, and the
worker observation's route block (`requested_model`,
`selected_model`, `effective_model`, `provider`, `account`,
`usage_completeness`).

| Product record | External counterpart (live step only) | Rule |
| --- | --- | --- |
| `admission_id` + binding (selector/provider/account/profile; note the admission also records `model` from the binding while dispatch uses the **selector**) | Provider-visible model, account, and launch record | Must match exactly; any mismatch is treated like substitution |
| `receipt_digest`, `report_digest` | Delegist receipt/report for the same launch | Exactly one external launch per attempt; unknown outcome stops work |
| `attempt_id` timeline (`created_at`/`finished_at`; `elapsed_ms` is recorded on the worker observation) | Provider usage/billing line timestamps | Line must fall inside the attempt window |
| Worker observation metrics | Provider usage counters | Compare per scope/unit only (below); never merge scopes |

**Historical D5 gap (P12-B, 2026-12-15).** The schema then lacked
external launch and billing-line IDs. Operators had to maintain the
external join by attempt ID outside Git.

**LR01 review (MD21, 2026-12-28).** The [seven-record join](billing-reconciliation.md)
has been implemented since P12-R. RM08 added timing checks and TB08
verified source contents. The [request ledger](mediation-audit.md)
separately verifies start, arrival provenance and settlement with synthetic
sources. A returned request alone cannot establish arrival. Keep the
reservation and artifact decision separate from request settlement.
D5 remains blocked for live use until an independent source establishes
the actual launches, usage, timing and charge, including measured zero.

## Usage-counter rules

From `normalize_worker_usage` / `validate_metrics` (all pinned by
tests):

- **Unknown ≠ zero**: a missing counter is `unavailable` with a
  reason (`not_reported`/`invalid_counter`), never `0`. Measured
  zero is preserved as `measured: 0`. Negative, boolean, or
  fractional token counters are `invalid_counter`, not zero.
- **Cached vs uncached stay separate**: `input_tokens` (fresh),
  `cache_read_tokens`, and `cache_write_tokens` are distinct
  counters; the computed total sums them within one scope only.
- **Reasoning overlap is adapter-relative**: Codex reasoning is a
  subset of output (never added again); OpenCode excludes
  reasoning from output, so the computed total must add it;
  Claude per-model rows live in a separate `:model-rows` scope and
  are never summed with the main-loop total.
- **Unsupported counters stay unsupported**: in a reported usage
  document, `charge`, `entitlement_consumed`, and
  `context_occupancy_tokens` are `unsupported`
  (`not_in_worker_usage`). In the usage-unavailable and
  invalid-metadata branches the token metrics (including context
  occupancy) are `unavailable` instead, while `charge` and
  `entitlement_consumed` remain `unsupported`. Billing counters
  can only come from provider billing evidence, recorded as
  separate observations with their own source.
- **Validation**: `measured`/`estimated` require a finite
  non-negative value (integer for token metrics) and a method for
  estimates; `unavailable`/`unsupported` require a null value and
  a reason. Bad shapes are rejected, not coerced.
- **Entitlement measurability comes first**: token counts, charge
  labels, and billing lines can never establish subscription
  entitlement consumption. The target contract for when an
  allowance is measurable at all (denominator, window, coverage,
  sharing, expiry, overage prevention) is the
  [entitlement evidence contract](entitlement-evidence.md).

## Stop rules

| Trigger | Immediate effect | Evidence |
| --- | --- | --- |
| Hard budget cap reached or alert threshold crossed (owner-set values; still `<pending>` in the P12-A decision record) | No new admission; operator decides at alert, dispatch stops at cap | Admission budget check is plan-digest based (`budget_mismatch` before routing); cap enforcement itself is operator procedure until wired |
| Unmatched charge or external launch (reconciliation § above) | Stop; no retry, no fallback route | Held attempts stay held; publish/accept blocked |
| Ambiguous outcome (`unknown_outcome`, contradictory receipt/report) | Held; reconcile before any new attempt for that work | `test_unknown_receipt_held`, recovery suites |
| Substitution or missing identity evidence | Held; publication blocked | Matrix above |
| Enforcement evidence expires or is withdrawn mid-trial | Route excluded from further admissions | Freshness rows above |

## Divergences for live readiness (D1–D3 closed by P12-M)

- **D1 — Approved account was optional in the payload (closed by
  P12-M, tightened by P12-RM02-F).** Admission originally required
  `required_account` before routing (`approved_account_missing`).
  Since P12-RM02 the account
  may instead be resolved from route authority stored on the
  approved plan revision (`plans.route_authority_json`, schema
  v20), which is authoritative over payload restatements
  (`unapproved_account`). P12-RM02-F closes the legacy path:
  admission denies `route_authority_missing` and dispatch holds
  with zero sends when no protected binding exists, even if all
  caller documents agree; an omitted account hint resolves from
  the trusted binding. Dispatch revalidates grant, binding
  digest, approved account, and constrained binding fields
  (resource/agent/account/provider/selector/profile/adapter
  version as constrained) against the admission.
- **D2 — Binding vs resource document (closed by P12-M).**
  Provider, account, model, profile, and selector are now
  cross-checked against the resource document with
  field-specific denial reasons. The admission still records
  `model` from the binding while dispatch uses the selector;
  both are now checked against their own authorities.
- **D3 — Adapter version/profile consistency (closed by P12-M).**
  Discovery's `adapter_version`/`profile` are now compared with
  the catalog entry and binding.
  The contract closing D1–D3 (authority map, deterministic
  rejection reasons, model-vs-selector distinction, synthetic
  single-field cases) is specified in
  [route identity checks](route-identity-checks.md); implemented
  in admission since P12-M.
- **D4 — Report presence ≠ identity (closed by P12-Q; tightened by P12-RM07).**
  Execution now evaluates requested/selected-before/
  selected-after, compliance/flag adjudication, namespace
  rules, and provider/account observations when present;
  insufficient proof and confirmed substitution both hold
  with the original receipt status preserved. RM07 derives
  mandatory observations from trusted route policy (route
  authority): provider/account become required when bound by
  policy, missing required observations are insufficient
  (never inferred from admission), and routes whose required
  observations are unsupported by the pinned adapter are
  rejected before launch (`identity_proof_unsupported`).
  Pinned adapter gap: Delegist report carries no provider/
  account observation fields. See
  [model identity verdicts](model-identity-verdict.md).
- **D5 — No external launch/billing keys in the schema (closed
  by P12-R; tightened by P12-RM08; source contents verified by
  P12-TB08).** Reconciliation to provider
  records was procedural (operator-kept mapping outside Git). The
  one-to-one join across all seven records — join keys, orphan/
  duplicate/window/scope/delay handling, reservation preservation,
  and the consolidated D1–D7 coverage table — is specified in
  [billing reconciliation](billing-reconciliation.md); implemented
  since P12-R. RM08 adds causal timing: billing reported_at must be
  known and must not precede launch start (`billing_timing_unknown`,
  `billing_reported_before_launch`); future/evaluated-at ordering
  remains unresolved (`billing_delayed`). P12-RM08-F1 adds protected
  attribution (`claimed_attempt_id` per record; missing claims
  including legacy rows fail closed) and aligns the reference
  evaluator/spec boundary semantics with the product.
- **D6 — Snapshot-age bound was opt-in and unset by the CLI (closed by P12-N; clock tightened by P12-RM03-F).** The launch decision uses a fresh trusted reading (live UTC default); caller-`now` reuse and CLI `--now` are synthetic-only modes.
  Admission now requires a configured finite bound
  (`freshness_policy_missing` otherwise, CLI flag
  `--max-snapshot-age-seconds`), judged strictly `>` as before.
- **D7 — Freshness/availability evidence was optional (closed by P12-N).**
  Missing/non-numeric expiry or evaluation timestamps now deny
  per kind, availability must be `ready`, and expiry is judged
  at admission (and again before dispatch) — an operator list
  never substitutes. The contract for D6–D7 (clocks, policy
  source, exact boundaries, per-kind reasons) is specified in
  [evidence freshness](evidence-freshness.md); implemented in
  admission/execution since P12-N.

## Offline validation procedure

1. `python3 -m unittest tests.test_product_admission tests.test_product_execution tests.test_product_measurements`
   — the matrix rows above.
2. `python3 tests/run_product_p05.py` — real Allocist routing and
   admission against the same fixture family.
3. `grep -n "selection_unenforceable\|account_mismatch\|stale_" src/factorist/admission.py`
   and `grep -n "model_substitution\|missing_identity_evidence" src/factorist/execution.py`
   — the enforcing checks, by line.
4. `./scripts/check.sh` — full offline suite.
