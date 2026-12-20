# Trust boundaries and evidence model (P12-TB)

Offline implementation design v1, based on `ac9df29eead3f8559dc4ba988c93eaf3506a493e`
(P12-AC12 merged). This document defines internal contracts and
acceptance tests for the TB01-TB11 chain (#168-#178). It grants
no trial authority. Issue #39 remains OPEN, BLOCKED and NO-GO.

## 1. Decisions

A grant answers who may request an action. A protected policy
determines its limits. The host controls whether an effect can
occur. An independent record substantiates what occurred. A
verifier determines whether the resulting artifact meets its
specification. None of these decisions substitutes for another.

Factorist retains its existing product services and the SQLite
transaction boundary. No new resident service, provider
transport, or component change is needed. The trusted base is
the owner-controlled host, its protected configuration and
storage, the clock, and the specific capture and enforcement
implementations installed by the host. Clients, worker outputs,
adapter metadata, correction requests, and text labels are
claims. Submitted IDs and digests are lookup hints until matched
to protected records.

An arbitrary in-process extension can perform its own I/O. A
Python wrapper cannot guarantee confinement. Only admit a
host-controlled implementation with exclusively mediated egress
or a separately verified, version-specific enforcement mechanism
covering every request. No such real integration is assumed.
Unknown or opaque paths stay held before invocation. The offline
positive control is a host-owned test double with an
independently counted delivery endpoint.

## 2. Authority and recording boundaries

| Decision | Protected authority | Required independent check | On missing or conflicting proof | Durable failure reasons (minimum) | Repair path |
| --- | --- | --- | --- | --- | --- |
| Route and request cap | Approved plan revision, host capability registry, and configured request cap (`max_requests_per_operation` in policy / proposed `config.max_auto_dispatch_per_plan`; or tighter cap) | Exact host adapter identity, version, approved route and current enforcement scope; host endpoint-oracle count at the delivery boundary | Zero invocations; no reservation consumed for a refused route | `unknown_enforcement`, `adapter_identity_mismatch`, `route_not_approved`, `cap_unproven`, `cap_exhausted` | Re-approve a fresh plan revision with a host-controlled mediated adapter bound to the same version/scope/cap; never infer enforcement from a declaration |
| Quota | Approved budget, pool and window policy | Captured window observations and local ledger at one decision point (same transaction) | No partial reservation; preserve existing reservations | `stale_evidence`, `ambiguous_sharing`, `missing_window_coverage`, `partial_coverage`, `insufficient_capacity`, `window_conflict` | Record a new independently captured observation that proves per-window coverage for the applicable windows, then re-admit; never widen by a Boolean flag alone |
| Resume | Scoped owner grant and durable latch origin | Current plan revision, window identity/generation, competing stops, exposure, epoch, and authority scope | Keep affected latches; no retry/send | `latch_origin_unbound`, `policy_revision_drift`, `window_generation_drift`, `active_stop`, `exposure_unknown`, `grant_scope_mismatch` | Explicit audited reauthorization that binds the latch origin (policy revision + window identity/generation + scope) or verified no-start reconciliation; then a fresh owner resume decision |
| Observed execution | Host invocation journal and actual endpoint receipts | Attempt and operation correlation, separate event IDs (decision/launch/invocation/arrival/refusal) | Keep unknown exposure; block release/auto-resend | `launch_identity_missing`, `outcome_unknown`, `activity_contradiction`, `duplicate_operation` | Verified no-start reconciliation for a proven no-arrival case only; otherwise preserve uncertainty and require explicit disposition |
| External usage and corrections | Pre-existing independently captured source row (host resolver) | Exact typed facts, subject and revision, original and replacement values, source content digest, cutoff | Unresolved, no settlement; no double-post | `resolver_unavailable`, `source_not_found`, `source_ambiguous`, `source_digest_mismatch`, `field_mismatch`, `cutoff_missing`, `version_drift` | Register/repair the independent source row (or provide a proven registered-source correction) then re-evaluate; never settle from caller-asserted values |
| Artifact and disclosure | Independent verifier, owner handoff approval, read grant | Exact artifact, snapshot, reader and time | No acceptance or read | `verification_missing`, `verification_failed`, `approval_missing`, `grant_scope_mismatch`, `snapshot_drift` | Fresh independent verification and/or a fresh owner approval plus scoped grant bound to the snapshot; acceptance remains a separate decision |

The durable reason is recorded with the decision row/result; the repair path is
the only allowed transition out of the hold for that decision.

The trusted capture path is distinct from the actor submitting
or correcting evidence. Use existing protected products and
roles where possible. For external facts, inject an offline
read-only evidence resolver supplied by the host, default
unavailable. Synthetic fixtures are prepared independently
before exercising the command. Do not expose a command that
promotes arbitrary caller data into trusted observations. An
operator may cite an observation but cannot attest to its own
correction by creating a source label. Preserve existing owner
roles. No second human or live source is required for offline
tests.

Repair paths are explicit per decision: re-approval of a fresh
plan revision (route/quota), authorized resume with a bound
latch origin (resume), verified no-start reconciliation
(observed execution), a proven registered-source correction
(external usage), and a fresh owner decision plus scoped grant
(artifact/disclosure). No repair path infers proof, grants new
rights silently, or converts a hold into a retry.

## 3. Fact contract

Use the repository's existing canonical serialization and digest conventions.
The following fields are logical requirements, not mandatory public API names.

### 3.1 Resolver and provenance

- The host injects a read-only evidence resolver; default is unavailable. The
  resolver takes (protected scope, opaque reference, expected kind) and returns
  either a typed fact or a durable unresolved reason (`resolver_unavailable`,
  `source_not_found`, `source_ambiguous`, `source_digest_mismatch`,
  `version_drift`, `field_mismatch`).
- Resolution flow: locate a unique source row by (kind, source authority,
  immutable source_id) within the protected scope; validate the immutable
  revision/version and source content digest; return typed fields plus
  provenance (`source_authority`, `source_id`, `source_revision`,
  `source_content_digest`, `resolver_id`, `resolved_at`). A digest supplied
  alongside the same untrusted caller payload cannot establish provenance.
- Unsupported resolution, ambiguity, digest mismatch, or source conflict yields
  a durable unresolved reason. A temporarily unavailable resolver never turns
  an unresolved record into a match and never authorizes settlement or retry.
- Comparison is field-by-field equality against the resolved row after
  canonical normalization. Decision-bearing fields differ by kind (below).
  Preserve exact arithmetic, measured zero, and unknown as separate cases.
  Keep full revision IDs (including SHA-256). Neither release nor consumption
  can be inferred from a successful receipt.

### 3.2 Per-kind scope, required equality fields, and cutoff

All kinds require: `kind`, `schema_version`, `claimed_attempt_id` (or the
kind's binding subject id), `source_authority`, `source_id`, `source_revision`,
`source_content_digest`, `observed_at`/`recorded_at` (canonical UTC), and
`scope` (opaque). `decided_at` is the command's pinned decision time.
Cutoff rule: an observation is usable only when its required time field is
present, canonical, <= `decided_at`, and within the kind's declared validity
window; missing/malformed/future cutoff => unresolved (`cutoff_missing` or
`stale_evidence`/kind-specific timing reason), never "unknown = ok". Version
drift means the pinned `source_revision`/digest no longer identifies the same
immutable row at evaluation/settlement time => hold (`version_drift`).

| Kind (existing evidence kind / internal fact) | Protected scope key (equality) | Required equality / join fields (minimum) | Cutoff / validity | Migration / alias rule |
| --- | --- | --- | --- | --- |
| `allocist_decision` (internal) | attempt_id + decision_id | decision_id, decision_digest, snapshot_digest, catalog_revision, selected_binding/model identity, approved account/scope, actor/grant; source=`allocist` | decision recorded_at <= admission decided_at; snapshot freshness per existing evidence-freshness contract | Legacy rows keep original digest/ids; missing source/provenance => unresolved, not inferred |
| `admission` / reservation (internal) | attempt_id + admission_id | admission_id, attempt_id, reservation_id, policy_revision, window ids/generations, approved scope/account, max_bound, actor/grant | admission decided_at is the pinned decision point; reservation window must contain decided_at | Legacy reservations keep original window keys/amounts; missing period/generation is not inferred |
| `external_launch` (independently captured) | attempt_id + launch_id + account/scope | launch_id, claimed_attempt_id==attempt_id, observed selector/account, scope, interval (started_at, ended_at), source=`external_launch`; join to admission selector/account and receipt launch id | started_at <= ended_at; launch interval must be inside billing window; reported_at if present must be >= started_at and <= decided_at | No raw external IDs in Git; fixtures use synthetic IDs. Missing attribution fields => `missing_attribution:<kind>` |
| `receipt_report` (internal/attested; source `delegist_receipt`) | attempt_id + receipt/report digest | receipt_id/digest, report_digest, launch_id, tree_digest, result/termination, source kind `receipt_report`/source `delegist_receipt`; report_digest must equal attempt.report_digest | receipt recorded after launch; completion is not acceptance | Legacy rows without source treated as missing_source (unresolved) |
| `artifact_verdict` (internal, independent verifier; source `independent_verification`) | attempt_id + verification_id | attempt_id, artifact/tree_digest, passed result, verifier identity, source kind `artifact_verdict`/source `independent_verification`; tree_digest must equal receipt tree_digest | verification recorded_at <= reconciliation decided_at; latest applicable verification for the same attempt/artifact | Failed/non-passing or missing verification => unresolved/blocked; never derived from receipt alone |
| `contextist_record` (internal; source `contextist`) | attempt_id + revision | attempt_id, head_revision, evidence refs/digests, source kind `contextist_record`/source `contextist`; revision must match context link | revision exists at decision time; drift after pin => version_drift | Legacy evidence refs preserved; missing revision/digest not guessed |
| `billing_line` (external, independently captured) | attempt_id + billing_id + account | billing_id, claimed_attempt_id, account, model (binding namespace), amount (integer >=0), currency/unit, status=measured, usage_scope=`whole_attempt`, window [start,end), reported_at, source=`provider_billing` | window well-formed and contains launch interval; reported_at <= decided_at and not before launch start (per existing contract); missing/non-integer timing => unresolved | Raw provider IDs/account refs stay outside Git. Corrections reference original immutable digest and a verified replacement row; no self-asserted amount |

Internal facts resolve to existing protected decision/admission/receipt/
verification/Contextist records. External launch and billing resolve via
independently captured rows through the host resolver. A record is valid only
for its bound subject; orphan records and cross-attempt reuse are rejected
(`cross_attempt_record:<kind>` / `orphan_billing`).

### 3.3 Corrections

A correction references the original immutable evidence digest, the expected
chain version, the previous effective record, an independent replacement source
row, the normalized change set, actor, reason, and time. Corrected
decision-bearing fields are derived from the verified replacement row or must be
exactly equal to it. The same evidence snapshot cannot authorize two different
replacement amounts. Revalidate the effective chain before settlement; a
discrepancy after settlement freezes further business progress pending explicit
disposition.

### 3.4 Endpoint oracle (independent delivery counter)

The endpoint oracle is a host-owned, append-only delivery counter at the fake
delivery boundary (test harness / host sink), distinct from the adapter under
test and not writable by it. It is the only source for "arrived/delivered"
counts in acceptance tests.

- Identity/binding: each count record binds `oracle_id` (harness identity),
  `adapter_id`, `adapter_version/cap_version`, `decision_id` (command), and
  `attempt_id`/`operation_id`.
- Correlation keys: `attempt_id` + `operation_id` + monotonic `sequence` are
  unique; launch/invocation/send-attempt/arrival/refusal are separate events.
- Count semantics: `delivered` is incremented only by the sink after the limit
  check accepts delivery; `refused` increments attempted/refused count only and
  never increments delivered. Counting happens at the endpoint, not from adapter
  return values.
- Durability/reopen: records are persisted in harness state (file/DB) and
  re-readable after process reopen; a crashed/partial run leaves either a durable
  delivered record or none, never a guessed one.
- Unavailable/ambiguous: if the oracle is missing, unreadable, duplicated for
  the same sequence, or contradictory, the outcome is `outcome_unknown` and no
  success/release/settlement may be inferred.

### 3.5 Storage and disclosure

Persist only necessary normalized fields, reasons, opaque references, digests
and decisions in protected runtime storage. Keep raw evidence, operational
identifiers, credentials and private reports outside Git and public output.
Never publish source content or internal session identifiers.

## 4. Transactions and lifecycle

1. Resolve evidence without holding a database write lock
   across external work. Pin an immutable result and revision.
   In the write transaction verify the current version, scope,
   applicable windows, cutoff and authority. On drift abort or
   recompute without dispatching. Use the same checks on replay
   without applying effects twice.
2. Reserve a slot and all windows atomically. Key each
   observation by pool, scope, unit and exact period. A shared
   observation needs independent evidence enumerating the
   covered windows and their common semantics. A Boolean
   `covers_all_windows` flag is insufficient (this amends the
   P12-AC04 contract in `docs/entitlement-evidence.md`, where
   the flag was previously accepted as proof; TB05/#172 makes
   per-window enumeration/proof required). Deduplicate local
   settlements using proved coverage and cutoff. Carry uncertain
   exposure over rollover.
3. Persist the latch origin when the stop is created, including
   policy revision, window identity, scope and generation.
   Inside one serialized resume decision re-read the approved
   policy, active period, authority, latches, caps and
   exposure. Permit a valid latch without a reservation. Hold
   unbound historical latches until an explicit audited
   reauthorization. Preserve independent stops. Resume never
   sends, retries or consumes an implementation grant.
4. Immediately before dispatch, authorize against current state
   and persist the decision identity. Serialize it with stop,
   overrun, resume and late-marker activity. No transaction
   spans adapter execution. Record launch, invocation, send
   attempt and confirmed endpoint arrival separately. Unknown
   is never zero. A crash after intent with no definitive
   outcome preserves exposure. No automatic resend, even if no
   receipt arrives.
5. Count delivery at the fake endpoint after the limit check.
   A refused request increments attempted count only. Reconcile
   verified no-start once, retain uncertainty on contradictory
   activity, and prevent both release and a conflicting late
   marker from succeeding as independent final decisions.
6. Recover settlement from durable evidence, keyed by logical
   attempt, effective fact version and disposition. Never post
   twice. A valid observed-only settlement may close financial
   exposure on failed work while business acceptance and retry
   remain blocked. Test interruptions before and after each
   durable boundary with a fresh store.
7. Legacy migration preserves original evidence, grants,
   unresolved balances and history. Do not infer proof from old
   labels, assign missing periods or grant new rights. Specify
   an authorized repair path, idempotent reopen and rejection
   of future schema versions.

## 5. Frozen acceptance vectors

`tests/fixtures/trust-boundary-vectors.json` freezes the
independent synthetic expectations for TB02-TB11 before the
behavior changes land. `tests/test_trust_boundary_vectors.py`
validates the fixture structure in CI and runs the runnable
probes: vectors whose expected behavior already holds are
asserted directly; vectors whose owning PR has not landed yet
are marked `expectedFailure` with the owning issue, so the
outstanding failure is explicit and turns green exactly when
the owning PR implements it. Expected outcomes are authored in
the fixture, never derived from the product decision under test.

## 6. Independent acceptance

Negative and positive examples are frozen before product
changes. An independent fixture author or host harness chooses
expected outcomes. Assert attempts, actual arrivals, balances,
latches, reason codes and authorization after reopening. Use
controlled ordering for concurrency. No sleeps as proof. Run
both orderings or document why a state is unreachable.

The original lifecycle and seven negative traces run after the
corrections. Fresh-reader citations, the 24-hour synthetic
ceiling, separate evaluation completion, and the original two
continuity questions are preserved. The original 40,
remediation 45, and AC 36 checklists stay distinct. Passing CI
or a coverage row is not final acceptance. Offline limitations
are reported separately from live prerequisites. Final
independent acceptance remains with Astra and the owner.
