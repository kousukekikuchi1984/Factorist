"""P12-TB15 (#196): assertion-level evidence audit (offline, synthetic).

Extends the 121-position index to one-or-more evidence links per
position, resolves the five partial mappings, and proves the audit
rejects bad evidence. No product behavior changes.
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

FIVE = ["AC01-2", "AC01-3", "AC06-3", "AC09-2", "AC10-1"]


def load_index():
    return json.loads(INDEX.read_text(encoding="utf-8"))


def positions_by_key(data):
    return {p["position"]: p for p in data["positions"]}


def all_evidence_ids(data):
    ids = []
    for p in data["positions"]:
        for ev in p.get("evidence", []):
            ids.append(ev["test_id"])
    return ids


class TB15EvidenceSchemaTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = load_index()
        cls.positions = cls.data["positions"]
        cls.by = positions_by_key(cls.data)

    def test_schema_v2_and_121_positions(self):
        self.assertGreaterEqual(self.data.get("schema_version", 0), 2)
        self.assertEqual(len(self.positions), 121)
        by_group = {}
        for p in self.positions:
            by_group.setdefault(p["group"], []).append(p)
        self.assertEqual(len(by_group.get("original", [])), 40)
        self.assertEqual(len(by_group.get("remediation", [])), 45)
        self.assertEqual(len(by_group.get("ac", [])), 36)

    def test_every_position_has_evidence_and_every_method_discoverable(self):
        seen_positions = set()
        for p in self.positions:
            pos = p["position"]
            self.assertNotIn(pos, seen_positions)
            seen_positions.add(pos)
            evidence = p.get("evidence")
            self.assertIsInstance(evidence, list, pos)
            self.assertGreaterEqual(len(evidence), 1, pos)
            seen_ids = []
            for i, ev in enumerate(evidence):
                for ef in ["test_id", "subclaim", "expected_observation", "observed_result"]:
                    self.assertIn(ef, ev, (pos, i, ef))
                    self.assertTrue(isinstance(ev[ef], str) and ev[ef].strip(), (pos, i, ef))
                ok, obj = discover_test_id(ev["test_id"])
                self.assertTrue(ok, f"{pos} evidence[{i}]: {obj}")
                seen_ids.append(ev["test_id"])
            self.assertEqual(len(seen_ids), len(set(seen_ids)), (pos, "duplicate within position"))
            # compat fields preserved
            self.assertEqual(p["test_id"], evidence[0]["test_id"], pos)
            self.assertEqual(p["expected_observation"], evidence[0]["expected_observation"], pos)

    def test_totals_reported_separately(self):
        # positions
        positions = len(self.positions)
        # links (position,evidence) pairs
        links = sum(len(p.get("evidence", [])) for p in self.positions)
        # unique methods
        unique = len(set(all_evidence_ids(self.data)))
        self.assertEqual(positions, 121)
        self.assertGreaterEqual(links, positions)
        self.assertGreaterEqual(unique, 1)
        # Report (printed so CI/log captures it; also asserted for sanity)
        print(f"TB15 totals: positions={positions} links={links} unique_methods={unique}")

    def test_cross_position_reuse_preserved(self):
        # valid cross-position reuse must remain allowed
        ids = all_evidence_ids(self.data)
        self.assertGreater(len(ids), len(set(ids)), "expected some cross-position reuse")

    def test_five_priority_positions_have_multi_evidence(self):
        for pos in FIVE:
            p = self.by[pos]
            self.assertGreaterEqual(len(p["evidence"]), 2, pos)
            # each subclaim non-empty and distinct within position
            subclaims = [ev["subclaim"] for ev in p["evidence"]]
            self.assertEqual(len(subclaims), len(set(subclaims)), (pos, "duplicate subclaims"))


class TB15BadEvidenceTest(unittest.TestCase):
    def _validate_position(self, p):
        evidence = p.get("evidence")
        if not isinstance(evidence, list) or len(evidence) < 1:
            return ["missing_or_empty_evidence"]
        seen = []
        problems = []
        for i, ev in enumerate(evidence):
            for ef in ["test_id", "subclaim", "expected_observation", "observed_result"]:
                if ef not in ev or not isinstance(ev[ef], str) or not ev[ef].strip():
                    problems.append(f"bad_field:{i}:{ef}")
            tid = ev.get("test_id", "")
            ok, reason = discover_test_id(tid)
            if not ok:
                problems.append(f"bad_test_id:{i}:{reason}")
            seen.append(tid)
        if len(seen) != len(set(seen)):
            problems.append("duplicate_test_id_within_position")
        return problems

    def test_rejects_missing_or_dropped_subclaim(self):
        data = load_index()
        p = dict(data["positions"][0])
        p["evidence"] = [dict(p["evidence"][0])]
        p["evidence"][0]["subclaim"] = ""
        problems = self._validate_position(p)
        self.assertTrue(any("subclaim" in x for x in problems), problems)

    def test_rejects_missing_test_id_and_invalid_second_method(self):
        data = load_index()
        p = dict(data["positions"][0])
        p["evidence"] = [dict(p["evidence"][0]), dict(p["evidence"][0])]
        p["evidence"][1]["test_id"] = "tests.test_product_tb11_audit.TB11AuditTest.test_DOES_NOT_EXIST"
        problems = self._validate_position(p)
        self.assertTrue(any("bad_test_id:1" in x for x in problems), problems)

    def test_rejects_duplicate_id_within_position_but_allows_cross_position_reuse(self):
        data = load_index()
        p = dict(data["positions"][0])
        p["evidence"] = [dict(p["evidence"][0]), dict(p["evidence"][0])]
        problems = self._validate_position(p)
        self.assertIn("duplicate_test_id_within_position", problems)

        # cross-position reuse is valid (same id in different positions)
        p2 = dict(data["positions"][1])
        p2["evidence"] = [dict(p["evidence"][0])]
        # different position may reference same test id - validator should not reject
        problems2 = self._validate_position(p2)
        self.assertFalse(any("duplicate_test_id" in x for x in problems2), problems2)

    def test_rejects_skipped_or_unexecuted_test(self):
        # strict runner rejects skip/xfail/zero-run (AST-TB-03 guard)
        class _Skip(unittest.TestCase):
            def check_skip(self):
                self.skipTest("skip")

        with self.assertRaises(RuntimeError) as ctx:
            run_case_strict(_Skip, "check_skip")
        self.assertIn("skipped", str(ctx.exception))

        class _Zero(unittest.TestCase):
            def check_never(self):
                pass

            def run(self, result=None):
                if result is None:
                    result = self.defaultTestResult()
                return result

        with self.assertRaises(RuntimeError) as ctx:
            run_case_strict(_Zero, "check_never")
        self.assertIn("testsRun=0", str(ctx.exception))

    def test_rejects_count_preserving_irrelevant_substitution(self):
        # real but irrelevant method substituted for a required claim
        data = load_index()
        ac06 = dict(positions_by_key(data)["AC06-3"])
        required_ids = [ev["test_id"] for ev in ac06["evidence"]]
        irrelevant = "tests.test_product_handoff_mcp.HandoffMcpTest.test_discovery_exposes_only_the_granted_read_tool"
        ok, _ = discover_test_id(irrelevant)
        self.assertTrue(ok)
        substituted = list(required_ids)
        substituted[0] = irrelevant
        # count preserved
        self.assertEqual(len(substituted), len(required_ids))
        # but identity differs
        self.assertNotEqual(substituted, required_ids)
        # validator for mandatory identity catches this pattern
        self.assertNotEqual(validate_mandatory_ids(substituted, required_ids), [])
        # semantic relevance is not fully provable by structure alone:
        # the substituted ID is discoverable, so discovery passes but the
        # claim-to-assertion binding is wrong. This is recorded as a
        # semantic-review responsibility in the reconciliation doc.
        ok2, _ = discover_test_id(substituted[0])
        self.assertTrue(ok2)


class TB15ReplayAndGatesTest(unittest.TestCase):
    def test_replay_ast_tb_controls(self):
        from test_product_tb12_audit import TB12AuditStructuralTest
        for name in [
            "test_ast_tb01_second_semicolon_ref_false_pass_reproduced_and_fixed",
            "test_ast_tb02_owner_mutation_false_pass_reproduced_and_fixed",
            "test_reference_validation_rejects_late_and_malformed_entries",
            "test_owner_map_rejects_swapped_or_wrong_source",
        ]:
            run_case_strict(TB12AuditStructuralTest, name)

        from test_product_tb13_audit import TB13RunnerTest, TB13MandatoryExecutionTest
        for cls, name in [
            (TB13RunnerTest, "test_ast_tb03_skipped_false_pass_reproduced_and_fixed"),
            (TB13RunnerTest, "test_runner_rejects_xfail_unexpected_success_and_zero_runs"),
            (TB13RunnerTest, "test_runner_preserves_diagnostics"),
            (TB13MandatoryExecutionTest, "test_negative_control_substitution_preserves_count_but_is_rejected"),
        ]:
            run_case_strict(cls, name)

    def test_mandatory_evidence_present(self):
        from test_product_tb13_audit import (
            MANDATORY_AUTHORITY, MANDATORY_FRESH_READER, MANDATORY_LIFECYCLE,
            MANDATORY_NEGATIVE_TRACES, mandatory_vectors,
        )
        from test_product_negative_traces_ac12 import NegativeTracesAC12Test
        expected_traces = [f"tests.test_product_negative_traces_ac12.NegativeTracesAC12Test.{n}" for n in sorted(n for n in dir(NegativeTracesAC12Test) if n.startswith("test_trace_"))]
        self.assertEqual(validate_mandatory_ids(MANDATORY_NEGATIVE_TRACES, expected_traces), [])
        for tid in MANDATORY_LIFECYCLE + MANDATORY_FRESH_READER + MANDATORY_NEGATIVE_TRACES + MANDATORY_AUTHORITY:
            ok, _ = discover_test_id(tid)
            self.assertTrue(ok, tid)
        vectors = mandatory_vectors()
        self.assertEqual(len(vectors), 12)
        for vid, probe in vectors:
            mod_name, cls_name, method_name = probe.rsplit(".", 2)
            mod = __import__(mod_name, fromlist=[cls_name])
            cls = getattr(mod, cls_name)
            run_case_strict(cls, method_name)

    def test_d1_d7_and_no_go(self):
        matrix = MATRIX.read_text(encoding="utf-8")
        audit = AUDIT.read_text(encoding="utf-8")
        self.assertIn('#39 remains OPEN / BLOCKED / NO-GO', matrix)
        self.assertIn('No live trial was run', matrix)
        self.assertIn('BLOCKED', audit)
        for d in ['D1', 'D2', 'D3', 'D4', 'D5', 'D6', 'D7']:
            self.assertIn(f'| {d} |', matrix)


if __name__ == "__main__":
    unittest.main()
