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

| Decision | Protected authority | Required independent check | On missing or conflicting proof |
| --- | --- | --- | --- |
| Route and request cap | Approved plan revision, host capability registry | Exact host adapter identity, version, approved route and current enforcement scope | Zero invocations |
| Quota | Approved budget, pool and window policy | Captured window observations and local ledger at one decision point | No partial reservation |
| Resume | Scoped owner grant and durable latch origin | Current plan, window, competing stops, exposure and epoch | Keep affected latches |
| Observed execution | Host invocation journal and actual endpoint receipts | Attempt and operation correlation, separate event IDs | Keep unknown exposure |
| External usage and corrections | Pre-existing independently captured source row | Exact typed facts, subject and revision, original and replacement values | Unresolved, no settlement |
| Artifact and disclosure | Independent verifier, owner handoff approval, read grant | Exact artifact, snapshot, reader and time | No acceptance or read |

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

Use the repository's existing canonical serialization and digest
conventions. The following fields are logical requirements, not
mandatory public API names.

- Fact identity includes schema version, source authority,
  immutable source ID and revision, source content digest,
  record locator and record digest. Include the product,
  operation, attempt, work, account reference, scope, kind,
  validity interval and policy revision as applicable.
  Explicitly define which fields apply to each kind. Reject
  unexpected aliases, ambiguous normalization, missing required
  values and mismatched types.
- A trusted resolver takes a protected scope and an opaque
  reference. It resolves a unique source row, validates the
  revision and source digest, and returns the typed fields with
  provenance. A digest supplied alongside the same untrusted
  payload cannot establish provenance. Unsupported resolution,
  ambiguity, or source conflict yields a durable reason. A
  temporarily unavailable resolver never turns an unresolved
  record into a match.
- Compare all decision-bearing fields against the resolved row.
  For billing these include amount, unit, currency, status,
  account, model, timing, usage scope, covered window and
  launch or attempt linkage. Preserve exact arithmetic,
  measured zero, and unknown as separate cases. Keep full
  revision IDs. Neither release nor consumption can be inferred
  from a successful receipt.
- Internal facts resolve to the existing protected decision,
  admission, receipt, verification, and Contextist observation
  records. Resolve external launch and billing via independently
  captured rows. Document aliases and scope for all seven kinds.
  Reject orphan records and cross-attempt reuse. Collection
  remains possible while held.
- A correction references the original immutable digest,
  expected chain version, previous effective record, independent
  replacement source row, normalized change set, actor, reason
  and time. Derive corrected fields from the replacement row or
  require exact equality. The same snapshot of evidence cannot
  authorize two different replacement amounts. Revalidate the
  effective chain before settlement. A discrepancy after
  settlement freezes further business progress pending explicit
  disposition.
- Persist only necessary normalized fields, reasons, opaque
  references, digests and decisions in protected runtime
  storage. Keep raw evidence, operational identifiers,
  credentials and private reports outside Git and public output.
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
   covered windows and their common semantics. A Boolean flag
   is insufficient. Deduplicate local settlements using proved
   coverage and cutoff. Carry uncertain exposure over rollover.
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
