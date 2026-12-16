# Limited live trial: readiness and recovery runbook

This runbook summarizes what the offline integration evidence does
and does not prove, and lists the decisions an operator must make
before authorizing even one live trial. **This document does not
authorize a trial.** Every placeholder below (`<...>`) must be filled
by the responsible roles and the go/no-go checklist in
[Pre-trial gate](#pre-trial-gate-go--no-go) must pass first. Nothing
here contacts a live provider, incurs charges, publishes a release,
or deploys anything; the walkthroughs use synthetic data only.

Background: design report sections 11 (security and failure model),
14 (incremental migration plan), and 15 (open questions) in
[architecture.ja.md](architecture.ja.md). Configuration evidence
lives in [../workspace/manifest.json](../workspace/manifest.json)
(candidate tracking) and
[../workspace/compatibility.json](../workspace/compatibility.json)
(tested configurations and the recommended baseline).

## Simulated results (offline evidence)

All results below are simulated: the real Delegist, Allocist, and
Contextist CLIs — at the pinned revisions, except the F11
compatibility row's recorded older Delegist alpha.2 configuration,
which is probed at its exact commits — driven against a mock ACP
peer. No live credentials, inference, or charges were involved.
Actual launch counts were read from the mock peer's launch log,
outside the test host.

| Step | Simulated scenario | What it proves | Runner / CI job |
| --- | --- | --- | --- |
| F05 | Normal path | Routing admission binds to a catalog-resolved Delegist launch; receipt, artifact digest, and independent verdict agree; Contextist evidence reads back | `tests/run_integration_clis.py` |
| F06 | Blocked launches | Capacity/policy failures (unavailable resource, stale facts, inexact selection) block launching with zero launches and no automatic fallback to the next candidate; post-execution model substitution blocks publication. Billing-account mismatch rejection is unit-tested only (`tests/test_blocked_host.py`), not exercised end-to-end | `tests/run_integration_blocked.py` |
| F07 | Independent acceptance | A `completed` receipt is not acceptance: wrong artifact, inconclusive verifier, and evidence substitution each reject publication while execution status stays separate | `tests/run_integration_acceptance.py` |
| F08 | Safe recovery | Lost/malformed/contradictory receipts and interruption after dispatch stay unresolved with zero retries; residual changes are quarantined; a new attempt needs confirmed never-started plus fresh authorization | `tests/run_integration_recovery.py` |
| F09 | Agent handoff | A different principal restores objectives, constraints, evidence, open question, and checkpoint from Contextist after the first agent's session is discarded; no chat history is transferred; launches stay at 1 | `tests/run_integration_handoff.py` |
| F10 | Contention | Duplicate submissions of one logical request create at most one unresolved attempt and one launch; different requests for the last slot grant at most one reservation; elapsed time never releases an interrupted slot | `tests/run_integration_contention.py` |
| F11 | Compatibility | Baseline combination is compatible; Delegist v0.1.0-alpha.2 is detected incompatible (no `models` CLI, no `run --model`) and never launches; deliberate contract mutations (removed required field, unknown state, missing capability, wrong-shaped document) fail detection checks | `tests/run_compatibility.py` |

Latest full offline evidence at the time of writing: Factorist
`main` CI run 49237967174 (9 jobs, including compatibility) on merge
commit `28823e8`; the recommended baseline configuration in
`compatibility.json` cites run 49232274632. Re-run
`./scripts/check.sh` and the CI jobs on the exact commits proposed
for a trial; do not inherit earlier passes when any component,
fixture, or verifier change is involved.

A seam-by-seam assessment of replacing the rehearsal doubles with
real participants (without connecting to any provider) lives in
[real-agent gap assessment](real-agent-gap-assessment.md).

## Open questions (not proven by simulated results)

These are explicitly **not** established by the offline evidence and
must be answered or accepted as risk before a live trial:

- Real ACP adapters: client-specific entry-point behaviour for
  Codex Local, Codex Cloud, Cursor, Claude Code, and OpenCode is
  still `unverified` (see the client table in
  [../AGENTS.md](../AGENTS.md)). Adapter version, authentication,
  and model-selection behaviour with real endpoints are untested.
- Effective-model enforcement: substitution detection was proven
  against a mock that deliberately substitutes. Whether each real
  adapter/provider path can enforce (not merely report) an exact
  model and billing account is unproven; paths that cannot enforce
  must be excluded from sensitive work (design report section 11).
- Billing and quota: no live account, price, quota, or overage
  behaviour has been observed. Allocist admission is a routing
  decision, not a reservation against a real balance.
- Credentials in a real environment: issuance, lifetime, scope,
  storage, and revocation mechanics for trial credentials are not
  exercised by the mock environment.
- Optional component surfaces: Contextist's service (MCP/HTTP) and
  graph features are optional and not required by the baseline;
  they are untested for trial use.
- Scale and concurrency: evidence is single-host with serialized
  launches. Multiple hosts sharing one quota require an atomic
  reservation mechanism that does not exist yet; parallel use of a
  shared slot must stay stopped until every launch path obeys it.
- Older versions: only the baseline combination and the Delegist
  alpha.2 older-version row are recorded. Other single-component or
  coordinated updates are currently untested until probed
  (`--override` in `tests/run_compatibility.py` runs them ad hoc).

## Pre-trial decisions

Fill every item before the gate checklist. Names, amounts, dates,
and destinations are placeholders on purpose: this repository must
not gain personal data, credentials, or live account identifiers.
Use the [trial decision record template](trial-decision-record.md)
to collect the owner choices; the signed record itself stays
outside Git.

### Ownership

| Role | Responsibility | Named person/group |
| --- | --- | --- |
| Trial owner | Owns the go/no-go decision and the trial scope | `<fill before trial>` |
| Operator | Runs dispatch, watches stop conditions, executes shutdown | `<fill before trial>` |
| Approver | Approves scope changes and any retry after an unresolved outcome | `<fill before trial>` |
| Credential custodian | Issues, rotates, and revokes trial credentials | `<fill before trial>` |
| Billing owner | Sets the budget cap and reconciles charges | `<fill before trial>` |
| Data owner | Approves data classes, destinations, and retention terms | `<fill before trial>` |

No role may widen its own permissions from chat instructions alone;
permission changes follow the component policy files, reviewed like
code.

### Budget

- Hard cap for the trial: `<amount + currency, approved by billing owner>`.
- Per-attempt expectation and alert threshold: `<amount or % of cap>`.
- Overage policy: stop automatically at the cap; exceeding it needs
  a fresh written approval, never a silent retry.
- Reconciliation cadence: after every attempt (see
  [Reconciliation](#reconciliation)), not only at trial end.
- How a bounded operation would be sized against a shared
  allowance — confirmed vs outstanding amounts, warning/hard
  thresholds with exact boundaries, duplicate/contention handling,
  unknown-effect retention, rollover, and exactly-once settlement
  — is specified as an offline reference model in
  [allowance reservation](allowance-reservation.md). No production
  ledger enforces it today.

### Destinations

- Allowed provider(s), region(s), and endpoint(s):
  `<fill before trial>` — only destinations named here may be used.
- Allowed data classes: `<e.g. synthetic/public only>`; anything
  above the approved class stops the trial.
- Allowed workspaces/organizations: `<fill before trial>`. Worker
  working trees are isolated copies; trial work never writes to the
  Factorist repository or to component repositories directly.
- Explicitly excluded: production systems, customer data, and any
  destination whose operator cannot be audited for model/account
  enforcement (see below).

### Effective model and billing account checks

The offline evidence rules — mandatory enforcement evidence, the
expected-vs-observed matrix, reconciliation mapping, usage-counter
rules, stop rules, and the divergences between the readiness rules
and current product behavior (D1–D3 implemented in admission by
P12-M, D6–D7 by P12-N, D4 by P12-Q; D5 still blocking) — are defined in
[evidence rules](evidence-rules.md). The D1–D3 target contract
(authority map, deterministic rejection reasons, model-vs-selector
distinction) is specified in
[route identity checks](route-identity-checks.md).

Before dispatch (preflight):

1. Confirm the Allocist decision is `Selected` for the intended
   catalog revision and that the host admission resolves the binding
   to the expected launcher, exact selector, and billing account.
2. Confirm the route can enforce the exact model/account
   restriction (`exact_selection` and provider support). If
   enforcement is unavailable, do not dispatch; observation-only
   routes are excluded from sensitive work.
3. Confirm the credential presented belongs to the approved billing
   account and is within its validity window.

After execution (post-checks):

4. Verify the Delegist report actually used the admitted selector;
   any substitution or compliance violation blocks publication and
   stops the trial pending review (simulated in F06).
5. Reconcile the provider-visible model/account against the
   admission record; a mismatch is treated like a substitution,
   even if the artifact looks correct.

### Retention

- Keep, per attempt: component commits, contract/fixture digests,
  Allocist decision, admission record, receipt, report reference,
  artifact digest, independent verdict, and Contextist revision
  references — by digest and link, outside secrets.
- Never commit to this repository: raw logs, prompts, report
  bodies, credentials, or personal data.
- Retention period and deletion owner: `<fill before trial>`.
  Expired evidence is treated as unverified, not as passing.
- Trial databases (Contextist SQLite, worker trees) are isolated
  per trial and disposed of under the retention terms; no trial
  database becomes a long-term store without a separate recovery
  test.

### Stop conditions

Stop dispatching immediately (and follow
[Shutdown and recovery walkthrough](#shutdown-and-recovery-walkthrough-synthetic-data))
when any of these occur:

- An outcome becomes `unknown`: missing, malformed, or contradictory
  receipt/report, or interruption around dispatch. Unknown is never
  retried automatically.
- Model substitution, account mismatch, or any admission/binding
  drift is detected.
- Spend reaches the alert threshold, or any charge appears that
  cannot be matched to an admitted attempt.
- The provider returns repeated errors, rate-limit signals, or
  responses that do not match the documented contract (unknown
  states, missing required fields).
- A credential is suspected compromised, or a destination/data-class
  boundary is crossed.
- Reconciliation finds an unmatched launch, duplicate logical
  request, or a second reservation for the last slot.

### Credential revocation

- Issuance: `<issuer + tooling>`; short-lived, scoped to the trial
  account/destination, stored only in the operator environment,
  never in this repository.
- Rotation: `<cadence or event triggers>`.
- Revocation procedure: credential custodian revokes at the
  provider/identity source, then the operator confirms revocation
  by a failed-authentication check that performs no inference,
  records time/actor/method, and informs the trial owner.
- After revocation, outstanding reservations are reconciled before
  any new credential is issued; revocation alone does not prove an
  in-flight attempt did not run.

### Reconciliation

After every attempt, match these records one-to-one; any unmatched
item stops the trial. The target join rules (keys per record,
duplicate/missing/orphan/window/scope/delay handling, reservation
preservation, idempotent replay) are specified and exercised
synthetically in [billing reconciliation](billing-reconciliation.md):

1. Allocist input + decision (digests and catalog revision).
2. Host admission + reservation (logical request, attempt, slot).
3. Actual launch evidence outside the host (mock-equivalent in a
   live trial: provider-side execution IDs; never ledger counters
   alone).
4. Delegist receipt + report (status vocabulary and exit-code
   mapping must agree; contradictions are `unknown`).
5. Independent verdict on the artifact digest (separate from
   execution status).
6. Contextist record (evidence reference, observation, checkpoint)
   at the recorded revision.
7. Provider billing line for the attempt's account/model.

Unresolved items follow the design-report section 11 table:
preserve host evidence first, quarantine residual changes, inspect
descendants and external effects, and wait for the approver. A new
attempt is allowed only when execution is confirmed never-started
(no launch observed, snapshot intact, no report) **and** fresh
authorization is recorded.

## Shutdown and recovery walkthrough (synthetic data)

Synthetic walkthroughs against the test host; identifiers are fake
and no live system is involved. Each step names the observable that
must hold before proceeding. The operator-facing rehearsal script
(layout separation, simulated-vs-real controls, scenario matrix
S1–S14, the seven reconciliation records, and the pending
attestation) is the [operator walkthrough](operator-walkthrough.md);
automated rehearsal evidence there does not substitute for the
designated operator performing and attesting it.

### Normal shutdown (synthetic)

1. Stop accepting new submissions; record the freeze time and actor.
2. Let the in-flight attempt finish or reach a recorded terminal
   state; verify actual launches from outside-host evidence.
3. Reconcile all records (see above); write the final checkpoint to
   Contextist; archive digests under the retention terms.
4. Revoke trial credentials and confirm revocation.
5. Declare the trial closed with a summary: attempts, launches,
   verdicts, charges matched, unresolved count (must be 0, or each
   unresolved item has an owner and a follow-up).

### Interrupted attempt (synthetic, from F08/F10)

Scenario: host is killed after the prompt is sent; the receipt is
missing.

1. On restart, load the persisted dispatch intent; do **not**
   relaunch. Observed: attempts=1, launches=1 (outside-host log),
   outcome unresolved, retries=0.
2. Inspect the worker tree and processes: residual artifact present,
   orphaned descendant alive. Quarantine the residual artifact and
   terminate the descendant; verify both (simulated in F08).
3. Resume verification only, on the identifiable artifact digest;
   acceptance still requires every leg (F07). Record the outcome in
   the protected attempt record (F09 pattern).
4. The slot stays held while unresolved: advancing time releases
   nothing (F10). Only after quarantine/reconciliation does the
   operator explicitly recover the slot; a competing request may
   then reserve and launch exactly once.

### Lost receipt with agent handoff (synthetic, from F09)

1. Agent A's session is discarded; agent B recovers from the work
   ID plus protected attempt records only: objectives, constraints,
   evidence, open question, checkpoint from Contextist — no chat
   transfer.
2. B's own policy still applies: plan writes and other-work reads
   are forbidden; stale revision/generation writes are rejected.
3. A failed Contextist write is retained as a pending write,
   retried after re-reading the head, and lands exactly once; the
   worker is not relaunched (launches stay 1).

### Rollback

- Stop dispatch, revoke credentials, and return to the offline
  configuration. The recommended baseline in `compatibility.json`
  is unchanged by a failed trial; promoting any new configuration
  requires fresh compatibility evidence, never a trial outcome
  alone.
- Note honestly: charges already incurred, external updates already
  made, and database migrations already applied cannot be rolled
  back by reverting configuration (design report section 14).

## Pre-trial gate (go / no-go)

All items must be checked and recorded by the trial owner:

- [ ] Ownership table filled; approver named and reachable.
- [ ] Budget cap, alert threshold, and billing owner recorded.
- [ ] Destinations and data classes approved; exclusions understood.
- [ ] Effective-model and billing-account enforcement verified for
      the chosen route, or the route excluded.
- [ ] Credentials issued short-lived and scoped; custodian and
      revocation procedure confirmed.
- [ ] Retention terms and deletion owner recorded; evidence
      locations prepared outside this repository.
- [ ] Stop conditions briefed to the operator; reconciliation
      cadence agreed.
- [ ] Offline CI re-run green on the exact commits proposed for the
      trial; compatibility baseline matches those commits.
- [ ] Shutdown/recovery walkthrough rehearsed with synthetic data
      by the operator who will run the trial.
- [ ] Open questions above explicitly accepted as risk by the trial
      owner, or the trial scope reduced to exclude them.

Any unchecked item is a **no-go**. The consolidated gate-by-gate
status (all ten gates with evidence revisions, owner roles,
missing proof, and next actions) is recorded in the
[readiness assessment](readiness-assessment.md): **NO-GO** until
every gate in the private decision record is closed and evidenced
(completing the form alone authorizes nothing). This runbook, the compatibility
registry, and the offline runners stay documentation-and-test only:
no live provider contact, charges, releases, or deploys are part of
this step.
