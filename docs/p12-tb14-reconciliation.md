# P12-TB14 reconciliation (offline / NO-GO)

This document records the TB14 offline reconciliation for #192.
It is scoped to tests/test helpers/audit fixtures/documentation.
No live trial was run. #39 remains OPEN / BLOCKED / NO-GO.

## Exact offline commands

```sh
./scripts/check.sh
python3 -m unittest discover -s tests
python3 -B -m unittest tests.test_product_tb11_audit tests.test_trust_boundary_vectors tests.test_product_negative_traces_ac12 tests.test_product_full_lifecycle_ac11 tests.test_product_handoff_scoped_evidence tests.test_product_tb12_audit tests.test_product_tb13_audit tests.test_product_tb14_reconciliation tests.test_product_coverage_matrix_ac12
python3 tests/run_integration_fetch.py
python3 tests/run_integration_clis.py
python3 tests/run_integration_blocked.py
python3 tests/run_integration_acceptance.py
python3 tests/run_integration_recovery.py
python3 tests/run_integration_handoff.py
python3 tests/run_integration_contention.py
python3 tests/run_compatibility.py
```

## Source-criteria inventory (independent)

Source of truth: GitHub issue acceptance criteria (one-based checkboxes)
fetched from `kousukekikuchi1984/Factorist`, recorded in
`tests/fixtures/p12_tb14_source_criteria.json` (provenance per row).

| Group | Issues (in order) | Positions |
|---|---|---:|
| Original | #73-#84 | 40 |
| Remediation | #118-#127 followed by #105-#109 | 45 |
| AC | #143-#154 | 36 |
| **Total** |  | **121 unique** |

The 33 previously open positions (8 original + 11 remediation + 14 AC)
from `tests/fixtures/p12_tb12_owner_map.json` are a subset of the 121.

Structural/index identity and source order are compared against
`tests/fixtures/p12_audit_index.json` by
`tests/test_product_tb14_reconciliation.py`.

## TB01-TB11 cross-reference

Acceptance criteria for TB01-TB11 (#168-#178) are recorded in
`tests/fixtures/p12_tb14_tb01_tb11_criteria.json` and cross-referenced
by the TB14 test. The TB chain table in `docs/p12-tb11-audit.md`
records PR/squash commit evidence for TB01-TB11 (TB11 = PR #189,
squash `c831db95badc319fc30d3027d45717ebbea96fc7`), TB12 (PR #193,
squash `63da6cd6eba29e70eaff8c3904e95684cb6c6e9d`), TB13 (PR #194,
squash `0aa4533eb2b007fc59e30c814571d4965b191017`).

## Replayed controls (AST-TB-01..05)

- AST-TB-01 (semicolon-separated reference false pass): reproduced and
  rejected by TB12 tests; replayed by TB14.
- AST-TB-02 (owner-mapping false pass): reproduced and rejected by TB12
  tests; replayed by TB14.
- AST-TB-03 (skipped-test false pass in _run_case): reproduced and
  rejected by TB13 strict runner; replayed by TB14.
- AST-TB-04 (structural): 121-position structural index with real
  discovery, path validation, malformed-row detection (TB12/TB11
  structural tests; consistency replayed through TB12/TB14). The
  semantic half is addressed by the independent R1 semantic assessment
  (recorded below) and the resulting index remaps/residual notes.
- AST-TB-05 (authority separation suite-size only): replaced by
  behavioral execution assertions in TB11/TB13. TB14 verifies those
  authority cases are discoverable and replays TB13 regression controls;
  the authority execution itself is recorded as TB13/TB11 evidence.

## Mandatory execution evidence

- Correlated lifecycle: `tests/test_product_full_lifecycle_ac11.py` (executed by TB13/TB11 mandatory checks and by discover/check.sh).
- 7 negative traces: `tests/test_product_negative_traces_ac12.py` (executed by TB13/TB11 mandatory checks and by discover/check.sh).
- Fresh reader: `tests/test_product_handoff_scoped_evidence.py` (executed by TB13/TB11 mandatory checks and by discover/check.sh; two original questions verbatim).
- Authority separation: executed behavioral cases (TB11/TB13 evidence; TB14 replays TB13 regression controls and verifies discoverability).
- 12 trust-boundary vectors: all current, probes executed by TB14.

## Independent semantic assessment (R1, frozen head review)

An independent read-only SubQ Savant 1.4 Max review assessed all 121
positions on the frozen PR head and found semantic mismatches where
some index `test_id` values named tests that did not prove the claimed
criterion (26 not-proved, 87 partial, 8 fully proved under a strict
single-test rubric). TB14 remapped 25 not-proved positions to better existing discovered tests (and updated one observation) and
better existing discovered tests and updated `expected_observation` to
state what the named test proves and what remains residual. Partial
positions remain evidenced by the named representative test plus
sibling tests recorded in `test_refs`/residual fields; matrix-coupled
fields (`text`, `code_refs`, `test_refs`, `residual_limit`) remain
consistent with the published matrix.

No position was marked proved by structure or green-suite alone; the
independent review record is the semantic assessment artifact for this
head.

## D1-D7 reassessment

Canonical D1-D7 remain BLOCKED for live use. Offline/synthetic coverage
exists for the product behaviors named by TB01-TB13, but no synthetic
result is counted as real provider/account/capacity/identity/billing/
clock proof. See `docs/p12-rm13-coverage-matrix.md` and
`docs/evidence-rules.md`.

## Final acceptance

Final acceptance remains with Astra and the owner. #39 remains
OPEN / BLOCKED / NO-GO. No live trial took place.
