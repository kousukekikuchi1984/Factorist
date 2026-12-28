# Readiness assessment for the limited live trial — NO-GO

**Decision: NO-GO.** Live evaluation under issue #39 is
**not authorized** and must not start.

## LR01 offline baseline

Reviewed 2026-12-28.

Astra cleared the offline reassessment of #216 at MD21 for the
[LR plan](p12-live-readiness.md). The operator must still treat all seven
live controls and all ten trial gates as blocked. The inventory records
what the repository proves. It makes no claim about the contents of any
private record. Keep personal decisions and evidence outside Git.

| Evidence scope | Revision or source | What it establishes |
| --- | --- | --- |
| Managing Factorist revision reviewed for LR01 | `3fd0a84fba1a7435ccdf2dbbb33e3b391825de89` (MD21) | [Main CI 52201607155](https://github.com/kousukekikuchi1984/Factorist/actions/runs/52201607155) passed 17/17 for this revision only. No trial candidate was selected. |
| Disposable target proposed in the [trial scenario](product/trial.md) | `57adbdc6992ee321625d9e90100f99367bf7f61c` | Only `scripts/validate_manifest.py` would be in scope. No attempt is authorized. |
| Components | [Candidate manifest](../workspace/manifest.json) and [compatibility registry](../workspace/compatibility.json) | The three full pins below still match the registry baseline at MD21. Historical probe run 49232274632 covers its listed probes only. No pin was promoted. |

### Live controls

Each row uses the MD21 managing revision above. The [RM13 matrix](p12-rm13-coverage-matrix.md)
and [evidence rules](evidence-rules.md) describe the earlier controls.
The [mediation audit](mediation-audit.md) tracks the later offline checks.
A role identifies who must supply proof, without naming a holder.

| Control | Live status | Offline observation at MD21 | Responsible role | Missing route-specific proof |
| --- | --- | --- | --- | --- |
| D1 | BLOCKED | An approved route binds the account. Missing authority denies admission. | Trial owner and billing owner | Approved account, policy and budget binding for each role |
| D2 | BLOCKED | Resource and binding checks reject selector, provider, account and model mismatches. | Operator | Exact enforceable destination, selector, model and variant on the intended client |
| D3 | BLOCKED | Discovery must agree with the catalog adapter and profile. | Operator | Pinned client build and observed discovery for the approved revision |
| D4 | BLOCKED | Missing or substituted identity prevents acceptance. Opaque routes are held before launch. | Independent trial reviewer | Independent observation of effective provider, account, model and variant, with exclusive mediation |
| D5 | BLOCKED | Seven attempt records reconcile offline. Separate request evidence binds start, arrival and one settlement. | Billing owner | Independent launch, arrival and usage records, attributable billing timing and positive proof of zero additional charge |
| D6 | BLOCKED | Dispatch checks a finite age bound using a fresh trusted reading. | Operator | Accepted clock source and maximum age for the actual environment |
| D7 | BLOCKED | Dispatch rejects stale or unavailable capacity. | Operator | Authorized availability source, current capacity and validity interval |

### Ten live gates

The [runbook checklist](limited-trial-runbook.md#pre-trial-gate-go--no-go)
defines the gates. All references in this table refer to the MD21 snapshot.
An unchecked gate blocks the trial. A completed [private decision record](trial-decision-record.md)
also requires separate live authorization.

| Gate | Decision | Status | Evidence at MD21 | Responsible role | Missing proof |
| --- | --- | --- | --- | --- | --- |
| 1 | Ownership | **NO-GO** | Blank role template | Trial owner | Named holders, authority, term, expiry and reachable approver |
| 2 | Budget | **NO-GO** | LR design limits additional spend to zero and caps requests | Billing owner | Approved account allowance, enforceable cap, warning and overage stop |
| 3 | Destination and data | **NO-GO** | Separate reasoning and coding roles in the plan | Data owner | Approved route, region, endpoint, exclusions and data classes for each role |
| 4 | Enforcement | **NO-GO** | Synthetic checks D1–D7 above | Trial owner and billing owner | Effective model and account enforcement on every used route, with unusable routes excluded |
| 5 | Credentials | **NO-GO** | Grant revocation simulated only | Credential custodian | Authorized short-lived scope, custody, expiry and confirmed revocation procedure |
| 6 | Retention | **NO-GO** | Template and evidence rules | Data owner | Approved retention periods, storage references outside Git and deletion responsibility |
| 7 | Stop and reconciliation | **NO-GO** | Stop order, exposure and settlement tested offline | Operator and trial owner | Recorded briefing, cadence, escalation and reconciliation agreement |
| 8 | Revision and CI | **NO-GO** (partial evidence) | MD21 push CI and matching component pins above | Trial owner | Signed revision set, matching compatibility evidence and fresh CI on those exact proposed commits |
| 9 | Operator rehearsal | **NO-GO** | Automated recovery and synthetic lifecycle tests | Designated operator | Personal shutdown and recovery rehearsal with recorded outcomes |
| 10 | Risk | **NO-GO** | Runbook lists open questions | Trial owner | Explicit acceptance of residual risk or recorded scope reduction |

## Historical P12-A–E assessment (baseline of 2026-12-15)

The following assessment records the P12-D baseline. Its implementation,
owner and CI statements describe that checkpoint. Use the LR01 tables above
for the current inventory.

This assessment consolidates the
offline preparation steps P12-A (#51), P12-B (#52), P12-C (#53),
and P12-D (#54) into the ten pre-trial gates of the
[runbook](limited-trial-runbook.md). Completing the preparation
sequence closes preparation only; it grants nothing. Issue #39
remains **OPEN and blocked**: no live walkthrough, grant,
deployment, release, or automatic transition has occurred or is
authorized by this document. Every offline check passing would
still leave this assessment at NO-GO while any gate below is
unchecked.

### Revision basis

| Item | Revision / reference |
| --- | --- |
| Factorist `main` at assessment start | `6bc3407b8308499a9404fa3e326d29580c1afd17` (P12-D merged, PR #59) |
| This assessment's own PR head | Recorded in the PR body with its check results; an earlier run is never cited as proof for a changed revision |
| Delegist (pinned, sha256) | `fafc9aabac3a890d990171e2d7a3becee2d7a40d447a06fe9a59742a31633e1a` |
| Allocist (pinned) | `891abe31e53b21dc17904e3a9c2707d5ab9d2d12` |
| Contextist (pinned) | `9f16babe48b06df74608a25d75dcba05d53d1bf5` |
| Compatibility baseline | `baseline` in `workspace/compatibility.json` — same three component pins; probe-scope evidence run 49232274632 (historical; not proof for the current Factorist revision) |
| Disposable trial target (proposed, unapproved) | `57adbdc6992ee321625d9e90100f99367bf7f61c`, one supervised attempt on `scripts/validate_manifest.py` only |
| Latest `main` CI at assessment start | Run 49417397183 on `6bc3407…`: 17/17 jobs success |

Changes since the P11 rehearsal (`f482d3f…`) are exactly P12-A
(decision-record template), P12-B (gap assessment), P12-C
(evidence rules + tests), and P12-D (operator walkthrough + gap
tests): documentation and offline tests only, no product runtime
behavior changes. The post-merge `main` CI result for this
assessment's own merge is reported after the fact and likewise
never retroactively cited for other revisions.

### The ten gates

| # | Gate | Status | Evidence (revision / reference) | Owner role | Missing proof | Next action |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | Ownership filled; approver named | **NO-GO** | Template exists (`trial-decision-record.md`, P12-A @ `13648c7`); all holders `<pending>` | Trial owner | Named holders, terms, expiry, outside-Git record | Owner completes the template outside Git |
| 2 | Budget cap, alert, billing owner | **NO-GO** | Template fields exist; values `<pending>`. Product has a plan-budget-mismatch admission check only | Billing owner | Cap/alert amounts, currency, subscription allowance | Billing owner records values + overage stop |
| 3 | Destinations/data classes approved | **NO-GO** | No route selected anywhere (P12-B: routes unresolved) | Data owner | Provider/region/endpoint/exact models, data classes | Owner selects routes or trial does not run |
| 4 | Model/account enforcement verified (or route excluded) | **NO-GO** | [Evidence rules](evidence-rules.md) D1–D7 are open blockers; no route proves enforcement | Trial owner + billing owner | Mandatory-evidence proof per route, or explicit exclusion | Prove per-route enforcement, or descope |
| 5 | Credentials issued short-lived; revocation confirmed | **NO-GO** | None issued (by design); revocation only simulated via grants (P12-D S11) | Credential custodian | Custodian, custody/rotation, revocation drill with real (trial-scoped) credentials | Custodian procedure recorded; live issuance only after GO |
| 6 | Retention terms + evidence locations | **NO-GO** | Retention fields `<pending>` in template | Data owner | Period, deletion owner, outside-Git evidence locations | Data owner records terms before any evidence exists |
| 7 | Stop conditions briefed; reconciliation agreed | **NO-GO** | Stop/reconciliation rules documented (evidence rules, walkthrough §5–§6) but not briefed or agreed in a signed record | Operator + trial owner | Briefing + agreement record with expiry | Operator briefing after gates 1–6 exist to brief from |
| 8 | Offline CI green on exact commits; baseline matches | **NO-GO** (partial evidence) | `main` `6bc3407…` run 49417397183: 17/17 success; baseline pins equal manifest pins. **Not** sufficient: the exact proposed trial commits are not yet recorded in a signed decision, baseline evidence is a historical probe run, this PR's head CI is recorded in its PR body, and its merged-main CI will be reported there after merge — each is a separate result for its own revision | Trial owner | Signed record naming exact commits, then a fresh green re-run on those commits | After gate 1: name commits, re-run CI, confirm baseline |
| 9 | Walkthrough rehearsed by the trial operator | **NO-GO** | Automated S1–S14 evidence exists (P12-D @ `6bc3407`); attestation §7 is `<pending>` | Operator | The designated operator personally performing §3–§6 and attesting outside Git | Operator rehearsal with synthetic data |
| 10 | Open questions accepted as risk (or scope reduced) | **NO-GO** | Runbook open questions remain open; feasibility/usability/economic benefit untested | Trial owner | Written acceptance, or a reduced scope excluding them | Owner decision recorded in the private record |

### Separation of evidence kinds

- **Offline passes** (proven at the revisions above): full unit
  suite and CI (17 jobs on `6bc3407…`), P05 admission, P06
  isolated attempt, P07 stop/reconcile, P08 verification/acceptance,
  P11 rehearsal — all with real pinned CLIs driven by mock ACP and
  scripted reasoning.
- **Simulated controls** (present only as stand-ins): mock ACP
  peer and its synthetic patches, scripted reasoning participant,
  mapping-file principals, grant revocation as credential-revocation
  simulation, synthetic billing route-block (record 7). Copy-based
  isolation and same-OS-user execution are real mechanisms with
  simulated boundaries (see gap assessment).
- **Untested facts**: live-agent feasibility, human usability of
  speaking/operating views, economic benefit, per-route model/account
  enforcement, provider billing/quota/latency, client entry-point
  behavior, egress and OS-user separation in a real deployment.
- **Decisions reserved for humans**: every gate's owner approval
  above, the final go/no-go itself, and acceptance of residual risk.
  No automated check in this repository can supply these, and the
  development review of preparation PRs is a separate function
  that never substitutes for them.

### Manual negative test (unchecked gate blocks)

Tabletop procedure, performed against the decision-record template
at `6bc3407…` with the inputs below; expected result is NO-GO at
the first unchecked gate, regardless of later gates:

1. Prepare a copy of the decision record outside Git. Fill gates
   1–3 and 5–8 hypothetically; leave **gate 9 attestation**
   `<pending>` and **gate 4 enforcement** unproven.
2. Walk the runbook checklist in order. **Gate 4 fails first**
   (no route proves exact model/account enforcement; observation-only
   routes are excluded): stop. Even if gate 4 were waived
   hypothetically, gate 9 would fail next (no operator attestation).
3. Outcome: **NO-GO — correctly blocked.** No dispatch path is
   entered from the checklist; anything not explicitly checked
   stops the sequence.

Product-level analogues (automated, same principle): a paused
product admits nothing (P12-D S1 test) and a revoked grant admits
nothing with zero Allocist calls (S11). Honest limit: the trial
gate itself is a human checklist — no product code converts this
NO-GO into a dispatch prevention, which is exactly why the
decision must be recorded and respected outside Git.

### Decision record

The private template is
[trial decision record](trial-decision-record.md): scope (one
supervised attempt, `scripts/validate_manifest.py` only, in the
disposable `57adbdc…` copy), expiry, stop conditions, roles,
routes, budget, retention, and credential custody — all
`<pending>`. The signed, filled copy must live **outside Git**;
only redacted evidence references belong in this repository. This
assessment intentionally does not fill it.

### Unresolved decisions (summary for the owner)

1. Named role holders with terms/expiry — including the trial-side
   independent reviewer, whose walkthrough is still outstanding
   (the development review of preparation PRs does not count) (gate 1).
2. Hard cap, alert threshold, currency, subscription allowance (2).
3. Providers, regions, endpoints, exact models, account references,
   permitted data classes (3).
4. Per-route enforcement proof or route exclusion; D1–D7 handling
   (4).
5. Credential custody, rotation, revocation drill (5).
6. Retention period, deletion owner, evidence locations (6).
7. Stop-condition briefing and reconciliation agreement (7).
8. Exact trial commits named, then fresh CI + baseline confirmation
   (8).
9. Designated operator's personal rehearsal and attestation (9).
10. Written acceptance of the runbook's open questions as risk, or
    a reduced scope (10).

### Historical conclusion

**NO-GO for the live trial.** Issue #39 remains open and blocked;
preparation (P12-A–E) is complete as documentation-and-tests work
only. The next step is a human one outside this repository: the
trial owner completes the private decision record (gates 1–10) or
the trial stays declined. No live walkthrough, grant, deployment,
release, or automatic transition follows from this assessment.
