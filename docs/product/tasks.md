# Proposed implementation sequence

[Review guide](README.md) · [Runtime contract](runtime.md) · [Trial and oracle](trial.md)

**Backlog for review only.** F01–F12 are complete. Retain their [entry points](../task-index.md) and CI as regression infrastructure. Do not open implementation issues or start a task until the product owner approves this design. The IDs below are planning references.

## Dependency graph and milestones

```mermaid
flowchart LR
  F[F01–F12] --> G[Owner approval]
  G --> P01 --> P02 --> P03 --> P04
  P04 --> P05 --> P06 --> P07 --> P08
  P08 --> P09 --> P10 --> P11
  P11 --> L[Separate trial authorization]
  L --> P12
```

- **M1, P01–04:** a person can resolve a cited conflict and authorize a bounded plan without executing it.
- **M2, P05–08:** one governed attempt can survive interruption and produce an independently reviewed artifact.
- **M3, P09–11:** both product views agree and another actor resumes the offline scenario.
- **M4, P12:** evaluate actual agent feasibility under a separate authorization. This milestone may remain blocked indefinitely.

## Instructions shared by every task

After approval work in order, one issue and one English PR per topic. Each task requires the previous milestone or task on green main. Start from the latest merged commit. Check the current manifest and read the pinned contracts before touching adapters. Preserve independent CLIs, the existing offline runs and the workspace write boundaries. Use a disposable product store, synthetic principals and mocks unless the separate trial gate applies. Keep protected evidence outside Git.

For each implementation PR run `./scripts/check.sh`, add the named positive and adverse cases below to repeatable offline tests and register them in CI. Record reproduction commands, expected versus observed results and relevant revisions in the PR. Check every applicable job at the latest head and then the merged main commit. Missing checks or approvals block progress. Stop on a contract gap and document the smallest failing case. No component edits, implicit paid fallback or deployment.

### P01 · Durable command boundary

**Depends on owner approval.** Implement the local request store, principal mapping, scoped grants, version checks, immutable decision history and pending operations from [runtime](runtime.md). Keep credentials outside the store. Expose a create-request command and a read by ID at a recorded sequence.

**Verify:** create and restart, then compare IDs and versions. Replay the same command twice and observe one mutation. Reject changed payload, forged principal, revoked grant and stale update. Simulate an interrupted transaction and prove no partial record.

### P02 · Register and retrieve authoritative context

**Depends on P01.** Register the trial sources and scope links. Use the pinned Contextist CLI through a protected adapter for work initialization, required context and evidence reads. Return revision-bound citations, omissions and access decisions. Keep product lookup in Factorist.

**Verify:** use an isolated SQLite work store and the actual pinned rule. Compare current and superseded versions. Withhold or alter a required source and confirm a visible blocker. A foreign principal must receive neither content nor a revealing excerpt.

### P03 · Conversation and evidence-backed alternatives

**Depends on P02.** Add a terminal conversation for the PM and an interchangeable reasoning input that accepts scoped evidence and returns claims, uncertainties, impacts and proposals. Provide a scripted offline participant. Make the exact source and trade-offs inspectable. No model output may mutate approval state.

**Verify:** submit the [trial request](trial.md) and inspect the full-ID conflict against the registered source. Reject a fabricated citation, show an unresolved question when evidence is missing and verify that “looks fine” cannot dispatch or approve.

### P04 · Versioned approvals and dependent work

**Depends on P03.** Add explicit approve, reject, amend and plan actions. Bind requirement, relevant specification, plan, criteria, target and budget revisions to separate grants. Create W1 and W2 from the trial. Support advisory and supervised modes. Refuse unsupported modes.

**Verify:** demonstrate an approved plan with W2 blocked until W1 passes. Reject cycles, unauthorized approval and self-review. Edit a criterion and confirm that the previous approval remains readable but no longer authorizes execution.

### P05 · Routing and single-slot admission

**Depends on P04.** Use the actual Allocist CLI, trusted catalog and fixed evaluation time. Persist the snapshot, decision and reason references. Revalidate before atomically reserving the slot and recording dispatch intent. Implement pause and resume. Keep launch disabled in this task.

**Verify:** replay [blocked cases](../../tests/run_integration_blocked.py) and [contention cases](../../tests/run_integration_contention.py) against the new boundary. Check zero admissions after pause, revocation, expiry or account mismatch. Restart with a held slot and reject a duplicate request.

### P06 · One isolated Delegist attempt

**Depends on P05.** Resolve an exact launcher and selector. Run the real Delegist CLI against a mock ACP peer in an isolated copy of the trial target. Implement receipt classification, artifact intake and a protected reference to the report. Use a synthetic patch for this offline test only.

**Verify:** count one launch from outside the host, compare tree and patch digests, and inspect dispatcher exit separately from the adapter exit. Deny unauthorized paths. Reject mismatched selectors and hold missing mandatory identity evidence. Recheck the pinned copies for clean status.

### P07 · Stop and reconcile

**Depends on P06.** Add an operator hold, containment request, inspection record and explicit recovery actions. Preserve the original outcome. Suppress re-dispatch of unresolved operations after restart.

**Verify:** inject process death before and after launch, lost or contradictory receipt and a failed run with residual files. Reuse [F08](../../tests/run_integration_recovery.py) as the reference. Observe zero blind retries, no timeout-based release, and fresh admission only after verified non-execution.

### P08 · Independent verification, acceptance and knowledge update

**Depends on P07.** Implement the [protected oracle](trial.md) outside the target, bind results to immutable bytes, and expose an independent acceptance action. Record an accepted product change, sync its evidence and checkpoint to Contextist, and preserve the current published specification. Release stays disabled.

**Verify:** run old and changed targets and both negative controls. Reject wrong digest, stale criteria, worker self-acceptance and unavailable verifier. Reverify without relaunch. Interrupt the Contextist write, retry the exact command after restart and confirm one observation and no duplicate dispatch.

### P09 · Operational measurements

**Depends on P08.** Normalize call and attempt observations using the [measurement contract](trial.md). Record stage timings, interventions, source-specific counters, cost basis and quota windows. Keep raw reports private and identify incomplete coverage.

**Verify:** replay synthetic examples for inclusive versus exclusive reasoning, overlapping model totals, partial messages, measured zero and missing cache fields. Assert expected aggregates by hand, null ratios for empty populations and no double counting.

### P10 · Operations view and intervention

**Depends on P09.** Add the seven dashboard dimensions, filters, evidence drill-down and authorized controls to the same local application. Both views must read the same request sequence and submit the same versioned commands.

**Verify:** seed an accepted item, a rejected attempt and an unresolved attempt. Trace each aggregate to source rows. Pause from one view and resume from the other. Confirm stale actions fail, restricted records disappear from counts and missing telemetry remains visibly unknown.

### P11 · Offline end-to-end rehearsal and replacement

**Depends on P10.** Run the complete trial with scripted reasoning and mock ACP through the real pinned CLIs. Change actor and session before the follow-up. Include restart, alternate participant, stale policy and recovery variants. Produce a redacted gate report and reproducible walkthrough.

**Verify:** repeat from empty state and restored state. Compare the two answers and citations with the [trial gates](trial.md). Validate backup restoration and artifact digests. Run F01–F12 regressions. Mark actual implementation by a live agent and economic benefit untested.

### P12 · Separately authorized product evaluation

**Depends on P11 and a new go/no-go decision.** An operator must first complete the [runbook](../limited-trial-runbook.md) and secure explicit authority for the execution environment. If barred or unsupported, leave this task blocked. Never enable live execution in workspace CI.

**Verify:** in the approved environment run one bounded implementation with real participants and external launch counting. Have the PM and independent reviewer perform the walkthrough. Stop at the first policy violation or uncertain effect. Reconcile, revoke temporary access and record only sanitized evidence references, per-gate outcomes and limitations in the evaluation PR. No release.

## After the trial

Only after reviewing M4, decide whether to fund matched comparisons, a second real provider, bounded autonomy or broader knowledge retrieval. Multiple hosts, a broker, hosted dashboards and automated release each require a new problem statement, operating owner and rollback plan.
