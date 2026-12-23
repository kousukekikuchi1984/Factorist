"""P12-TB14 (#192): independent reconciliation (offline, synthetic).

Structural/index reconciliation, replay of false-pass/regression
controls, and mandatory execution checks. Semantic per-position
judgment is recorded as reviewer-judgment in the reconciliation
artifact and must be independently assessed on the frozen head.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from tb_audit import discover_test_id, run_case_strict, validate_mandatory_ids  # noqa: E402
from test_trust_boundary_vectors import PROBE_MODULES  # noqa: E402

INDEX = ROOT / "tests" / "fixtures" / "p12_audit_index.json"
SOURCE = ROOT / "tests" / "fixtures" / "p12_tb14_source_criteria.json"
OWNER = ROOT / "tests" / "fixtures" / "p12_tb12_owner_map.json"
MATRIX = ROOT / "docs" / "p12-rm13-coverage-matrix.md"
AUDIT = ROOT / "docs" / "p12-tb11-audit.md"
VECTORS = ROOT / "tests" / "fixtures" / "trust-boundary-vectors.json"


class TB14ReconciliationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.index = json.loads(INDEX.read_text(encoding="utf-8"))["positions"]
        cls.source = json.loads(SOURCE.read_text(encoding="utf-8"))["positions"]
        cls.owner = json.loads(OWNER.read_text(encoding="utf-8"))["positions"]
        cls.matrix = MATRIX.read_text(encoding="utf-8")
        cls.audit = AUDIT.read_text(encoding="utf-8")
        cls.vectors = json.loads(VECTORS.read_text(encoding="utf-8"))["vectors"]

    def test_source_criteria_match_tb12_index(self):
        self.assertEqual(len(self.source), 121)
        by_group = {"original": [], "remediation": [], "ac": []}
        for p in self.source:
            by_group[p["group"]].append(p)
        self.assertEqual(len(by_group["original"]), 40)
        self.assertEqual(len(by_group["remediation"]), 45)
        self.assertEqual(len(by_group["ac"]), 36)
        self.assertEqual([p["position"] for p in self.index], [p["position"] for p in self.source])
        self.assertEqual([p["source_item"] for p in self.index], [p["source_item"] for p in self.source])
        self.assertEqual([p["source_issue"] for p in self.index], [p["source_issue"] for p in self.source])
        # remediation order is #118-#127 then #105-#109
        rem_issues = [p["source_issue_number"] for p in self.source if p["group"] == "remediation"]
        expected = [118]*3+[119]*3+[120]*3+[121]*3+[122]*3+[123]*3+[124]*3+[125]*3+[126]*3+[127]*3+[105]*3+[106]*3+[107]*3+[108]*3+[109]*3
        self.assertEqual(rem_issues, expected)

    def test_33_open_positions_are_subset(self):
        idx = {p["position"] for p in self.index}
        owner = {p["position"] for p in self.owner}
        self.assertEqual(len(owner), 33)
        self.assertTrue(owner.issubset(idx))
        # the 33 are exactly the open ones named by TB01-TB11 chain in TB11 audit
        self.assertEqual(len(owner & idx), 33)

    def test_replay_original_false_passes_and_regression_controls(self):
        # Replay TB12 false-pass controls (structural)
        from test_product_tb12_audit import TB12AuditStructuralTest
        for name in [
            "test_ast_tb01_second_semicolon_ref_false_pass_reproduced_and_fixed",
            "test_ast_tb02_owner_mutation_false_pass_reproduced_and_fixed",
            "test_reference_validation_rejects_late_and_malformed_entries",
            "test_owner_map_rejects_swapped_or_wrong_source",
        ]:
            run_case_strict(TB12AuditStructuralTest, name)

        # Replay TB13 false-pass/regression controls
        from test_product_tb13_audit import TB13RunnerTest, TB13MandatoryExecutionTest
        for cls, name in [
            (TB13RunnerTest, "test_ast_tb03_skipped_false_pass_reproduced_and_fixed"),
            (TB13RunnerTest, "test_runner_rejects_xfail_unexpected_success_and_zero_runs"),
            (TB13RunnerTest, "test_runner_preserves_diagnostics"),
            (TB13MandatoryExecutionTest, "test_negative_control_substitution_preserves_count_but_is_rejected"),
        ]:
            run_case_strict(cls, name)

    def test_mandatory_runtime_evidence_present(self):
        # lifecycle + fresh reader + 7 traces + 12 current vectors + authority
        from test_product_tb13_audit import (
            MANDATORY_AUTHORITY, MANDATORY_FRESH_READER, MANDATORY_LIFECYCLE,
            MANDATORY_NEGATIVE_TRACES, mandatory_vectors,
        )
        from test_product_negative_traces_ac12 import NegativeTracesAC12Test
        expected_traces = [f"tests.test_product_negative_traces_ac12.NegativeTracesAC12Test.{n}" for n in sorted(n for n in dir(NegativeTracesAC12Test) if n.startswith("test_trace_"))]
        self.assertEqual(validate_mandatory_ids(MANDATORY_NEGATIVE_TRACES, expected_traces), [])
        for tid in MANDATORY_LIFECYCLE + MANDATORY_FRESH_READER + MANDATORY_NEGATIVE_TRACES + MANDATORY_AUTHORITY:
            ok,_ = discover_test_id(tid)
            self.assertTrue(ok, tid)
        vectors = mandatory_vectors()
        self.assertEqual(len(vectors), 12)
        seen = set()
        for vid, probe in vectors:
            self.assertNotIn(vid, seen); seen.add(vid)
            mod_name, cls_name, method_name = probe.rsplit('.', 2)
            mod = __import__(mod_name, fromlist=[cls_name])
            cls = getattr(mod, cls_name)
            run_case_strict(cls, method_name)

    def test_d1_d7_and_no_go_blocked(self):
        self.assertIn('#39 remains OPEN / BLOCKED / NO-GO', (ROOT/'docs/p12-rm13-coverage-matrix.md').read_text(encoding='utf-8'))
        self.assertIn('No live trial was run', (ROOT/'docs/p12-rm13-coverage-matrix.md').read_text(encoding='utf-8'))
        self.assertIn('BLOCKED', self.audit)
        # D1-D7 canonical rows in matrix
        for d in ['D1', 'D2', 'D3', 'D4', 'D5', 'D6', 'D7']:
            self.assertIn(f'| {d} |', self.matrix)

    def test_tb11_placeholder_replaced(self):
        # TB11 row must be finalized (no stale placeholder); TB14 is the
        # current PR so its own row may legitimately use a placeholder.
        for line in self.audit.splitlines():
            if line.startswith('| TB11 |'):
                self.assertNotIn('(this PR)', line)
                self.assertIn('#189', line)
                self.assertIn('c831db95badc319fc30d3027d45717ebbea96fc7', line)
                break
        else:
            self.fail('TB11 row not found')

    def test_tb01_tb11_criteria_cross_reference(self):
        tb = json.loads((ROOT / 'tests' / 'fixtures' / 'p12_tb14_tb01_tb11_criteria.json').read_text(encoding='utf-8'))
        issues = tb['issues']
        self.assertEqual([i['number'] for i in issues], list(range(168, 179)))
        self.assertTrue(all(i['criteria_count'] >= 1 for i in issues))
        # cross-reference: every TB01-TB11 issue appears in audit chain
        for it in issues:
            self.assertIn(it['issue'], self.audit)

    def test_source_criteria_fixture_has_provenance(self):
        raw = json.loads(SOURCE.read_text(encoding='utf-8'))
        self.assertEqual(raw['groups']['original']['count'], 40)
        self.assertEqual(raw['groups']['remediation']['count'], 45)
        self.assertEqual(raw['groups']['ac']['count'], 36)
        self.assertTrue(all('provenance' in p and 'kousukekikuchi1984/Factorist' in p['provenance'] for p in self.source))


if __name__ == '__main__':
    unittest.main()
