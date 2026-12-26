# P12-LR — Offline preparation for a limited trial

Owner-approved planning scope. **Issue #39 remains OPEN / BLOCKED / NO-GO.**
This design authorizes offline work only. A merged design, a green build,
a route assessment and an operator rehearsal each confer zero live authority.

## Scope and baseline

The historical MD07 baseline is `555095e6ce4fd924e6c4f86bafddf20dc409841b`.
The [mediation audit](mediation-audit.md) recorded 37 offline claims and
53 unique methods. Preserve that evidence and its limitations. Follow the
[workspace pins](../workspace/manifest.json), including Delegist SHA-256,
and keep the candidate status, F01–F12 and component independence intact.

Investigate an isolated local LLM route first using source inspection and
scripted peers only. No inference, account discovery against a live system,
credentials, provider traffic, listener, tunnel, billing, publication or
deployment. Keep live paths out of this workspace and CI. Use fictional
identities, synthetic clocks, disposable stores and offline fixtures.
A local runtime also needs separate authorization before actual inference.

The future [trial scenario](product/trial.md) remains one supervised
implementation attempt on a disposable copy of Factorist at
`57adbdc6992ee321625d9e90100f99367bf7f61c`. Only
`scripts/validate_manifest.py` may change there. Preserve full 40/64-character
identities. Keep the manager, pinned sources and independent oracle outside
the worker boundary. No push of the patch, fallback, automatic retry or release.
Separate reasoning and coding route approvals. Additional spending limit zero.
At most 100 request slots with one warning at 80 if reached, subject to
tighter authorized limits. One attempt can contain multiple requests.
Expiry is exclusive at the earlier of approval plus 24 hours and completion.
Follow the [mediation contract](mediation-contract.md) for stop and recovery.

### Blocking dependencies discovered after MD07

MD07 is insufficient for readiness. Resolve the existing series in order:
#212 (legal transitions), #213 (durable send-start), #214 (unresolved
exposure), #215 (independent provenance), #216 (independent re-audit).
Keep LR01–LR09 queued until all five have passed their own gates, including
exact merged-main push CI, and the re-audit has no open blocking finding.
Use the resulting reviewed revision for LR01. Repeat the design review
on the current base if it changes. This plan does not authorize work
outside the LR series or supersede any prior stop for Astra review.

## Evidence model

Identify a claim by route role, route revision, component pins, client build,
policy digest and control ID. Record the evidence source, responsible role,
command or sanitized reference, observation time, expiry, expected and
observed outcome, residual gap and disposition. Track implementation,
offline proof and live proof separately. Unknown, stale, contradictory,
missing or unsupported mandatory evidence blocks the route. Never infer a
zero charge from a missing bill or a free label. A scope exclusion needs
a recorded owner decision and cannot waive a mandatory property of a used route.

| Control | Offline check | Evidence still needed for the real route |
| --- | --- | --- |
| D1 | Protected plan binding overrides hints, absent authority denies | Approved account binding and budget owner |
| D2 | Cross-check provider, resource, account, model, selector and variant | Effective destination and exact selectable identity |
| D3 | Discovery matches catalog and approved profile | Pinned client build and observed runtime discovery |
| D4 | Missing mandatory identity denies before launch, substitution holds after execution | Independent effective model, variant, provider and account observations |
| D5 | Seven-record join, request arrivals and exactly-once settlement | Independent launch and billing sources with attributable timing and measured zero |
| D6 | Finite operator age bound and fresh trusted clock | Approved clock and maximum age for that environment |
| D7 | Ready capacity and unexpired evidence rechecked at dispatch | Authorized availability sources and validity periods |

Use [evidence rules](evidence-rules.md) and [billing reconciliation](billing-reconciliation.md).
Preserve the seven attempt records separately from request-level settlement.
A sender return does not prove arrival. Settlement never grants artifact
acceptance or settles the allowance reservation.

## Serial delivery and decision points

One existing LR issue per step and one focused English PR per issue.
Use the latest successfully integrated main for each successor.

| Step | Output | Exit condition |
| --- | --- | --- |
| LR01 | Current D1–D7 and ten-gate inventory | Historical claims separated from current evidence |
| LR02 | Role-specific capability matrix for pinned clients | Every capability backed by a reference or marked unknown |
| LR03 | Offline eligibility decision table and executable fixtures | All unsupported routes denied with zero launches |
| LR04 | Mock-peer compatibility report | Real pinned CLI observations separated from synthetic doubles |
| LR05 | Identity evidence tests | Unsupported and substituted identities fail at the right stage |
| LR06 | Usage and billing tests | Unknown exposure stays held and zero needs positive proof |
| LR07 | Isolation, time and stop tests | No boundary violation or implicit restart |
| LR08 | End-to-end failure rehearsal | Traceable recovery, revocation simulation and handoff |
| LR09 | Independent readiness audit | Complete claim map, gaps and owner decision packet |

After LR03, return to Astra if no plausible mediated candidate exists or
a new interface, policy, pin or component change is necessary. Do not
invent a route to advance. The existing opaque Delegist path must remain
denied with `fanout_unenforceable`. A synthetic reference demonstrates
the contract only. Real destination enforcement requires evidence of
exclusive mediation beyond the host. Separate component proposals require
their own approval. LR04 must stop on any newly discovered design blocker.

For the design PR and each LR PR, require independent read-only APPROVE
and successful required PR checks on the same current full head SHA.
Recheck the base, refresh stale branches and repeat gates after changes.
Use guarded squash merge. Use a non-closing issue reference. Confirm the
exact squash SHA has successful main push CI before recording evidence,
manually closing the LR issue and starting its successor. No skipped,
cancelled, failed or absent required checks count. Stop after LR09 for Astra.

## Owner decision packet and hard stop

Use the [decision template](trial-decision-record.md), [ten gates](readiness-assessment.md)
and [runbook](limited-trial-runbook.md). Assign owner, operator, approver,
credential custodian, billing and data owners, PM, independent trial reviewer
and replacement actor outside Git. Record authority, scope, exact revisions,
expiry, destinations, data classes, retention and deletion, budget and
revocation procedures, stop briefing and operator rehearsal. Development
review cannot substitute for trial approval. Keep private evidence outside Git.

Before a future trial, require offline readiness, eligible approved routes,
all ten gates, fresh exact-revision CI, Astra assessment and separate recorded
owner and environment authorization. Evidence obtainable only after execution
needs a proven collection and reconciliation path before authorization.
An uncertain effect or policy violation stops further work. Reconcile,
revoke access and obtain independent artifact verification, PM walkthrough
and handoff evidence before any acceptance decision. If evidence is missing,
preserve the hold. Any later #39 evaluation PR is documentation-only.
No LR issue changes #39, performs a trial or promotes a release.
