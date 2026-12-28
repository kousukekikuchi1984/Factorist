# Trial decision record (template)

This template collects the owner decisions required before any live
trial under issue #39. **It is not an authorization.** A completed
copy of this record must be kept outside Git (no personal data,
account identifiers, credentials, raw logs, prompts, or report
bodies belong in this repository); only a redacted summary or
evidence references may be linked from GitHub. Missing, expired, or
placeholder values keep the trial at **NO-GO**.

For offline preparation, consult the [LR plan](p12-live-readiness.md)
and [current gate inventory](readiness-assessment.md#ten-live-gates).
The historical revisions below do not select a trial candidate.

Managing revision at template creation: Factorist `main`
`f482d3f24190e8bd92c1837f3118985a3ca8c727` (P11 merged, PR #50).
Pinned components (from `workspace/manifest.json`, candidate
tracking — not a promotion):

| Component | Pinned commit | Object format |
| --- | --- | --- |
| Delegist | `fafc9aabac3a890d990171e2d7a3becee2d7a40d447a06fe9a59742a31633e1a` | sha256 |
| Allocist | `891abe31e53b21dc17904e3a9c2707d5ab9d2d12` | sha1 |
| Contextist | `9f16babe48b06df74608a25d75dcba05d53d1bf5` | sha1 |

Disposable trial target (separate from the managing checkout):
Factorist commit `57adbdc6992ee321625d9e90100f99367bf7f61c`. The
managing checkout, pinned component sources, and verification
oracle all stay outside the worker's write boundary. The
proposed trial is limited to **one supervised implementation
attempt** affecting only `scripts/validate_manifest.py` in that
disposable copy. No automatic retry, no publication, no release.

## Roles and decision authority

Names live outside Git; record only role labels and evidence
references (ticket/message IDs, timestamps) here.

| Role | Responsibility | Decision authority | Holder (outside Git) | Assignment term (review date) |
| --- | --- | --- | --- | --- |
| Trial owner | Go/no-go, scope | Final trial decision | `<pending>` | `<pending>` |
| Operator | Dispatch, stop conditions, shutdown | Pause/stop execution | `<pending>` | `<pending>` |
| Approver | Scope changes, retry after unresolved | Approve/reject retries — only after confirmed never-started plus fresh authorization; scope never widens past the one-file/one-attempt limit without a new decision | `<pending>` | `<pending>` |
| Credential custodian | Issue/rotate/revoke trial credentials | Revoke access | `<pending>` | `<pending>` |
| Billing owner | Budget cap, charge reconciliation | Spend approval | `<pending>` | `<pending>` |
| Data owner | Data classes, destinations, retention | Data approval | `<pending>` | `<pending>` |
| PM | Requirement intent, business acceptance input | Propose requirements | `<pending>` | `<pending>` |
| Independent reviewer | Walkthrough and gate judgement | Recommend go/no-go (advisory to owner) | `<pending>` | `<pending>` |
| Replacement actor | Post-handoff explanation from records | None (read-only) | `<pending>` | `<pending>` |

The **development reviewer** (the read-only review function for
preparation PRs in this repository, recorded per PR) is a separate
function from the trial verifier and trial participants;
development-review approval never substitutes for a trial decision,
and trial data must never be sent to the development reviewer.

Decision rules:

- Authorization expires at `<expiry date/time>`; after expiry the
  trial is NO-GO until renewed in writing.
- Every decision records: decider role, timestamp, scope bound
  (revisions/digests), and an evidence reference kept outside Git.
- Proposals (agent output, chats, this template) are not approvals.
  Only recorded decisions by the named authority count.

Decision log (append-only; evidence itself stays outside Git):

| Role | Decision | Timestamp | Scope bound (revisions/digests) | Evidence reference |
| --- | --- | --- | --- | --- |
| `<role>` | `<approve/reject/no-go>` | `<pending>` | `<pending>` | `<outside-Git reference>` |

## Routes, data, and budget

Reasoning and coding routes are authorized **separately**; approval
of one implies nothing about the other.

| Field | Reasoning route | Coding route |
| --- | --- | --- |
| Provider / organization | `<pending>` | `<pending>` |
| Region / endpoint | `<pending>` | `<pending>` |
| Model (exact ID) | `<pending>` | `<pending>` |
| Billing account reference | `<pending>` | `<pending>` |
| Currency | `<pending>` | `<pending>` |
| Data classes permitted | `<pending>` | `<pending>` |

Budget (single trial envelope):

- Hard cap: `<pending amount + currency>` — dispatch stops at the cap.
- Alert threshold: `<pending>` — operator is notified and the owner decides whether to continue.
- Subscription allowance: `<pending — amount/period, or "none">`.
- Overage stop: automatic halt at cap; exceeding it needs a fresh
  written billing-owner approval. No silent retry, no paid fallback.

Effective-model and billing-account enforcement per route:
`<pending — how exact model/account are enforced, not merely observed; routes that cannot enforce are excluded>`.

## Retention and credentials

- Evidence retained per attempt (digests/links only): `<pending location outside Git>`.
- Retention period: `<pending>`; deletion owner: `<pending>`.
  Expired evidence counts as unverified, never as passing.
- Credential custody: `<pending — issuer/tooling, storage location outside Git>`.
- Rotation: `<pending cadence/triggers>`. Revocation: custodian
  revokes at the source, operator confirms without inference,
  records time/actor/method; outstanding reservations are
  reconciled before any reissue.

## Stop and reconciliation commitments

- Stop conditions from the runbook are accepted verbatim:
  `<pending — owner initials/date or recorded decision reference>`.
- Reconciliation cadence: after every attempt, matching Allocist
  decision, admission/reservation, outside-host launch evidence,
  receipt/report, independent verdict, Contextist record, and
  billing line. Unmatched items stop the trial.
- Shutdown owner and recovery owner: `<pending>`.

## Unresolved choices for the owner

1. Name every role holder above (outside Git) and their terms.
2. Choose reasoning and coding providers, regions, endpoints, exact models, and account references.
3. Prove effective-model/account enforcement per route, or exclude the route.
4. Set the hard cap, alert threshold, and subscription allowance; confirm the currency.
5. Approve permitted data classes and retention period; name the deletion owner.
6. Confirm credential custody, rotation cadence, and the revocation drill.
7. Accept stop conditions and the reconciliation cadence in writing.
8. Set the authorization expiry date and the renewal process.
9. Confirm the execution environment is approved and isolated from this workspace's provider prohibition.
10. Record the final go/no-go decision with evidence references.
11. Re-run offline CI green on the exact proposed commits and confirm the compatibility baseline still matches them; re-confirm managing revision, pins, and target at decision time.
12. Explicitly accept the runbook's open questions as risk, or reduce the trial scope to exclude them.

## Synthetic example (NOT an approval)

Fictional values illustrating a complete-looking record. Nothing
here authorizes anything.

| Field | Synthetic value |
| --- | --- |
| Trial owner | `synthetic-owner` (role label only) |
| Reasoning route | provider `synthetic-org`, region `synthetic-region-1`, model `synthetic-reasoner-1`, account ref `billing-ref-synthetic` |
| Coding route | provider `synthetic-org`, region `synthetic-region-1`, model `synthetic-coder-1`, account ref `billing-ref-synthetic` |
| Data classes | synthetic/public only |
| Hard cap / alert | `100 USD` / `80 USD` |
| Subscription allowance | `50 USD/month (synthetic)` |
| Retention | 30 days, deletion owner `synthetic-data-owner` |
| Expiry | `<date>` (still to be set — even this example is incomplete without it) |

Even this synthetic example remains NO-GO until expiry, named
holders, and enforcement evidence are recorded by real owners.

## Incomplete example (blocking)

| Field | Value | Effect |
| --- | --- | --- |
| Hard cap | `<pending>` | NO-GO: spend is unbounded |
| Coding model | `synthetic-coder-1` | unresolved until owner-approved |
| Credential custody | `<pending>` | NO-GO: no revocation path |
| Authorization expiry | *(absent)* | NO-GO: no expiry means authorization could remain valid indefinitely |
| Authorization expiry (elapsed) | `2020-01-01` (synthetic, in the past) | NO-GO: expired authority blocks exactly like a missing one |

Any single missing or expired row keeps the whole trial at NO-GO,
regardless of how complete the rest looks.

## Cross-check against the runbook

| Runbook heading | Recorded in |
| --- | --- |
| Ownership | Roles and decision authority |
| Budget | Routes, data, and budget |
| Destinations | Routes table (provider/region/endpoint/data classes) |
| Effective model and billing account checks | Routes table + enforcement line |
| Retention | Retention and credentials |
| Stop conditions | Stop and reconciliation commitments |
| Credential revocation | Retention and credentials |
| Reconciliation | Stop and reconciliation commitments |
| Shutdown and recovery walkthrough | Rehearsed offline in P11; operator rehearsal owner named under Stop commitments |
| Pre-trial gate (go / no-go) | Unresolved choices 1–12 must all close before go (11 = exact-commit CI + baseline match, 12 = open questions accepted or scoped out) |
