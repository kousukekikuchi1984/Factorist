# P12-TB15 evidence audit (offline / NO-GO)

This document records the TB15 offline evidence audit for #196.
Scope: tests/test helpers/audit fixtures/documentation only. No live trial was run.
#39 remains OPEN / BLOCKED / NO-GO. D1-D7 remain blocked for live use.

## Design

- `tests/fixtures/p12_audit_index.json` is schema v3. Each of the 121
  positions carries facet-level `evidence` items. Every item records
  `facet_id`, `test_id`, `subclaim`, `expected_observation`,
  `assertion_refs`, `coverage`, `residual_limit`, `observed_result`
  and a structured `execution` claim.
- `tests/fixtures/p12_tb15_expected_evidence.json` is the independent
  expectation fixture. It was authored from the original source
  criteria in `tests/fixtures/p12_tb14_source_criteria.json` and the
  actual assertions in the mapped tests: required facets per
  position, the test methods allowed for each facet, the assertion
  anchors that must occur in that test class, the expected
  observation, coverage and residual limit. The five priority
  positions are split into `proved_offline` facets; the other 116
  positions carry one `partial_offline` facet each.
- `tb_audit.validate_tb15_evidence` is the single validation entry
  point used for the committed index (by the TB15 schema test and by
  the TB15 bad-evidence mutation tests). It checks facet coverage
  and order, discoverability, facet-to-test allowance, exact
  subclaim/expected/coverage/residual equality with the expected
  fixture, **complete** `assertion_refs` identity (normalized,
  non-empty, no duplicates, no missing required anchors, no
  unexpected additions/substitutions, and order equal to the
  independent fixture anchors) plus anchor presence in the mapped
  test class source, the strict passed shape of the execution claim,
  and that `observed_result` is exactly the deterministic formatter
  output derived from the validated structured execution fields,
  facet identity, method, coverage and complete assertion refs.
  The same test method may be reused across positions, and across
  distinct facets of one position, but never for an unrelated facet.
  `observed_result` is display text only; it is never a substitute
  for execution.
- `TB15ExecutionReconciliationTest` strictly runs every unique
  mapped test method once (grouped by class so class fixtures run
  once) and fails on any failure, error, skip, expected failure,
  unexpected success or missing run. Textual claims are never
  counted as execution; the recorded `execution`/`observed_result`
  fields are reconciled against those real runs. Mapped evidence
  may not point back into the TB15 audit module (no recursive
  discovery).

## Exact offline commands

```sh
python3 -B -m unittest tests.test_product_tb15_evidence
python3 -B -m unittest tests.test_product_tb11_audit tests.test_product_tb12_audit tests.test_product_tb13_audit tests.test_product_tb14_reconciliation tests.test_trust_boundary_vectors tests.test_product_negative_traces_ac12 tests.test_product_full_lifecycle_ac11 tests.test_product_handoff_scoped_evidence
python3 -B -m unittest discover -s tests
./scripts/check.sh
git diff --check
```

In-memory diagnostic (reproduces the checkpoint defects and fixes):
load the index, deepcopy it, then for `AC06-3` (a) drop the last
(warning-only) evidence item, (b) replace its `test_id` with the
discoverable MCP discovery test, (c) set its `observed_result` to
`FAIL`, (d) keep only the first assertion ref and regenerate
`observed_result` consistently for that reduced list (AST-TB-06),
(e) keep refs/execution but replace the success clause in
`observed_result` with a contradictory FAILED/0-runs/skipped claim
(AST-TB-07), patching `load_index` and running
`TB15EvidenceSchemaTest` each time. At checkpoint `600c861` the
baseline passed and (a)-(c) were rejected but (d)-(e) were
accepted. After this fix the baseline passes and (a)-(e) are all
rejected by `validate_tb15_evidence` (facet coverage, facet
allowance/assertion source, deterministic observed-result format,
missing required assertion anchors, and deterministic
observed-result format respectively). The same mutations are
permanent regression tests in `TB15BadEvidenceTest`, plus
duplicate/extra/non-priority anchor mutations and
bad-count/skip/error/xfail/inconsistent structured execution
mutations.

Repository-local regression command (the same validator path used by CI):

```sh
python3 -B -m unittest tests.test_product_tb15_evidence
```

## Totals (this head)

- Positions: 121 (40 original + 45 remediation + 36 AC)
- Facets / evidence links: 138
- Unique test methods referenced: 77 (strictly executed once each in
  the execution reconciliation)
- Coverage: 22 `proved_offline` facets (the five priority positions)
  and 116 `partial_offline` facets (one per remaining position)
- Position breakdown: 5 proved_offline, 116 partial_offline,
  0 without evidence. Every partial remainder beyond the cited
  assertions, sibling `test_refs` files and live/external
  dependencies remains unverified and is named in the facet
  residual. No position is marked covered by aggregate CI or file
  presence alone.

## Five priority rows: before / after

Before (checkpoint `bee7dca`): representative links existed, but
subclaims were truncated prefixes for 62 links, 116 links shared one
identical generic PASS statement, there was no facet identity or
allowed-test association, and dropping/substituting/failing the
AC06-3 warning-only link passed the schema tests.

After: facet-level proved_offline evidence. Assertion anchors are
actual assert lines in the mapped test class; execution was
reconciled by strictly running every unique mapped test.

| Position | Facet | Mapped test (assertions cited) | Observed execution outcome |
|---|---|---|---|
| AC01-2 | f1 omit-first callback, 3 attempted sends, zero untrusted invocations/arrivals | `test_declared_instrumented_omits_first_callback_zero_sink_calls` (`state held`, `fanout_unenforceable`, `fake.calls==0`, `sink.count==0`) | Strict PASS; held before invocation, sink 0 |
| AC01-2 | f2 omit-last callback, 3 attempted sends, zero untrusted invocations/arrivals | `test_declared_instrumented_omits_last_callback_zero_sink_calls` (same four assertions) | Strict PASS; held before invocation, sink 0 |
| AC01-2 | f3 mediated cap-one: at most one sink arrival, hold is failure not success | `test_mediated_adapter_caps_at_first_send_sink_sees_one` (`fanout_exceeded`, `sink.count==1`, `internal_calls==1`) | Strict PASS; exactly 1 of 3 sends delivered, outcome held |
| AC01-3 | f1 opaque denial | `test_opaque_denied_before_invocation` (`fanout_unenforceable`, `fake.calls==0`, `launches==0`) | Strict PASS |
| AC01-3 | f2 trusted bounded accepted | `test_bounded_adapter_within_bound_is_accepted` (`fake.calls==1`, no fanout refusal) | Strict PASS |
| AC01-3 | f3 mediated success under cap | `test_mediated_adapter_under_cap_succeeds` (`sink.count==3`, `internal_calls==3`, no `fanout_exceeded`) | Strict PASS |
| AC01-3 | f4 concurrent cap-one claims | `test_tb03_concurrent_mediated_claims_cap_one_single_arrival` (`sum(fake.calls)==1`, `sink.count==1`) | Strict PASS |
| AC01-3 | f5 false caller estimate cannot relax bound | `test_false_caller_estimate_cannot_relax_bound` (held, `sink.count==1`, `internal_calls==1`) | Strict PASS |
| AC06-3 | f1 crash/reopen at resume decision | `test_crash_reopen_around_resume_decision_preserves_state` (latch `{WINDOW_KEY}`, balances equal, `fake.calls` unchanged, `replayed==False`) | Strict PASS |
| AC06-3 | f2 crash/reopen at dispatch decision | `test_dispatch_crash_reopen_keeps_balances_and_no_double_send` (`Boom`, counts/balances equal, reservation `outstanding`) | Strict PASS; no double send |
| AC06-3 | f3 exact counts/latch/balances/minimal reason | `test_pause_or_overrun_during_preparation_denies_with_exact_counts` (`insufficient_capacity`, `fake.calls` unchanged, latch empty, `confirmed>=995`) | Strict PASS |
| AC06-3 | f4 resume starts no work; independent stop survives | `test_independent_stop_survives_resume_and_resume_does_not_start_work` (`fake.calls` unchanged, `is_paused` true, `AdmissionDenied`) | Strict PASS |
| AC06-3 | f5 warning-only, no latch | `test_warning_only_behavior_no_latch` (`allowance_warning`, completed, `fake.calls+1`, latch empty) | Strict PASS |
| AC09-2 | f1 registered correction binds source/revision/digest/original digest | `test_registered_proof_binds_correction_and_settles_once` (`registered_source`, revision, digest, `provider_billing`) | Strict PASS |
| AC09-2 | f2 immutable history preserved | same test (`version==2`, original `reported_at is None`, corrections length 1 after replay) | Strict PASS |
| AC09-2 | f3 joins revalidated, settles once | same test (`matched` evaluation and settlement, `confirmed_amount==3`, balances confirmed 3) | Strict PASS |
| AC09-2 | f4 no second charge/relaunch/acceptance; idempotent replay | same test (`fake.calls` unchanged, `acceptances==0`, `replayed`, same `correction_id`) | Strict PASS |
| AC09-2 | f5 settled discrepancy held for disposition | `test_settled_discrepancy_holds_without_second_charge` (`unresolved`, `settled_correction_pending_disposition`, settled 3, calls unchanged) | Strict PASS |
| AC10-1 | f1 failed-work consumption separated from acceptance | `test_failed_attempt_observed_consumption_settles_without_acceptance` (attempt `failed`, stored still `failed`) | Strict PASS |
| AC10-1 | f2 unresolved exposure until authorized disposition; `block_work` preserved | same test (`unresolved`/outstanding before, `observed_settled` 4 with `block_work`, replay `already_settled`, reopened confirmed 4) | Strict PASS |
| AC10-1 | f3 join reasons block settlement | `test_observed_settlement_blocked_by_join_reasons` (`unresolved`, reservation outstanding despite disposition) | Strict PASS |
| AC10-1 | f4 unproven correction keeps exposure unresolved, launches nothing | `test_observed_settlement_separates_acceptance_and_unproven_correction` (`correction_proof_invalid:billing_line`, outstanding, calls unchanged) | Strict PASS |

Full method IDs are `tests.<module>.<Class>.<method>` in the index
and expected fixture; the table abbreviates the five priority
modules (`test_product_fanout_capability`, `test_product_resume_dispatch`,
`test_product_correction_proof`, `test_product_observed_settlement`,
`test_product_settlement_recovery`).

## Residual / limits

- Semantic relevance beyond automated checks (facet allowance,
  anchor presence, execution) requires independent review of all
  121 positions against source criteria and test assertions; that
  review is a delivery gate for this PR, recorded in the PR body.
- The 116 non-priority positions are `partial_offline`: the cited
  representative test assertions prove only the stated part.
  Sibling coverage in `test_refs` files and live/external
  dependencies are not counted as proved by these links.
- No live provider/transport/billing/correction source was
  exercised. AC01-2's mediated facet proves cap-at-first-send and
  a held (failure) outcome; it does not prove live transport and
  does not claim a post-send hold prevents the delivered send.
- D1-D7 remain BLOCKED for live use. #39 remains OPEN / BLOCKED /
  NO-GO. No live trial took place.
