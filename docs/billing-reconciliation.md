# One-to-one attempt and billing reconciliation (target specification, D5)

Basis: managing revision `68f9c96a76bade8c80e801945dbbd2cf39bc40bd`
(P12-J merged). This specifies how one attempt's seven records
join one-to-one before any further work, closing divergence D5
from [evidence rules](evidence-rules.md) as a target contract
built on the P12-F/G allowance examples and P12-J identity
verdicts. **No runtime behavior changes here**: the test-only
evaluator in `tests/test_billing_reconciliation.py` exercises
synthetic records only. The readiness assessment remains
**NO-GO**; nothing here authorizes a live trial.

## The seven records and their join keys

| # | Record | Authoritative source (`source`) | Independently verified against | Join keys (fictional in fixtures) |
| --- | --- | --- | --- | --- |
| 1 | Allocist decision | `allocist` | Internal `evaluations.decision_digest` for the admission | `decision_id`, snapshot/decision digests, catalog revision |
| 2 | Factorist admission/reservation | `factorist_admission` | Internal `admissions` row for the attempt | `admission_id`, attempt id, reservation id |
| 3 | Independent external launch evidence | `external_launch` | Admission selector/account; receipt's launch id | Launch id, attempt id, observed selector/account, interval |
| 4 | Delegist receipt + report | `delegist_receipt` | Attempt `report_digest`; launch record id | Receipt/report digests, launch id, tree digest |
| 5 | Independent artifact verdict | `independent_verification` | Latest internal verification `tree_digest` and passed result | Attempt id, artifact digest, result |
| 6 | Contextist record/revision | `contextist` | Internal `context_links.head_revision` | Attempt id, revision, evidence reference |
| 7 | Provider billing line | `provider_billing` | Admission account/model; reservation unit; launch interval inside billing window | Billing id, attempt id, account, model, amount/currency, window, usage scope, reported time |

Every record is additionally bound to the attempt by the
protected `claimed_attempt_id` (must equal the attempt; a matching
caller-supplied attempt ID alone is never sufficient — the source,
digest/identity joins, scope, and timing above must also agree),
by its unique `(kind, record_id)`, and by the recording actor/grant
on the immutable evidence row. Raw bodies stay outside Git.

References that must stay **outside Git** in any real deployment:
real external launch IDs, billing-line IDs, provider account
references, signed decision records, and the operator-kept
attempt↔external mapping itself (evidence-rules D5). Fixtures
here use clearly fictional ids (`attempt:synthetic-001`,
`sha256:synthetic-…`); no real identifier is persisted anywhere
in this repository.

## Reconciliation rules (target)

For one attempt bundle the evaluator returns
`matched` only when **all** hold; otherwise `unresolved` with
deterministic reasons, and unresolved reservations are preserved:

- **Exactly one of each record.** Missing → `missing_record:<kind>`;
  duplicates → `duplicate_record:<kind>`; non-dict records or a
  non-list records container → `malformed_record`.
  Cross-attempt detection spans the whole
  bundle: more than one distinct attempt reference across *all*
  records (or versus the bundle attempt itself) →
  `cross_attempt_reuse`, reported once.
- **References join**: admission→decision, launch→receipt,
  verdict→receipt tree digest, contextist→verdict attempt and
  admission revision (`*_mismatch` reasons per link).
- **Identity agrees**: launch selector/account vs admission;
  billing account vs admission, billing model vs the binding
  model (ID namespace, not the dispatched selector).
- **Verdict passed**: a failed verdict on a completed receipt is
  `verdict_not_passed`, and a non-completed receipt is
  `receipt_not_completed` — a completed receipt is never
  acceptance by itself.
- **Orphan charges stop work**: a billing line whose attempt id
  matches no attempt in the bundle is `orphan_billing`.
- **Window containment**: the billing window must be a
  well-formed `[start, end)` interval containing the launch
  interval (boundaries inclusive); missing/malformed windows or
  launch intervals (including inverted `started_at > ended_at`)
  fail closed (`billing_window_malformed` /
  `launch_interval_invalid`, each reported independently),
  outside is `window_conflict`. A
  billing line reported after the reconciliation time is
  `billing_delayed` (unresolved then, matchable later — delay
  itself is not a violation once reported and joined).
  P12-RM08-F1 boundary semantics (product and reference aligned):
  missing/non-integer `reported_at` is `billing_timing_unknown`;
  reported exactly at launch start is valid, any earlier
  report (e.g. one second before) is `billing_reported_before_launch`. Product evidence records
  also carry protected attribution: `claimed_attempt_id` must
  match the attempt (record-time `cross_attempt_reuse`; at
  evaluation `missing_attribution:<kind>` for absent claims
  including legacy rows, `cross_attempt_record:<kind>` for
  mismatched claims).
- **Counter scopes**: billing usage scope must be exactly
  `whole_attempt` (missing scope does not count);
  partial/final-message scopes are
  `counter_scope_incompatible` (P12-F coverage rules).
- **Measured amounts**: the billing amount must be a measured
  non-negative integer (`billing_amount_invalid` /
  `billing_status_not_measured` otherwise). A measured amount
  of 0 with whole-attempt scope is a real billing record, not a
  missing one.

Unresolved (any reason) ⇒ `block_work: true` (the evaluator
returns the flag): subsequent reservations stay blocked and
outstanding reservations are **preserved** exactly as-is. An
already-settled reservation on an unresolved join is itself
flagged (`settled_reservation_unresolved`) rather than silently
dropped. Replaying the identical evidence bundle returns
the identical result: reconciliation is a pure join — it never double-settles,
never authorizes a retry, and never turns a receipt into acceptance.

## Coverage of D1–D7 (offline examples)

| Divergence | Target specification | Offline reference exercised in | Product today |
| --- | --- | --- | --- |
| D1 approved account optional | Route identity checks | [`test_route_identity.py`](../tests/test_route_identity.py) | Enforced in admission since P12-M (mandatory approved account) |
| D2 binding↔resource consistency | Route identity checks | [`test_route_identity.py`](../tests/test_route_identity.py) | Enforced in admission since P12-M (provider/model/selector/account vs resource) |
| D3 adapter/profile vs discovery | Route identity checks | [`test_route_identity.py`](../tests/test_route_identity.py) | Enforced in admission since P12-M (profile/adapter vs discovery) |
| D4 report presence ≠ identity | Model identity verdicts | [`test_model_identity_verdict.py`](../tests/test_model_identity_verdict.py) | Enforced in execution since P12-Q (verdict holds) |
| D5 no external launch/billing keys | **This specification** | [`test_billing_reconciliation.py`](../tests/test_billing_reconciliation.py) | Enforced since P12-R (scoped evidence + matched-join settlement) |
| D6 snapshot-age bound unset | Evidence freshness | [`test_evidence_freshness.py`](../tests/test_evidence_freshness.py) | Enforced since P12-N (required configured bound) |
| D7 freshness/availability optional | Evidence freshness | [`test_evidence_freshness.py`](../tests/test_evidence_freshness.py) | Enforced since P12-N (per-kind expiry/ready checks) |

Rows D1–D4 and D6–D7 are now product-enforced (P12-M/N/Q);
D5 remains target/characterization only. None
of them is live-provider enforcement today, and the consolidated readiness
assessment ([readiness assessment](readiness-assessment.md))
remains **NO-GO** with #39 open and blocked.

## Product implementation (P12-R)

Scoped evidence references for all seven kinds are recorded in
`reconciliation_evidence` under the `record_observation` grant;
raw bodies/prompts/logs/credentials are rejected by key scan and
never stored. The evaluator joins evidence with internal
admission/attempt/verification/context rows (digests,
identities, windows, scopes), persists every result with its
reasons in `reconciliation_results`, and only a matched join
settles the allowance reservation — exactly once, for the
measured billing amount, credited to the reservation's policy
window. Unresolved joins preserve reservations and block;
replaying a matched reconciliation returns the settled outcome
without double-counting. Ordering is non-circular: independent
verification and Contextist evidence may be collected while
held, reconciliation joins them, and final acceptance remains
the last separate step.

## Independent provenance (P12-AC08)

Each evidence record must carry the authoritative attesting
`source` for its kind (table above; enforced from
`store._EVIDENCE_SOURCES`). Missing source (including legacy
rows migrated with a NULL `source` column) is
`missing_source:<kind>` and a different source is
`evidence_source_mismatch:<kind>`; both leave the join unresolved
and the reservation outstanding. Before AC08 the `source` key was
not stored and a join could settle on attempt-ID/digest fields
alone; that path is closed. An audited correction re-attests a
record: the effective source is the correction's source, so a
correction supplying provenance must itself come from the kind's
authoritative source. Evidence collection remains available
while held (including before verification exists); unresolved
joins keep their reasons durably and settle nothing.

## Independent source contents (P12-TB08)

The two externally sourced kinds (`external_launch`,
`billing_line`) are additionally verified against an
independently captured host-resolver row: at record time the store
resolves the record through the host-supplied read-only resolver
(default unavailable) and durably captures the resolved fact in
`resolved_facts` when the resolver returns one (collection itself
never blocks — unresolved records are still stored). At evaluation
the effective record's decision-bearing fields (launch:
selector/account/interval; billing: amount/currency/unit/account/
model/status/usage scope/window/reported time) must exactly match
a captured fact for the same attempt and source authority: no
capture is `external_source_unresolved:<kind>`, a field
disagreement is `external_source_mismatch:<kind>`; both stay
unresolved, preserve the reservation, and settle nothing. Source
text plus claimed IDs alone therefore never match: with the same
frozen billing row, only the supported amount matches (amounts 1
and 7 in isolated databases), and with no independent row neither
matches. Audited corrections supersede the original row and are
bound by their registered-source proof (see TB09); the stale
original capture is never used to settle a corrected record.
Internal kinds continue to verify digest-for-digest against
authoritative internal state (evaluations, admissions, attempt
report, latest verification, context links).

## Existing behavior vs target

| Aspect | Today | Target (this spec) |
| --- | --- | --- |
| External launch/billing keys | Not in schema; operator-kept mapping | Joined per attempt by the seven checks above |
| Receipt completion | Execution status; acceptance separate | Retained; verdict record required for a match |
| Unmatched items | Held attempts block the slot | Unresolved joins preserve reservations and block work |
| Replay | Duplicate submissions rejected by admission/execution | Reconciliation replay is idempotent, settles nothing twice |

## Audited corrections (P12-RM08-F2; proof contract P12-AC09)

Immutable evidence rows are never overwritten. A correction is an
append-only record referencing the original `evidence_id`, its
chain `expected_version` (original is version 1), the attempt, an
auditable reason, and an independently registered attesting
source: `registered_source` (a `sources`-registry `source_id`)
with its current `registered_source_revision` and
`registered_source_digest`, verified at record time against the
registry (observation authority, product/work scope applicable to
the attempt, effective at correction time) and re-verified at
evaluation against the pinned revision. The correction must also
supply `original_digest`, the canonical SHA-256 of the original
evidence row (attempt/kind/record identity plus every evidence
field, JSON with sorted keys). Arbitrary source text is not
proof: unregistered, stale-revision, wrong-digest, or
wrong-authority corrections are denied
(`correction_proof_invalid`) at record time, and a chain whose
latest correction lacks a verifiable proof is unresolved
(`correction_proof_invalid:<kind>`) at evaluation — it can never
become matched or settle. Only supplied field overrides change
(missing time/attribution are never inferred — the correction
must supply them); the optional evidence `source` override is the
kind token snapshot (`evidence_source`), distinct from the
registered attesting source. Evaluation uses the effective set:
originals minus superseded rows plus the latest correction per
chain (exactly one effective record per chain). Corrections
against an already-settled reservation surface as
`settled_correction_pending_disposition` (unresolved) for explicit
disposition by the settlement-recovery work (P12-RM09); a
correction itself never launches, accepts, reopens authority, or
posts a second charge. Pre-AC09 corrections without registered
proof fail closed at evaluation until superseded by a proven
correction.

**P12-TB09 (#176) replacement-row binding:** for externally sourced
kinds the corrected effective fields must additionally match an
independently captured replacement row (host resolver, captured at
correction record time into `resolved_facts` alongside the
registered-source proof). The registered document digest alone is
never sufficient for a corrected amount: with identical original
and source digests in fresh stores, a replacement row supporting
amount 1 accepts a correction to 1 and rejects a correction to 7
(`external_source_mismatch:billing_line`), as it does changed
time/unit/model corrections; with no replacement row the corrected
record stays `external_source_unresolved:<kind>`. Legacy
corrections without registered proof, and corrections whose
replacement row is absent, fail closed at evaluation and before
settlement; post-settlement corrections surface as
`settled_correction_pending_disposition` with the original settled
amount preserved (no second charge, no implicit acceptance).
History remains append-only across restart and stale replay.

## Observed-consumption settlement (P12-RM09)

Failed or held work can still carry trustworthy measured billing
evidence. With explicit authorized disposition
(`reconcile_billing_evidence(..., settle_observed=True)` or CLI
`--settle-observed`), a join whose only remaining reasons are
outcome/verdict reasons (`receipt_not_completed`,
`verdict_not_passed`, `verdict_unbacked`,
`missing_record:artifact_verdict`,
`missing_record:receipt_report`) settles the effective measured
amount exactly once as `observed_settled` — financial accounting
only: work stays blocked (`block_work`), acceptance remains a
separate step, and no retry is authorized. Every identity, scope,
timing, attribution, digest, and window reason still blocks.
Settlement is recoverable across write boundaries (P12-AC10).
The persistent write boundaries of `reconcile_billing_evidence`
on a settlement path are exactly two transactions: (1) the allowance settle ledger
update and (2) result publication into `reconciliation_results`;
the evidence join itself is a pure read. Interruption before
either commit rolls that transaction back (reservation stays
outstanding for (1), no result row for (2)) and a reopen + retry
re-derives the outcome; interruption after the settle commit but
before result publication recovers by persisting the missing
matched/observed result exactly once (an observed-only recovery
retry must re-supply the authorized `settle_observed=True`
disposition, otherwise it records `unresolved` while the
reservation stays settled); interruption after result
publication replays the stored outcome. Every interleaving
settles at most once with exact per-window balances, stable
outcome, and zero new sends, for matched and observed-only paths
alike (`tests/test_product_settlement_recovery.py`, which also
mechanically maps every #66 reference case to a named
CI-discovered product test).

**P12-TB10 (#177) effective-version binding:** the disposition is
bound to the verified effective evidence version captured
immediately before evaluation (digest over effective evidence,
correction chain, latest verification, context revision, and
attempt report/state). The settle transaction revalidates that
fingerprint inside its own `BEGIN IMMEDIATE` before posting; a
correction or evidence change that committed after capture either
is reflected in the evaluation itself (and then held at settle by
fingerprint mismatch) or lands after evaluation and is caught by
the same revalidation — `effective_version_drift`, unresolved
persisted, reservation preserved, no posting — instead of settling
a stale disposition.
Named fault points enumerate the reachable boundaries for matched,
observed-only, and unresolved paths — `after_evidence_selection`
(selection/disposition), the settle transaction `before_commit`,
`after_settle_commit`, the result transaction `before_commit`, and
`after_result_publication` — each followed by reopen + same-command
retry proving at most one posting, exact balances, stable reasons,
and no implicit release (`tests/test_product_tb10_settlement_boundaries.py`;
race vector TB-V09 current). Observed-only settlement remains
financial accounting only: work stays blocked and acceptance/retry
stay separate.

## What offline exercise cannot establish

Real provider launch/billing record shapes, id stability,
reporting delays, window definitions, and account/model naming —
all require separately authorized external evidence. The join
logic here is proven only against the synthetic bundle shapes.
