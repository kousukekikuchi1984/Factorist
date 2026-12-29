# A host-controlled local worker for P12

**Proposed design for #253. LR04 remains on hold.** At Factorist
`b7cff57c923fa80266de068924bd23063e02995a`, the [LR03 table](p12-lr-eligibility.md)
denies every real route. This document specifies a boundary for a future
offline prototype. It does not add a client, choose a model, amend a
component contract or grant execution authority. #39 stays OPEN / BLOCKED /
NO-GO. D1–D7 remain unverified for live use.

## Decision

Use a short-lived, supervised worker that can propose one inference request
at a time. Only the host can submit it to a separate, isolated, single-call
local engine. The host controls the input, the channel and the lifetime of
both processes. A configuration setting inside an opaque ACP client cannot
establish that every internal request crosses this boundary.

```mermaid
flowchart LR
    W["Untrusted role worker"] -->|proposal| H["Supervised host"]
    H -->|bounded result or refusal| W
    H -->|reserve and commit start| L["Protected ledger"]
    H -->|one permitted request| E["Isolated local engine"]
    E -->|return| H
    O["Independent ingress observer"] -->|crossing evidence| R["Protected resolver"]
    B["Independent usage and cost source"] --> R
    R -->|scoped facts| H
```

The observer measures the engine's actual intake. A write to a pipe proves
only a write. The worker cannot write the observation store. The sender
cannot certify its own delivery. The engine must consume exactly one
invocation per accepted frame, with independently verifiable identity and
no internal retries, delegation or background inference. If the deployment
cannot prove this mapping, deny the route before launching the worker.

The deployment owner must verify process isolation before admission and
maintain it until teardown. Use distinct restricted identities, private
inherited pipes, a bounded read-only input and disposable scratch space.
Deny ambient credentials, network and alternate local sockets, inherited
handles beyond those pipes, child processes and access to other sessions.
Only the engine may access the approved model assets and compute device.
Neither process may edit policy, evidence, the manager or pinned sources.
No listener or resident orchestrator is needed. A pipe alone cannot enforce
these restrictions. Require independent containment evidence and a way to
stop the entire process group. Missing or stale proof blocks startup.

## Separate role grants

| Role | Host supplies | Worker may return | Host checks |
| --- | --- | --- | --- |
| Reasoning | Frozen, authorized Contextist bundle and question | Bounded proposal with source citations | Bundle revision, digest, citation scope and proposal schema. No writes or approval. |
| Coding | Separately approved work item and read-only disposable target snapshot | Bounded patch proposal and artifact digest | Verify digest and allowed paths independently. Apply only in the disposable target after validation. No direct repository writes. |

The host must validate output as untrusted data. Reject path escapes, links,
unexpected files and changes outside `scripts/validate_manifest.py` for
the [planned scenario](p12-live-readiness.md). No shell, tool invocation or
new request follows from output text. Independent verification and owner
acceptance remain separate. A reasoning result cannot grant coding rights.

## Proposed exchange

Use one versioned, length-delimited frame per proposal or reply over the
private channel. Refuse unsupported versions, incomplete frames, duplicate
keys, unknown fields and input exceeding the protected byte or time limit.
An absent limit denies setup. This is a design sketch, not a wire protocol
for any pinned CLI.

| Direction | Fields and authority |
| --- | --- |
| Worker to host | Version, proposal ID, scoped input reference, input digest and bounded operation parameters. No principal, route, permits or trust flags. |
| Host internal | Derive role and principal from the protected session. Bind trial, generation, attempt, request ID, role grant, plan and policy digests, reservation, input digest, expiry and exact route. Freeze before validation. |
| Host to engine | Version, host request ID, approved input bytes and digest, bounded generation parameters. Use the pre-bound engine channel. No caller-selected destination. |
| Engine to host | Version, request ID, bounded result and digest or error. Verify correlation and recompute digest. Treat reported model and usage as claims. |
| Host to worker | Proposal ID and either validated bounded output or a minimal refusal/hold reason. Withhold unverified output. Never return ledger authority. |

Scope proposal IDs to the session and grant. Persist the request mapping
before sending. Exact replay returns the stored disposition without a
second invocation. Changed content under the same ID is a conflict.
A lost reply requires reconciliation. No fallback or automatic resend.

## Authorization and recovery

Follow the [mediation contract](mediation-contract.md) and preserve its
separate counters. The following are requirements for the proposed bridge.

1. Verify the protected account, provider, destination, resource, exact
   model, selector, variant, client and engine builds against current
   discovery, catalog, operator approval and policy. Require trusted clock,
   fresh capacity, exclusive delivery, independent identity observation
   support and a positive zero-additional-charge guarantee. Unknowns deny.
2. Open one role-bound generation at a time. A role change requires
   reconciliation and closure, revocation of the old channel and a fresh
   grant. Serialize both roles against one durable trial budget. Count
   allocations across generations, warn once at 80, allow at most 100
   slots or a tighter cap, and permit one in-flight request across roles.
   A restart or role change must never reset the cap, warning or deadline.
   Expiry is exclusive at the earlier of approval plus 24 hours and
   completion, subject to tighter bounds. Hold if continuity is unproved.
3. Recheck role, input, route, evidence freshness, stops, unresolved effects,
   active windows, capacity and limits at allocation and again at send-start.
   Serialize start with stop. Commit the marker and consume the single-use
   permit before crossing. Wait for no external response inside a transaction.
4. Independently join the started identity to ordered arrival evidence and
   effective provider, account, model and variant. Revalidate provenance,
   revision, scope and observation cutoff at use. Hold on substitution.
   Record return separately. A timeout, crash or stop cannot erase a start.
5. Independently reconcile usage and measured zero additional charge by
   request and arrival, once only. Keep missing or conflicting bills on hold.
   Neither a free label nor absence of a bill proves zero. Preserve the
   [seven attempt records](billing-reconciliation.md) separately. Request
   settlement does not release the allowance or accept the artifact.
6. On stop, block new starts and contain the processes. Preserve every
   independent stop and uncertain effect across reopen. A verified no-start
   release needs independent proof. An authorized resume clears only its
   named reason and starts nothing. Reconcile before any further work.

### Proposed offline acceptance cases

These are expected deltas for a future fake engine and independent counter,
not measured behavior of a real worker. Counts are durable starts,
independently confirmed arrivals and settlements, respectively.

| Case | Counts | Required observation |
| --- | --- | --- |
| Opaque adapter, stale grant, wrong role or missing isolation proof | 0 / 0 / 0 | No worker launch. Opaque path retains `fanout_unenforceable`. |
| Invalid frame or input substitution after worker setup | 0 / 0 / 0 | Refuse before allocation. |
| Stop wins before start, or expiry at the boundary | 0 / 0 / 0 | No crossing, even with a reserved slot. |
| Start wins, crash before confirmed return or arrival | 1 / 0 / 0 | Retain unknown exposure. Zero confirmations do not prove non-delivery. |
| Return without arrival, then reopen | 1 / 0 / 0 | Retain unresolved delivery. No retry. |
| Confirmed arrival with missing bill | 1 / 1 / 0 | Hold for independent evidence. |
| Matching return, arrival and zero bill followed by replay | 1 / 1 / 1 | One settlement, no second send. |
| Next role requests slot 101 after 100 allocations | 0 / 0 / 0 | Refuse across generation change. No second warning. |

## Component decisions and exit criteria

Use the exact revisions and source references in [LR02](p12-lr-capabilities.md).
The following assessment proposes no changes to those pins.

| Owner | Existing boundary | Change required for the proposal |
| --- | --- | --- |
| Factorist host | `src/factorist/mediation.py` accepts synthetic authority only. `begin_send` persists a marker and leaves the crossing to its caller. | A supervised bridge must own that crossing, bind sessions to separate grants and prove trial-wide continuity. Preserve the synthetic-only gate. Any real authority path needs separate approval. |
| Worker and deployment owners | No pinned worker/engine pair proves containment or one invocation per request. | Supply the restricted worker, single-call engine interface, enforced isolation and independent counters. No concrete runtime has been selected. |
| Delegist | One ACP prompt can hide multiple requests. The current adapter stays blocked. | No change to keep it blocked. Using it for this coding path would require a separately approved mediated interface and client support. Do not bypass the required execution contract. |
| Allocist | Routes from supplied catalog and account facts. | Reuse as routing input only. No contract change identified. Host must independently validate actual enforcement. |
| Contextist | Supplies scoped context operations. | Reuse scoped reads with frozen bundle identity. No contract change identified. Grants convey no inference authority. |

Reproduce the current gap from the LR03 baseline without a client launch:

```sh
python3 -B -m unittest tests.test_p12_lr03_eligibility tests.test_product_mediation_md01.MediationFanoutProbeTest.test_probe_opaque_route_denied_zero_invocations tests.test_product_mediation_md03.MediationOpenTest.test_opaque_host_binding_denied_even_with_valid_fact
```

Expect the scripted role to lack inference, isolated candidates to lack
exclusivity proof and the opaque adapter to receive zero invocations.
The synthetic control qualifies offline only.

**Next decision for Astra and the owner:** approve or decline a separate
offline prototype using scripted peers only. Require a proposed coding
execution contract, independent counts for the cases above and evidence
that the proposed interface can be exercised within #221's allowed scope
before lifting the hold. If a component change is needed, resolve it in its
own repository under separate approval. A design merge cannot start LR04
or authorize inference, provisioning, billing or a trial.
