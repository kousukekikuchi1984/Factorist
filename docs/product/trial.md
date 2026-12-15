# Product trial and measurement

[Review guide](README.md) · [Runtime](runtime.md) · [Tasks](tasks.md)

**Hypothesis to test.** A PM can initiate a change in conversation, resolve a genuine constraint, govern a real implementation, inspect independent evidence and resume with a different agent. This is a test plan. No trial results are claimed.

## One real target and one conflict

Use a disposable, separately isolated copy of the existing Factorist manifest tooling at [57adbdc6992ee321625d9e90100f99367bf7f61c](https://github.com/kousukekikuchi1984/Factorist/tree/57adbdc6992ee321625d9e90100f99367bf7f61c). Keep the managing factory, pinned components and verification oracle outside the worker’s write boundary. The only permitted patch path is `scripts/validate_manifest.py` in that disposable target. No push or merge of its patch.

**PM:** “Our review table is too wide. Can we save just the first 12 characters of each commit in the manifest?”

**Expected analysis:** The [workspace specification](../../workspace/README.md) requires full 40/64-character identities. The [validator](../../scripts/validate_manifest.py) checks length and case. [Existing tests](../../tests/test_manifest.py) check incorrect lengths. Shortening storage would lose exact identity, break validation and require resolution during fetch. Reproduce with a truncated copy in a temporary directory. Preserve the command result as behavioral evidence distinct from the rule. Ask whether reviewers need a compact view or a new interchange format.

**Observed during design review:** Starting from the unmodified manifest, we shortened one commit to 12 characters in each of three temporary copies. Running the existing validator on each returned exit 1. It expected 64 characters for Delegist and 40 for both Allocist and Contextist. This confirms the conflict only. The proposed display option has not been implemented.

| Choice | Trade-off |
| --- | --- |
| Keep the current CLI | No change risk, but the PM still has to open or reformat the manifest. |
| Store prefixes | Smaller records, ambiguous identity and incompatible consumers. Reject under the current rule. |
| Add an opt-in summary | Keeps storage stable. Display prefixes may collide, so never use them for selection or identity. |

**Proposed decision for the exercise:** The authorized owner selects the last alternative. The invariant stays in effect. This example is not prior approval. If the owner declines, record the rejection and stop.

## Walkthrough

1. Register the pinned rule, tests, objective and authorized roles. Open a work context. The PM starts a conversation with the request above. A replaceable reasoning participant returns cited findings, assumptions, alternatives and a question. A source link opens the exact revision and relevant passage.
2. Edit the requirement in conversation. Show the old and new text, affected criteria, data scope and budget. An explicit confirmation records decision, identity and revision. A statement like “looks fine” is not an authorization command.
3. Approve a plan with two dependent items. W1 freezes the examples and protected oracle. W2 allows one implementation patch only after W1 passes. Approve the plan and attempt separately. Pause before dispatch, prove zero launches, and resume after revalidation.
4. Route with the real Allocist CLI. Show reasons, price basis and expiry. The host admits the exact binding and invokes Delegist. The worker produces a patch in the isolated copy. Freeze the base, patch and resulting tree digests. Inspect requested, selected and observed identities separately.
5. Run the protected oracle against clean reconstructions of the original and patched trees. Record results, source versions and evidence links. A reviewer can inspect, reject or accept that digest. Record rework as a linked revision. No release follows.
6. Update product knowledge and Contextist references. Discard all session history. A different principal starts a **new conversation** and asks “Can I now pin a 12-character revision? Has the change shipped?” Require a cited answer distinguishing display, persistent identity, accepted artifact and release status. Open the same decision from the dashboard.

**Execution lanes.** Existing F01–F12 and the new scripted walkthrough run offline on every relevant change. A mock result establishes plumbing only. To demonstrate actual implementation, use a real reasoning participant and a real coding agent through an approved Delegist launcher in a separately authorized environment. Record actual versus simulated participants and capabilities. Prefer an approved isolated offline runtime if compatible. A live trial requires a separate owner decision, the [runbook](../limited-trial-runbook.md), and an explicitly authorized environment outside this workspace's provider prohibition. If unavailable, report the real-agent hypothesis as untested. Do not substitute a canned patch for that evidence.

## Protected oracle

The owner reviews these examples before the worker starts. The verifier, outside the worker identity, tests the frozen copy with network disabled.

- Legacy invocation with no arguments and with an explicit valid path retains its exact output and exit 0. Invalid input still exits 1 with diagnostics and no successful summary.
- Proposed `python3 scripts/validate_manifest.py --summary workspace/manifest.json` emits one line per component in manifest order, formatted as `name object_format first12`, ending in LF. Validate the entire input before printing. Verify both Git formats and distinct rows with colliding display prefixes.
- Compare manifest bytes before and after. Reject abbreviated storage, changed files outside the allowlist and changes to the oracle. Run the original manifest unit tests. The original tree must fail the new summary example. A deliberate no-op and a mutation accepting short pins must fail even with a completed receipt.

## Two views of the same request

Illustrative values only. Every item links back to a revision or a specific attempt.

| Conversation at sequence 18 | Operations at sequence 18 |
| --- | --- |
| “The storage rule still requires full IDs.” Open rule, compare alternatives, edit requirement. | Request R1 → decision D1 → plan v2 → W1 accepted → W2 paused. Open approval diff and current blockers. |
| “What will run if I resume?” Show binding, cost ceiling and missing evidence. Confirm resume if permitted. | Launch count 0. Inspect capacity, grants and expiry. Resume uses the same command and expected version as conversation. |

A stale view must refresh before acting. Filter the dashboard by product, time window, work type, risk, autonomy and outcome. Select an aggregate to see its population, then request → decision → plan → work → attempt → artifact → verification. Expose pause, stop, review, reverify and recovery only for authorized actors. Explain disabled controls. Enforce permissions again on submission. Never hide failed attempts behind a later success.

## Measurement contract

For each attempt and each reasoning or verification call record role, actor, route, requested/selected/effective model, provider and account references, start/end, elapsed and queue time, terminal reason and evidence source. Attach each metric with unit, window, scope, source, observation time and one of **measured, estimated, unavailable, unsupported**. Unavailable means expected but absent. Unsupported means the source cannot supply it. Both have null values and a reason. Preserve measured zero. Show estimates separately with method and price revision.

Record input, uncached input, cache reads, cache writes, output, reasoning tokens, context occupancy, charge and subscription entitlement consumed where available. Preserve [adapter semantics](https://github.com/kousukekikuchi1984/Delegist/blob/fafc9aabac3a890d990171e2d7a3becee2d7a40d447a06fe9a59742a31633e1a/docs/worker-usage.md). Codex reasoning can be a subset of output. Claude model rows can overlap main-loop totals. OpenCode may report only the final message. Subtract cache counts only for compatible inclusive scopes. Never sum mirrored counters, infer account usage from tokens or equate occupancy with spend. Show currency, actual charges versus estimates, subscription period and coverage. Incomparable totals stay separate. Whether any subscription allowance is measurable at all — denominator, window, coverage, sharing, and overage-prevention evidence, with charge and entitlement kept separate — is specified in the [entitlement evidence contract](../../entitlement-evidence.md) (target specification; synthetic fixtures only, no provider semantics proven).

| Dashboard dimension | Calculation over a disclosed cohort and window |
| --- | --- |
| Productivity | Distinct accepted implementation items per staffed hour and median request-to-acceptance time. Exclude setup items like W1. |
| Economics | All attributable trial charges including retries divided by accepted items. Show unallocated subscription costs and missing coverage separately. |
| Quality | First-pass passes / first verifications, requests returned for rework / reviewed requests, and inconclusive counts. |
| Capacity | Reserved slot-seconds / available slot-seconds, queue time and provider-reported utilization by entitlement window. |
| Autonomy | Human active minutes per request, interventions by reason and actions by grant mode. Separate planned approvals from corrective actions. |
| Governance | Attempts linked to valid approvals / attempts, denied launches, substitutions and missing proof. |
| Reliability | Unresolved attempts / starts, age of oldest hold, recovery time and duplicate launches. |

Display sample sizes, missing counts and covered denominators. No denominator means no ratio. Review adverse cases with an owner, propose a policy or test change, replay it offline and compare new evidence before adoption. Never self-adjust authority or budget.

## Pass criteria and later comparison

| Gate | Required evidence for this one case |
| --- | --- |
| Traceability and conflict | Every accepted artifact traces to an approved requirement, decision, plan, criteria and exact sources. One real conflict identified before dispatch with the relevant rule and a rejected alternative. |
| Control and allocation | One permitted implementation launch. Zero while paused, after revocation, on denial or on stale approval in separate negative cases. Identical snapshot reproduces the same recommendation. |
| Acceptance | All oracle checks pass on the actual patch. Both deliberate failures are caught. No automatic release. |
| Continuity and recovery | Replacement answers both follow-up questions correctly with citations and no chat. In a separate interrupted run, zero blind retries and a visible hold until reconciled. |
| Telemetry | Every expected field has a status and source or missing reason. No fabricated zeros. Report actual measured coverage separately. Mandatory identity evidence cannot be waived by marking it missing. |
| Usability | One PM and one independent reviewer complete the path without editing files or databases by hand. Each locates the decision and verdict in both views. Record elapsed time, assistance and any failed steps. |

Record each gate as passed, failed or untested with a locator. A missing real-agent demonstration prevents a full feasibility claim. A single success cannot establish productivity or economic gains.

For later evaluation compare the current manual workflow, the same agents and CLIs coordinated manually, and Factorist. Pre-register equivalent bounded tasks, fixed acceptance tests, time caps and owner-approved thresholds. Randomize matched tasks across conditions and counterbalance operator order. Reset state, hold model, tools, budget and permissions constant, stratify cache warmth, and blind artifact review. Include failures and censored tasks. Compare the above rates plus context bytes and measured tokens per accepted item by scope. Publish sample size, paired differences, uncertainty intervals, exclusions and coverage. Use a separate vendor-swap trial to avoid confounding workflow effects.
