# From an integration workspace to a software factory

**Proposal for product-owner review.** No implementation or trial authorization. The current workspace rules remain in force. This proposal revisits the external host in [the initial design](../architecture.ja.md), especially sections 3–6 and 13.

> Factorist is a vendor-neutral software factory where humans and AI agents collaboratively transform product intent into verified software.

A user should be able to ask **why a change was made, who allowed it, what ran and what was proved** from one work record, even after replacing every agent. Factorist owns that product experience and the continuity of those decisions. The existing workspace becomes its engineering and verification foundation.

| Review question | Read |
| --- | --- |
| What survives from F01–F12? Which decisions need approval? | This page |
| Who can act, where is truth stored and how does recovery work? | [Runtime and records](runtime.md) |
| What would a user see? What would count as success? | [Product trial and measurement](trial.md) |
| What could another agent implement, in what order? | [Proposed delivery plan](tasks.md) |

## A change seen by three people

1. A PM asks to shorten the revisions in a manifest. The reasoning agent finds a rule requiring full IDs. The PM opens the exact source, challenges the interpretation and chooses shorter **display** with unchanged storage. The architect reviews the invariant. A proposal alone changes nothing.
2. An engineer reviews the plan and tests. A budget owner permits one bounded attempt. The engineer pauses the queue, inspects the selected route, then resumes. A coding agent prepares a patch. A protected verifier tests the exact bytes. An authorized reviewer accepts or requests rework.
3. A manager opens the work from the dashboard and asks why a second launch was suppressed. A replacement agent answers using the recorded attempt and evidence. In a later conversation the PM can distinguish an accepted patch from a released feature.

## Evidence at the design baseline

Checked against Factorist [57adbdc](https://github.com/kousukekikuchi1984/Factorist/tree/57adbdc6992ee321625d9e90100f99367bf7f61c) and its [successful main CI run](https://github.com/kousukekikuchi1984/Factorist/actions/runs/49239981729). The [task index](../task-index.md) maps merged PRs #14–25 to the original issues. The [manifest](../../workspace/manifest.json) supplies the full pinned IDs and contract links. These findings apply to those revisions only.

| Completed work | Reuse unchanged | Product gap revealed by the implementation |
| --- | --- | --- |
| F01–04 | [CI](../../.github/workflows/ci.yml), validation, isolated exact [checkout](../../scripts/fetch_workspace.py), task index | No product intake, source permissions or approved knowledge catalogue. Fetch isolation alone cannot constrain a worker. |
| F05–07 | [Host scenarios](../../tests/integration_host.py), actual CLIs, negative tests and independent artifact comparison | The host uses a fixed catalog, mock ACP and a greeting file. Its acceptance helper combines several outcomes. A missing model report can yield no detected substitution. The product must preserve each outcome and represent absent proof explicitly. |
| F08–09 | Intent, reconciliation, pending-write and [handoff cases](../../tests/run_integration_handoff.py) | Files in a case directory exercise restart paths. They do not establish a shared transaction for approvals, reservations and durable history. |
| F10 | [Slot contention scenarios](../../tests/contention_host.py) and externally counted launches | SlotLedger starts with empty maps and a thread lock. Its snapshot is insufficient for restart-safe admission. |
| F11–12 | [Compatibility probes](../../tests/run_compatibility.py), [registry](../../workspace/compatibility.json), [trial gates](../limited-trial-runbook.md) | The manifest still says candidate. The registry records a tested baseline for specific probes and excludes alpha.2 for required model selection. Neither proves real account enforcement, user value or permission to run. |

Keep these suites independent of the application. Never import a test host as a privileged runtime. Replay the same adverse cases against the product boundary.

## Ownership and contract impact

| Participant | Existing contract and limit | Proposed integration |
| --- | --- | --- |
| Contextist 9f16babe | [Protocol 1](https://github.com/kousukekikuchi1984/Contextist/blob/9f16babe48b06df74608a25d75dcba05d53d1bf5/docs/agent-operations.md) and [agent authorization](https://github.com/kousukekikuchi1984/Contextist/blob/9f16babe48b06df74608a25d75dcba05d53d1bf5/src/agent.rs) support work-scoped objectives, constraints, questions, evidence, observations and checkpoints. Decision confirmation requires a trusted operator. | Use existing reads and conditional writes. Product-wide lookup, proposal review, cross-work applicability, supersession and execution grants belong in Factorist for this trial. Link decisions as evidence. Never grant an agent administrator access to bridge a missing command. |
| Allocist 891abe31 | [Schema 0.1](https://github.com/kousukekikuchi1984/Allocist/blob/891abe31e53b21dc17904e3a9c2707d5ab9d2d12/contracts/v0.1/README.md) and [route](https://github.com/kousukekikuchi1984/Allocist/blob/891abe31e53b21dc17904e3a9c2707d5ab9d2d12/src/routing.rs) recommend one binding, defer or reject. | Host supplies authenticated policy, inventory, cost and freshness inputs, reserves and enforces independently. Do not add launch authority to the router. |
| Delegist fafc9aab | [ACP turn](https://github.com/kousukekikuchi1984/Delegist/blob/fafc9aabac3a890d990171e2d7a3becee2d7a40d447a06fe9a59742a31633e1a/src/acp.rs) and [receipt](https://github.com/kousukekikuchi1984/Delegist/blob/fafc9aabac3a890d990171e2d7a3becee2d7a40d447a06fe9a59742a31633e1a/docs/architecture.md) cover at most one prompt. [Model negotiation](https://github.com/kousukekikuchi1984/Delegist/blob/fafc9aabac3a890d990171e2d7a3becee2d7a40d447a06fe9a59742a31633e1a/docs/models.md) cannot lock inference identity. | Use exact selectors and protected profiles. Keep identity proof, isolation, lifetime, deduplication and disposition outside the receipt. |
| Factorist | Current tests simulate a host. | Own the lifecycle, policy decisions, interaction, evidence links and audit history. External runtimes own process containment. Independent verifiers own their results. |

**No component API change is required for the proposed slice.** If cross-work retrieval must span multiple hosts later, first test a scoped reference query against real workloads. If attribution is mandatory and unavailable, exclude that route until independently supported. Revisit a component contract only with a failing example, a versioned compatibility test and a separate upstream proposal.

## Decisions for the owner

Assumptions for review are one trusted installation, one bounded project, one active implementation slot and an operator able to supply identity, containment and protected storage. Stop before a trial if these cannot be met.

| Decision | Recommendation and cost | Alternative and trigger to revisit |
| --- | --- | --- |
| Product scope | Own the user-facing lifecycle and a small deterministic host. This creates a durable-state maintenance obligation. | A dashboard over separate tools is cheaper but cannot bind an approval to the bytes executed. A proprietary agent framework would constrain replacement. |
| Deployment | One on-demand local process, embedded transactions and protected files. One operator must restore and back up both. | A versioned file alone complicates atomic reservations. Consider a server database and queue only for independently operating hosts. Consider a workflow engine when long waits and fan-out exceed local recovery tests. |
| Knowledge | Keep external specs authoritative and use explicit revision references. Cross-source conflicts remain visible. | Copying all content into Contextist creates a second specification and wider access. Revisit indexing when retrieval misses are measured. |
| Governance | Require explicit approvals and separate verification for the first trial. This adds human wait time. | Delegate low-risk decisions later under measured limits. No release authority in the trial. |

**Approval requested now:** product boundary, single-host approach, decision ownership, example target and success gates. Record approval against the reviewed commit and list amendments. A merge alone grants no execution rights. **Separate decisions before real use:** named actors, risk limits, approved agent and endpoints, credential isolation, data retention, cost ceiling and incident owner. Postpone hosted tenancy, distributed scheduling, unattended release, billing reconciliation services and automated policy tuning.
