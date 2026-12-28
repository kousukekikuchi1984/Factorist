# P12 mediation audit — MD21 reassessment (offline, NO-GO for live)

This report reassesses the MD07 evidence map after MD08–MD11
(#212–#215), AST-MD-05 through AST-MD-08 after MD13–MD15
(#232–#234), and AST-MD-05 through AST-MD-10 after MD16–MD18
(#238–#240). It is an **offline/synthetic** evidence audit only.
No live trial was run. #39 remains OPEN / BLOCKED / NO-GO.
D1–D7 remain unproved for live use. Nothing here authorizes a
live trial, a real client/provider call, or a trial-candidate
change.

## LR01 evidence history — 2026-12-28

The [LR plan](p12-live-readiness.md) uses the [readiness inventory](readiness-assessment.md#lr01-offline-baseline).
The MD07 counts belong to its historical fixture. Later audits retain the
original IDs while strengthening the evidence required for those IDs.

| Snapshot | Entries | Unique mapped methods | Change in scope |
| --- | --- | --- | --- |
| MD07 `555095e6ce4fd924e6c4f86bafddf20dc409841b` | 37 | 53 | Original offline lifecycle and opaque-route controls |
| MD12 `ad0eafd281dc0d1265a7503e7e6f09bda9abc9b2` | 53 | 83 | Added 16 claims for protected start, durable exposure and provenance, including AST-MD-05/06 |
| MD21 `3fd0a84fba1a7435ccdf2dbbb33e3b391825de89` | 87 | 106 | Added 34 claims since MD12. Required observations now bind to designated methods in each responsible entry. |

Reproduce each row from the repository root by setting `rev` to its full SHA.

```sh
git show "${rev}:tests/fixtures/mediation-coverage-map.json" |
  python3 -c 'import json,sys; rows=json.load(sys.stdin)["entries"]; print(len(rows),len({t for r in rows for t in r["test_ids"]}))'
```

The counts describe mappings. Run the audit below to verify execution on
the checked-out revision. No snapshot proves live route eligibility.

## MD07 baseline (preserved, immutable evidence)

The 37 MD07 entries (MD01-V1..V17, MD01–MD06 AC1..AC3,
MD07-E2E, MD07-REAL-ADAPTER) remain present in
`tests/fixtures/mediation-coverage-map.json` with the same IDs and
`proved_offline` classification. No MD07 classification was changed.
MD08–MD11 hardened the producer/consumer/reader/provenance
boundaries behind those claims; the MD07 entries remain valid as
offline evidence for their original scoped claims and their
residual limits still name what remains outside offline proof.

## MD08–MD11 reassessment

New mandatory entries (16) were added without mutating the MD07
baseline: AST-MD-05, AST-MD-06, MD08-AC1..AC4, MD09-AC1..AC3,
MD10-AC1..AC3, MD11-AC1..AC4. Each maps to discoverable methods,
reachable assertion refs, observed outcomes, and an explicit
residual limit.

- AST-MD-05 / MD08 / MD09: bookkeeping activation cannot mint a
  send permit; arrival/settlement/closure require durable scoped
  send-start evidence. Historical inconsistent rows are preserved
  for diagnosis but cannot authorize new settlement/closure.
- AST-MD-06 / MD10: unresolved delivery/exposure is derived from
  durable start/return/arrival/release history; mutable labels or
  settled rewinds cannot clear or reauthorize. A legitimate
  verified release still resolves the matching non-start case.
- MD11: requester alone cannot manufacture arrival/billing facts;
  provenance is verified at record and at reconcile point of use
  (synthetic endpoint/billing resolver facts, exact scope/fields/
  timing). Missing/mismatched/unavailable provenance fails closed.

## MD13–MD15 reassessment (AST-MD-05..AST-MD-08)

Fourteen mandatory entries were added without changing any of
the 53 MD12 entry identities or classifications: AST-MD-07,
AST-MD-08, MD13-AC1..AC4, MD14-AC1..AC4, MD15-AC1..AC4.

- AST-MD-07 / MD13: delivery uncertainty resolves only on
  verified arrival evidence (committed start, ordered
  `arrival_recorded` event, point-of-use provenance incl.
  resolver cutoff). Row-only/stale/conflicting/unavailable
  historical arrivals keep `unresolved_delivery` and block
  allocation/begin/resume/recovery/closure with no new starts;
  valid delayed arrival and verified non-start release positive
  controls retained; confirmed arrival without return keeps
  `unresolved_exposure`.
- Entry evidence completeness (MD16): an entry must cite at
  least one complete observation-bearing assertion, and every
  mapped method must execute one; structural `assertRaises`
  context alone, empty reference lists, and mixed entries where
  a method reaches only structural context are rejected with
  entry+method attribution. MD19 additionally rejects duplicate
  test IDs within a single entry (cross-entry reuse remains
  valid) and enforces independently pinned mandatory
  observations (`tb_audit.MANDATORY_OBSERVATIONS`): critical
  stop-first/begin-first, exposure, invalid-arrival and
  single-settlement observations must be both cited by their
  entry and executed by their designated method. (The separate MD05-AC1 scheduling
  determinism defect, AST-MD-10, is handled in MD17 by forced
  stop-first/begin-first threaded evidence plus an unconditional
  race-method observation in MD05-AC1/AC2 mappings.)
- AST-MD-08 / MD14: assertion refs are validated against traced
  execution of each entry's own mapped methods (complete
  specific assertions only; per-method observation binding).
  The exact AST-MD-05 sibling substitution, generic-prefix
  truncations, removed mandatory entries, deleted cases,
  unreachable helper branches, substituted observations and
  contradictory results are rejected through the same validator;
  the clean map passes. Ref corrections made under traced
  validation are traced in fixture residual limits.
- MD15: fresh synthetic replays of AST-MD-05 (bookkeeping
  without start), AST-MD-06 (rewound return-only delivery),
  AST-MD-07 (row-only historical arrival) and AST-MD-08
  (corrupt-map rejection), plus a fresh-reader lifecycle across
  two reopens (stop/start, delayed evidence, correction, single
  settlement, verified release, closure) and slot-cap (101st
  allocation refused, warning at 80) / expiry refusals — each
  with exact counts, balances and denial reasons. Historical
  vulnerable-baseline outcomes are recorded in the MD13/MD14
  PR histories; current evidence is the traced audit run on
  the final head. No product defect outside audit scope was
  found; no blocker is waived.

## MD16–MD18 reassessment (AST-MD-05..AST-MD-10)

Fourteen mandatory entries were added (AST-MD-09, AST-MD-10,
MD16-AC1..AC4, MD17-AC1..AC4, MD18-AC1..AC4), bringing the map
to 81 entries. Against the MD15 baseline fixture
(`0992731...`, 67 entries): no entry was removed; the only
changed baseline entries are MD05-AC1/MD05-AC2 (MD17 test-id,
ref and residual updates for deterministic ordering evidence —
identities and classifications unchanged); all other baseline
entry contents are unchanged. MD16 changed no fixture entries
(validator + regression only).

- AST-MD-09 / MD16: structural-only and empty assertion
  references fail closed with entry+method attribution; mixed
  entries naming a method that reaches no observation are
  rejected. Clean evidence passes the same validator.
- AST-MD-10 / MD17: stop-first and begin-first orderings are
  forced deterministically (threading.Event synchronization,
  separate store connections, synthetic sink, worker errors
  recorded). Stop-first: `stop_active`, zero starts, zero
  crossings. Begin-first: one start before stop, one crossing,
  later attempts denied. MD05-AC1/AC2 cite both orderings plus
  an unconditional race observation, so clean validation is
  schedule-independent. The free-running race test is preserved.
- AST-MD-05..08 / MD15 replays remain mapped and green
  (bookkeeping without start, rewound labels, row-only
  historical arrivals incl. provenance loss/future cutoff,
  unreachable-sibling substitution), now also covered by the
  MD18 corrupt-copy matrix: missing mandatory entry, missing
  method, unreachable sibling/branch, generic prefix,
  truncated ref, wrong observation, structural-only, empty,
  mixed-method and missing-ordering-observation copies each
  fail for their intended attributed reason; the reached-helper
  positive control passes.

## MD20 final bounded reassessment (AST-MD-05..AST-MD-12)

Six mandatory entries were added (AST-MD-11, AST-MD-12,
MD20-AC1..AC4), bringing the map to 87 entries. Against the
MD18 baseline fixture (`e541210...`, 81 entries): no entry was
removed; changed existing entries were MD05-AC1, MD06-AC3 and
AST-MD-10 (MD05-AC2 was unchanged in that comparison;
MD05-AC1/AST-MD-10 reflect MD17 deterministic-evidence
remapping, MD06-AC3 reflects MD19 co-mapped lifecycle method
and settlement refs) — identities and classifications unchanged.

- AST-MD-11 / MD19: duplicate test IDs within one entry are
  rejected before deduplication, attributed to entry+ID.
- AST-MD-12 / MD19: pinned mandatory observations (19) must be
  cited and executed by their designated methods; removing
  begin-first crossing/order evidence, reducing MD05-AC2 to
  historical refs, or substituting thread-completion-only
  evidence for AST-MD-10 all fail for attributed reasons.
- AST-MD-05..10 replays remain green (MD13/MD14/MD15/MD17
  mapped evidence), and the MD20 corrupt-copy matrix replays
  the four Astra mutations by meaning through the real
  validator plus one-at-a-time removal of every pinned
  mandatory observation.

## MD21 binding completion (AST-MD-07 / MD05-AC1 / MD13-AC2)

MD21 closes the two remaining MD20 reassessment findings
without changing product runtime, contracts, or the 87
baseline coverage-entry identities.

- B1 (entry-specific designated method membership): each
  mandatory observation now requires the designated test ID to
  be mapped in the responsible entry's own `test_ids` (in
  addition to citation and traced execution). A globally
  executed method mapped only under another entry is rejected
  with entry + missing-method attribution.
- B2 (MD13-AC2 provenance observations): the two
  provenance-specific methods
  (`test_ordered_event_without_provenance_reference_keeps_unresolved`,
  `test_provenance_loss_reblocks_delivery_resolution`) are
  independently pinned as mandatory observations for MD13-AC2.
  Ordered-event-without-provenance requires the unresolved
  state and refused subsequent begin (`unresolved_delivery`).
  Provenance-loss requires the initial resolved state, the
  post-loss unresolved state, and the refused subsequent begin
  (`unresolved_delivery`). Shared assertion text does not
  substitute for a missing designated method.

Independent diagnostics (Astra, SHA-256 verified, executed
unchanged from repo root, post-fix):
- md20-c879e7c-binding.py: `clean 12 True`, `AST-MD-07 12
  False` (missing own method still mapped under MD13-AC2),
  `MD05-AC1 12 False` (missing own method still mapped under
  MD05-AC2/AST-MD-10/MD17-*), exit 0.
- md20-c879e7c-provenance.py: reduced MD13-AC2 (future-
  observed only, one refusal ref) rejected;
  `unverified arrival evidence removed, accepted: False`,
  exit 0 (reduced map traced as 104 unique methods).
- md18-e541210-check.py: `clean True / duplicate False /
  drop_begin False / drop_both False / unrelated False`,
  exit 0.

Actual clean audit output (post-fix): `Mediation coverage:
entries=87 unique_methods=106 mapped_class_discovered_incl_inherited=657
proved_offline=87 partial_offline=0 (MD07 baseline preserved=37)`.
Counts are audit-test output, not a hard-coded total.

Residual limitations (unchanged): bounded mandatory
observation checks bind cited/executed assertions for pinned
critical outcomes; they are not general semantic verification
of arbitrary assertions. Offline/synthetic evidence only; no
live-trial/provider/runtime proof.

## Coverage map totals

Source of truth: `tests/fixtures/mediation-coverage-map.json`,
audited by `tests/test_product_mediation_md07_audit.py`
(mandatory entry set pinned in the test, independent of the
editable fixture; every mapped method discovered and strictly
executed once under per-method tracing (MD14); skips/
expected-failures/zero-runs/missing or shadowed methods fail the
audit). Each cited assertion ref must execute (every physical
line) under at least one of its entry's own mapped methods —
helpers and inherited methods count only when actually reached
by that method; class-source hits and sibling-method lines do
not count.

- Entries: 87 (37 MD07 baseline + 16 MD08–MD11/Astra entries +
  14 MD13–MD15/Astra entries + 14 MD16–MD18/Astra entries +
  6 MD20/Astra entries)
- Unique mapped test methods: reported by the audit test on each
  strict traced run (`Mediation coverage: ...`), separately from
  inherited reruns discovered across the mapped classes.
- Coverage: 87 `proved_offline`, 0 `partial_offline` entries —
  every entry's residual limit names what remains outside offline
  proof. `proved_offline` means the cited assertions executed
  under their mapped methods and passed on synthetic evidence;
  it is never live proof. (Ref corrections under traced
  validation: MD05-AC2's barrier-race refs were replaced with
  unconditionally executed assertions — the originals sit in a
  race-outcome branch; split multi-line refs in
  AST-MD-06/MD08/MD09/MD10 entries were joined into complete
  statements; and one genuinely executed observation assertion
  per weakly bound mapped method was added so every mapped
  method binds an expected observation. Entry identities and
  classifications are unchanged.)

## Detection demonstrations (AC3)

The audit test demonstrates detection of: a deleted case
(discovery plus traced-validation rejection), a removed
mandatory entry, an unreachable sibling assertion (the exact
AST-MD-05 substitution through the real traced validator),
structural-only or empty assertion references and mixed entries
where a mapped method reaches no observation (MD16), an
unreachable branch inside an otherwise-exercised helper (with a
reached-helper positive control), a substituted observation
(strict traced execution fails), and a contradictory result
(strict traced execution fails). These are executable negative
controls in `MediationCoverageAuditTest`.

## Real-adapter status

The pinned DelegistAdapter remains opaque on controlled routes:
opaque/observer-only paths are held before invocation with zero
launches and zero sink arrivals (`fanout_unenforceable`),
verified by the MD01/MD03 probes mapped as MD07-REAL-ADAPTER.
No real client compatibility, external enforcement, account, or
provider evidence was produced in this series.

## Remaining blockers (live use)

- Client compatibility (real Delegist/Allocist/Contextist client
  behavior on a mediated path): unverified.
- External enforcement at a real destination (non-bypassable
  mediation beyond the host sender): unverified.
- Account/provider evidence (real account class, zero-charge
  guarantee, billing source): unverified — synthetic resolver
  rows only.
- D1–D7 remain BLOCKED for live use. #39 remains OPEN / BLOCKED /
  NO-GO. Final live authorization remains with Astra and the
  owner; this audit confers none.

## Exact offline commands

```sh
python3 -B -m unittest tests.test_product_mediation_md07_audit
python3 -B -m unittest tests.test_product_mediation_md08 tests.test_product_mediation_md09 tests.test_product_mediation_md10 tests.test_product_mediation_md11 tests.test_product_mediation_md13 tests.test_product_mediation_md15 tests.test_product_mediation_md17 tests.test_product_mediation_md18 tests.test_product_mediation_md20
python3 -B -m unittest discover -s tests
./scripts/check.sh
git diff --check
```
