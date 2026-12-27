# P12 mediation audit — MD12 re-audit (offline, NO-GO for live)

This report reassesses the MD07 evidence map after MD08–MD11
(#212–#215). It is an **offline/synthetic** evidence audit only.
No live trial was run. #39 remains OPEN / BLOCKED / NO-GO.
D1–D7 remain unproved for live use. Nothing here authorizes a
live trial, a real client/provider call, or a trial-candidate
change.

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

- Entries: 53 (37 MD07 baseline + 16 MD08–MD11/Astra entries)
- Unique mapped test methods strictly executed: reported by the
  audit test (`MD14 coverage: ...`) on each run, separately from
  inherited reruns discovered across the mapped classes.
- Coverage: 53 `proved_offline`, 0 `partial_offline` entries —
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
AST-MD-05 substitution through the real traced validator), an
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
python3 -B -m unittest tests.test_product_mediation_md08 tests.test_product_mediation_md09 tests.test_product_mediation_md10 tests.test_product_mediation_md11
python3 -B -m unittest discover -s tests
./scripts/check.sh
git diff --check
```
