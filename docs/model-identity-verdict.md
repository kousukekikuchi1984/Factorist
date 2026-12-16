# Post-execution model identity verdicts (target specification, D4)

Basis: managing revision `0a875d67d7dfd8693c964ca496c838c53f97abdd`
(P12-I merged). This defines when an execution report can support
a model-identity verdict, closing divergence D4 from
[evidence rules](evidence-rules.md) as a target contract against
`src/factorist/execution.py` today and the pinned Delegist report
shapes exercised in `tests/test_product_execution.py`. **No
runtime behavior changes here**: the test-only evaluator in
`tests/test_model_identity_verdict.py` implements the target on
synthetic reports only. A completed receipt, or a merely present
report, never implies independent acceptance under this contract
or today's code.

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

Today only `requested`, `selected_after`, the compliance value,
the mismatch flag, and `worker_usage.requested_model` are
compared; `selected_before` and `effective` are recorded but
never compared, and a report without `model_selection` completes
(D4 characterization tests pin this).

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
  any present same-namespace identity (`requested`,
  `selected_before`, `selected_after`, `effective`,
  `worker_usage.requested_model`) differs from the requested
  selector; `compliance == "violation"`;
  `first_effective_mismatch` is true (or the non-empty string
  form used by product test hosts; other non-boolean forms are
  malformed — absent/`None`/`False` count as no flag); or a present
  provider/account observation differs from admission
  (`provider_mismatch` / `account_mismatch`).
- **`insufficient_evidence`** — no confirmed mismatch, but proof
  is incomplete: report missing/unparseable
  (`report_missing`/`malformed_report`), receipt/report status
  contradiction (`contradictory_report`), any required identity
  field missing (`requested`, `selected_before`,
  `selected_after`, or `effective` absent — an absent
  `model_selection` object is all of these), a present field in
  an incompatible namespace
  (`incompatible_namespace`), or a missing provider/account
  observation (`provider_observation_missing` /
  `account_observation_missing`).
- **`identity_confirmed`** — report present and consistent;
  `requested`, `selected_before`, `selected_after`, and
  `effective` all present, same-namespace, and equal to the
  requested selector; compliance not violated; no mismatch flag;
  usage requested model absent or matching; provider/account
  observations present and matching admission.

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
missing effective identity; conflicting selected-before/after;
effective substitution with the mismatch flag clear (today's
flag-only check would pass it); mismatch flag set despite a
matching effective string; requested/selected-after/compliance/
usage/provider/account mismatches; incompatible namespaces;
contradictory receipt/report status; malformed report; and
missing report. Each asserts the exact verdict and reason list.

## Existing behavior vs target

| Aspect | Today (`execution.py`) | Target (this spec) |
| --- | --- | --- |
| Report present, no `model_selection` | Completes, identity `present` (D4) | `insufficient_evidence`, held |
| `selected_before` mismatch | Never compared; recorded only as the worker observation's `selected_model` fallback when `selected_after` is absent, otherwise only in the retained report; completes | `identity_violation`, held |
| `effective` mismatch, flag clear | Not compared; completes | `identity_violation`, held |
| Mismatch flag set | Violation (held) | Retained as violation proof |
| Requested / selected-after / compliance / usage mismatch | Violation (held) | Retained |
| Report absent | `missing_identity_evidence` hold | Retained as `insufficient_evidence` |
| Provider/account observation | Admission values only; report side unchecked | Present-and-matching required |
| Completed receipt | Execution status only; acceptance separate | Retained; never identity proof |

Existing characterization tests
(`test_report_without_model_selection_characterization`,
`test_selected_before_mismatch_characterization`,
`test_model_substitution_held`,
`test_effective_model_mismatch_held`,
`test_missing_identity_evidence_held`) remain gap evidence and
must be updated in the same change that ever implements this
target.

## What an offline result cannot establish

Whether real Delegist reports at the pinned revision always
carry `selected_before`/`effective`/provider/account fields with
the meanings assumed from Factorist's handling code; whether
provider/account observations exist report-side at all; and any
live model identity. Synthetic verdicts prove only the target
logic, not production detection.
