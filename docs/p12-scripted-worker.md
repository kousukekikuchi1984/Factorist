# P12 scripted worker results

**Keep LR04 on hold.** The [design](p12-local-worker-design.md) works as a
serialized offline simulation. The current Delegist boundary still cannot
guarantee that each internal inference reaches the host before execution.
No model, real client, billing service or network transport was used.
#39 remains OPEN / BLOCKED / NO-GO. D1–D7 remain unverified for live use.

## What ran

[Worker, Host and Engine](../tests/scripted_worker.py) are in-process test
objects. Each temporary SQLite file represents one trial. A fixture clock
uses tick 100 as the exclusive trial deadline. Opening a role creates a new
generation with its own proposal IDs. Only the host supplies the grant.
A worker receives frozen fictional input and a submission function. Its
frame contains a four-byte length, then a JSON array of version, proposal
ID, input digest and operation (512 payload bytes maximum). The host
checks the current session, reserves a slot and separately commits a start
before calling the engine. A single outstanding slot serializes the driver.

The fake engine checks the frozen request and input, appends its own
intake key and can delay confirmation. Its return alone cannot populate
the host's arrival record. A separate test fixture publishes integer zero
by slot, generation, role and request digest. The host settles once after
matching both sources. A missing fact holds further work. Reopening replaces
the host connection while retaining the independently owned test objects.
The ledger persists the warning, stop reasons, frames and request states.
Only fictional frames enter this disposable database.

## Observed acceptance results

[ScriptedWorkerTest](../tests/test_p12_scripted_worker.py) checks the
following deltas. S = durable starts, I = engine intake, A = confirmed
arrivals, B = settled zero bills. A zero confirmation count does not
establish non-delivery.

| Test method (omit test_ prefix) | S / I / A / B | Observation |
| --- | --- | --- |
| denied_before_launch | 0 / 0 / 0 / 0 | Opaque or unverified isolation: `fanout_unenforceable`. Stale grant: `expired`. Wrong role: `wrong_role`. No worker created. |
| bad_frame_or_substitution | 0 / 0 / 0 / 0 | `invalid_frame` or `input_mismatch` before allocation. |
| stop_resume_and_expiry | 0 / 0 / 0 / 0 | Independent stops retain `stop_active`. Clearing both starts nothing. At the grant boundary: `expired`. |
| crash_after_marker | 1 / 0 / 0 / 0 | Interrupted after commit. Reopen retains `unknown_exposure` and prevents resend. |
| return_without_confirmation_then_delayed_evidence | 1 / 1 / 0 / 0 | `unresolved_delivery` despite a bill. Later confirmation changes totals to 1 / 1 / 1 / 1. |
| arrival_without_zero_bill | 1 / 1 / 1 / 0 | Missing or wrong-role evidence: `billing_missing`. Boolean, free label or positive charge: `zero_unproven`. |
| settled_replay_and_conflict | 1 / 1 / 1 / 1 | Exact replay returns disposition. Changed operation: `conflict`. Reopen: `nothing_to_settle`. |
| shared_cap_and_warning_survive_switch_and_reopen | 0 / 0 / 0 / 0 for slot 101 | Reasoning 1–79, coding 80–100, reasoning 101 refused with `cap_exhausted`. One warning at 80. Totals stay 100 / 100 / 100 / 100. |

Two additional tests cover a reserved slot without fresh session authority
(`stale_session`, no starts) and an explicit delivery after resume followed by
a second stop (one settled request, next submission refused). Pending work
cannot silently advance. A lost session with an unstarted reservation
remains held here. Product verified release is outside the simulation.

## Reproduce

From the repository root, the following 19 tests passed.

```sh
python3 -B -m unittest tests.test_p12_scripted_worker tests.test_p12_lr03_eligibility \
  tests.test_product_mediation_md01.MediationFanoutProbeTest.test_probe_opaque_route_denied_zero_invocations \
  tests.test_product_mediation_md03.MediationOpenTest.test_opaque_host_binding_denied_even_with_valid_fact \
  tests.test_product_mediation_md17.MediationDeterministicOrderingTest.test_stop_first_forced_ordering_evidence \
  tests.test_product_mediation_md17.MediationDeterministicOrderingTest.test_begin_first_forced_ordering_evidence \
  tests.test_product_mediation_md15.MediationReassessmentTest.test_full_lifecycle_fresh_reader_two_reopens
```

The existing controls separately show [LR03 denials](p12-lr-eligibility.md),
opaque rejection, both serialized product stop orders and product ledger
recovery. The prototype does not exercise the product sender. Its synthetic
grant assumes protected input and a fixed identity. The toy engine echoes
a correlation key only. The independent counters are logically separate,
with no OS isolation, authenticated provenance, real metering or proof of
external enforcement. Reopen tests inject interruptions at known boundaries.
No process crash, concurrent worker pool or model output was tested.

## Minimum change before a Delegist route can qualify

1. **Delegist and coding client owners:** agree on a versioned, fail-closed
   host-mediated mode before any prompt. The client must delegate every
   inference request via the bounded proposal channel and wait for a
   correlated result. Disable direct inference, retries, fallback and
   alternate children. Surface rejection, uncertainty and cancellation
   without replay. One opaque prompt plus an aggregate receipt cannot do this.
2. **Factorist owner:** bind the channel to the protected role, policy,
   effective identity and one trial-wide budget across generations. Reuse
   the [mediation ledger](mediation-contract.md) and verified release.
   Validate role-specific output independently. Preserve opaque denials.
3. **Deployment and evidence owners:** prove containment, effective model
   and account, intake per request and independent zero-cost records.
   Repeat these cases with an isolated scripted peer and independently
   measured counts before making any real compatibility claim.

No Allocist or Contextist change is indicated by this simulation. A separate
component decision and a feasible pinned interface are needed before #221.
No component, route, candidate or live execution has been approved here.
