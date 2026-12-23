# P12-TB15 evidence audit (offline / NO-GO)

This document records the TB15 offline evidence audit for #196.
Scope: tests/test helpers/audit fixtures/documentation only. No live trial was run.
#39 remains OPEN / BLOCKED / NO-GO. D1-D7 remain blocked.

## What changed

- Extended `tests/fixtures/p12_audit_index.json` to schema v2.
- Each of the 121 positions now carries an `evidence` list with one or more
  discoverable test-method links. Each evidence item records `test_id`,
  `subclaim`, `expected_observation`, and `observed_result` (from offline
  execution on this branch).
- Compatibility fields (`test_id`, `expected_observation`) are preserved and
  validated to match the first evidence item for existing consumers.
- Consumers updated/migrated: `tests/test_product_tb12_audit.py` (now validates
  every evidence item and compat fields), `tests/test_product_tb15_evidence.py`
  (new guard/replay test). Existing TB13/TB14 consumers remain valid because
  compat fields and referenced test IDs remain discoverable.

## Totals (this head)

- Positions: 121 (40 original + 45 remediation + 36 AC)
- Evidence links (position,evidence pairs): 134
- Unique test methods referenced: 77
- Cross-position reuse: preserved (links > unique methods)

All 134 evidence links were discovered as callable unittest methods. The
mandatory TB13/TB14 replay controls and D1-D7/#39 NO-GO guards pass.

## Five partial mappings resolved (AC2)

| Position | Behavior covered | Evidence (discoverable tests) | Observed result |
|---|---|---|---|
| AC01-2 | Declared instrumented adapter omits first callback; 3 fake sends under cap 1; untrusted path zero sink calls | `FanoutCapabilityTest.test_declared_instrumented_omits_first_callback_zero_sink_calls` | PASS: held `fanout_unenforceable`, fake not invoked, sink 0 |
| AC01-2 | Declared instrumented adapter omits last callback; untrusted path zero sink calls | `FanoutCapabilityTest.test_declared_instrumented_omits_last_callback_zero_sink_calls` | PASS: held `fanout_unenforceable`, fake not invoked, sink 0 |
| AC01-2 | Mediated path caps at first send (max 1 reaches sink) under 3 attempted sends; post-send hold is not success | `FanoutCapabilityTest.test_mediated_adapter_caps_at_first_send_sink_sees_one` | PASS: held `fanout_exceeded`, sink.count==1, internal_calls==1 |
| AC01-3 | Opaque denial before invocation | `FanoutCapabilityTest.test_opaque_denied_before_invocation` | PASS: held `fanout_unenforceable`, fake.calls==0, launches==0 |
| AC01-3 | Trusted bounded adapter within bound accepted | `FanoutCapabilityTest.test_bounded_adapter_within_bound_is_accepted` | PASS: bounded adapter invoked once, no fanout refusal |
| AC01-3 | Mediated adapter under cap succeeds | `FanoutCapabilityTest.test_mediated_adapter_under_cap_succeeds` | PASS: sink.count==3, internal_calls==3, no fanout_exceeded |
| AC01-3 | Concurrent cap-1 mediated claims yield single arrival | `FanoutCapabilityTest.test_tb03_concurrent_mediated_claims_cap_one_single_arrival` | PASS: sum(fake.calls)==1, sink.count==1 |
| AC01-3 | False caller estimate cannot relax bound | `FanoutCapabilityTest.test_false_caller_estimate_cannot_relax_bound` | PASS: held, sink.count==1, internal_calls==1 |
| AC06-3 | Crash/reopen around resume decision preserves latch/balances/no work started | `ResumeDispatchTest.test_crash_reopen_around_resume_decision_preserves_state` | PASS: latch preserved, balances unchanged, fake.calls unchanged, command completes after reopen |
| AC06-3 | Crash/reopen around dispatch keeps balances and no double send | `ResumeDispatchTest.test_dispatch_crash_reopen_keeps_balances_and_no_double_send` | PASS: no sender call on crash, outstanding/confirmed unchanged, reservation outstanding |
| AC06-3 | Overrun/enforcement path asserts minimal reason and preserves counts/balances/latch | `ResumeDispatchTest.test_pause_or_overrun_during_preparation_denies_with_exact_counts` | PASS: held `insufficient_capacity`, fake.calls unchanged, latch empty, balances preserved |
| AC06-3 | Resume cannot initiate work; independent stop survives | `ResumeDispatchTest.test_independent_stop_survives_resume_and_resume_does_not_start_work` | PASS: resume did not call sender, pause remained, dispatch denied |
| AC06-3 | Warning-only behavior does not latch | `ResumeDispatchTest.test_warning_only_behavior_no_latch` | PASS: completed, fake.calls +1, no latch |
| AC09-2 | Valid registered correction binds proof, preserves immutable history, revalidates joins, settles once, no relaunch/acceptance/double charge | `CorrectionProofTest.test_registered_proof_binds_correction_and_settles_once` | PASS: version 2 bound to registered source+digest+original digest, original row unchanged, matched then settled once, fake.calls unchanged, acceptances==0, replay idempotent |
| AC09-2 | Settled discrepancy holds for explicit disposition without second charge/relaunch/acceptance | `CorrectionProofTest.test_settled_discrepancy_holds_without_second_charge` | PASS: unresolved `settled_correction_pending_disposition`, reservation settled confirmed_amount==3, balances unchanged, fake.calls unchanged |
| AC10-1 | Failed-work observed consumption settles without acceptance/retry; unresolved exposure retained until authorized disposition; block_work preserved | `ObservedSettlementTest.test_failed_attempt_observed_consumption_settles_without_acceptance` | PASS: failed attempt, unresolved before disposition, observed_settled amount 4 with block_work true, replay idempotent, reopened balances confirmed==4 |
| AC10-1 | Join reasons (wrong artifact/account mismatch) block observed settlement despite disposition | `ObservedSettlementTest.test_observed_settlement_blocked_by_join_reasons` | PASS: unresolved/blocked by join reason; no observed settle |
| AC10-1 | Unproven correction keeps exposure unresolved and preserves block_work; acceptance remains separate | `SettlementRecoveryTest.test_observed_settlement_separates_acceptance_and_unproven_correction` | PASS: unresolved with block_work preserved, no acceptance, fake.calls unchanged |

## Residual / limits

- No live provider/transport/billing correction source was exercised.
- AC01-2 mediated cap case proves cap-at-first-send and that the resulting held
  state is not success; it does not prove live transport behavior and does not
  claim a post-send hold prevents the already-delivered first send.
- D1-D7 remain blocked. #39 remains OPEN / BLOCKED / NO-GO.
