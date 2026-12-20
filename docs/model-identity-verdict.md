# Post-execution model identity verdicts (target specification, D4)

Basis: managing revision `0a875d67d7dfd8693c964ca496c838c53f97abdd`
(P12-I merged); implemented in product execution by P12-Q.
This defines when an execution report can support a
model-identity verdict, closing divergence D4 from
[evidence rules](evidence-rules.md), against the pinned
Delegist report contract (`docs/worker-usage.md` at
`fafc9aab…`) and the shapes exercised in
`tests/test_product_execution.py`. The product evaluator is
`factorist.identity`; `tests/test_model_identity_verdict.py`
exercises it over the synthetic #65 cases. A completed receipt,
or a merely present report, never implies independent acceptance.

## RM07 route-policy tightening (implemented)

Trusted route policy (the approved plan's route authority) is the
source of mandatory observation requirements. Selector proof is
always mandatory. Provider/account observations are mandatory
only when a permitted binding constrains that field (P12-RM02-F
narrowing of the earlier any-bindings rule). `account` is not a
permitted-binding field, so account observations are never
binding-required; account is enforced via `approved_account`
at admission/dispatch instead. provider is binding-required
only when constrained.

The pinned Delegist adapter does not emit provider/account
observations (known adapter gap, synthetic/offline only). For a
route whose trusted policy requires them, execution classifies
the prepared attempt held with `identity_proof_unsupported`
before sender invocation (prepared workspace/attempt exist; no
sender call, no uncertain charge, and the held attempt remains
reconcilable via verified `never_started`). Missing required observations are
reported as `*_observation_missing` or
`*_observation_unsupported_by_adapter` (insufficient evidence),
never inferred from admission claims and never treated as
confirmed identity. Confirmed mismatches remain
`identity_violation`.

## Identity sources

| Identity element | Source | Compared against |
| --- | --- | --- |
| Requested selector | Admission binding `selector` (dispatched as `--model`) | — (the reference value) |
| Selected-before | Report `model_selection.selected_before` | Requested selector |
| Selected-after | Report `model_selection.selected_after` | Requested selector |
| Effective identity | Report `model_selection.effective` | Requested selector |
| Mismatch flag | Report `model_selection.first_effective_mismatch` | Positive proof of a mismatch somewhere in selection |
| Compliance | Report `model_selection.compliance` | Must not be `violation` |
| Usage requested model | Report `worker_usage.requested_model` | Requested selector |
| Provider observation | Report-side provider identity when present; today only admission-recorded | Admission `provider` |
| Account observation | Report-side account identity when present; today only admission-recorded | Admission `account` |

Before P12-Q only `requested`, `selected_after`, the compliance
value, the mismatch flag, and `worker_usage.requested_model`
were compared; `selected_before` and `effective` were recorded
but never compared, and a report without `model_selection`
completed. P12-Q compares `selected_before` too and holds
insufficient proof (see the pinned-contract addendum below for
`effective` and provider/account observation semantics).

## Identifier namespaces

Every compared identifier carries a namespace (in the synthetic
fixtures: `selector` vs `model_id` vs provider-native forms).
Bare strings take the field's native namespace (`selector` for
model-selection fields, `provider`/`account` for observations);
dicts carry an explicit namespace defaulting to the field's.
String equality across **different namespaces proves nothing**:
the same characters in two namespaces can denote different
models, and different strings can denote the same model. Such
comparisons are insufficient evidence (`incompatible_namespace`),
never a confirmed mismatch. Only same-namespace comparisons can
produce `identity_violation`.

## Verdict taxonomy (target)

The evaluator collects violations and missing proof independently
and returns the winning bucket's reasons (violation outranks
missing proof):

- **`identity_violation`** — at least one confirmed mismatch:
  any present selector-namespace identity (`requested`,
  `selected_before`, `selected_after`, a selector-namespace
  `effective`, `worker_usage.requested_model`) differs from the
  requested selector; `compliance == "violation"`;
  `first_effective_mismatch` is true (or the non-empty string
  form used by product test hosts; other non-boolean forms are
  malformed — absent/`None`/`False` count as no flag); or a present
  provider/account observation differs from admission
  (`provider_mismatch` / `account_mismatch`).
- **`insufficient_evidence`** — no confirmed mismatch, but proof
  is incomplete: report missing/unparseable
  (`report_missing`/`malformed_report`), receipt/report status
  contradiction (`contradictory_report`), any required identity
  field missing (`requested`, `selected_before`, or
  `selected_after` absent — an absent `model_selection` object
  is all of these), a present field in an incompatible namespace
  (`incompatible_namespace`), a differing bare native
  `effective` label with no policy adjudication
  (`effective_unverified`), or a present-but-unparseable
  provider/account observation. Absent `effective` and absent
  provider/account observations are advisory/unavailable under
  the pinned addendum below, not insufficiency.
- **`identity_confirmed`** — report present and consistent;
  `requested`, `selected_before`, and `selected_after` present,
  same-namespace, and equal to the requested selector; a
  selector-namespace `effective`, when present, equal;
  compliance not violated; no mismatch flag; usage requested
  model absent or matching; provider/account observations,
  when present, matching admission.

Precedence: `identity_violation` > `insufficient_evidence` >
`identity_confirmed` (a confirmed mismatch outranks gaps).

**Pinned-contract addendum (P12-Q, Delegist `worker-usage.md` at
`fafc9aab…`):** `effective` is a Claude-only native assistant
label whose exact-ID adjudication Delegist already records via
`compliance`/`first_effective_mismatch` (`strict_enforcement`
false; compliance normally `unverified`); a differing bare
label alone therefore classifies `effective_unverified`
(insufficient), not a violation, and absent `effective` is
advisory-absent. Provider/account observations do not exist in
pinned reports: they are evaluated when present and are
otherwise unavailable evidence (never manufactured, and their
absence alone does not block confirmation). The product
evaluator in `factorist.identity` implements this addendum;
the P12-J synthetic cases were updated to match. A
report carrying no status field cannot contradict the receipt
(only present-and-differing statuses contradict); identity fields
are still judged independently.
**Both** non-confirmed verdicts block progress in the target
contract: the attempt is held, publication/acceptance cannot
proceed, and no retry is implied. Missing proof is not a
violation, and a violation is not "insufficient data" — operators
act differently on the two, but neither proceeds.

## Fixtures

`tests/test_model_identity_verdict.py` carries synthetic cases:
complete matching evidence; report without model selection;
advisory-absent effective identity; conflicting
selected-before/after; a differing bare effective label with
the mismatch flag clear (`effective_unverified`); mismatch
flag set despite a matching effective string;
requested/selected-after/compliance/usage/provider/account
mismatches; incompatible namespaces; contradictory
receipt/report status; malformed report; and missing report.
Each asserts the exact verdict and reason list.

## Prior behavior vs implemented (P12-Q)

| Aspect | Before P12-Q | Implemented |
| --- | --- | --- |
| Report present, no `model_selection` | Completed, identity `present` (D4) | `insufficient_evidence`, held |
| `selected_before` mismatch | Never compared; completed | `identity_violation`, held |
| `effective` mismatch, flag clear | Not compared; completed | Unverified native label → `insufficient_evidence`, held |
| Mismatch flag set | Violation (held) | Retained as violation proof |
| Requested / selected-after / compliance / usage mismatch | Violation (held) | Retained |
| Report absent | `missing_identity_evidence` hold | Retained as `insufficient_evidence` |
| Provider/account observation | Admission values only; report side unchecked | Evaluated when present; absent = unavailable, never manufactured |
| Completed receipt | Execution status only; acceptance separate | Retained; never identity proof, and insufficient/violation holds now refuse acceptance in the store guard too |

The former characterization tests were updated in P12-Q to
assert the held outcomes
(`test_report_without_model_selection_held_insufficient`,
`test_selected_before_mismatch_held_violation`,
`test_model_substitution_held`,
`test_effective_model_mismatch_held`,
`test_missing_identity_evidence_held`,
`test_insufficient_identity_blocks_acceptance_after_reconcile`).

## What an offline result cannot establish

Whether real Delegist reports at the pinned revision always
carry `selected_before`/`effective`/provider/account fields with
the meanings assumed from Factorist's handling code; whether
provider/account observations exist report-side at all; and any
live model identity. Synthetic verdicts prove only the target
logic, not production detection.

## AC07 regression matrix

`tests/test_product_observation_policy_matrix.py` provides the
table-driven offline matrix across creation (`create_plan`),
amendment, replay/conflict, admission, and execution. Invalid
bindings (empty bindings/account/binding, unknown or non-string
fields) are rejected at the earliest creation/amendment
boundary, so downstream cells are unreachable. Omitting route
authority on amendment inherits the prior authority (asserted
via the stored plan), while a plan created without authority is
denied at admission (`route_authority_missing`). Partial and
complete provider-constraining bindings hold before launch under
the pinned adapter (`identity_proof_unsupported`). The evaluator
table covers unavailable pinned observations, supported
synthetic observations, attempted override (ignored), incompatible
namespace, missing proof, and confirmed substitution with exact
verdict/reason lists and unmutated report evidence. Execution
holds preserve provenance: pre-launch holds record no
receipt/report, post-execution insufficient-proof holds retain
the completed receipt and report digests, and a held attempt
remains held across a restarted service until explicit
never-started reconciliation — no unauthorized launch and no
automatic acceptance.
