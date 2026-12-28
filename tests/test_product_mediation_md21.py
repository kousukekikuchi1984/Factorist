"""P12-MD21 (#248): complete mandatory observation binding.

B1: mandatory observations require designated method membership in the
responsible entry (not just global execution elsewhere).
B2: MD13-AC2 provenance methods/observations are independently pinned.
Reproduces Astra's three mutations by meaning through the real audit
validator and the real audit test path. Synthetic/offline only.
"""

from __future__ import annotations

import copy
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from tb_audit import (  # noqa: E402
    MANDATORY_OBSERVATIONS,
    traced_test_id_texts,
    validate_assertion_refs,
    validate_mandatory_entries,
)
import test_product_mediation_md07_audit as audit_mod  # noqa: E402

COVERAGE_MAP = ROOT / "tests" / "fixtures" / "mediation-coverage-map.json"


def _entries():
    return json.loads(COVERAGE_MAP.read_text(encoding="utf-8"))["entries"]


def _by_id(entries):
    return {e["id"]: e for e in entries}


def _texts_for(tids):
    return {tid: traced_test_id_texts(tid) for tid in tids}


def _run_audit_on_entries(entries):
    """Run real MediationCoverageAuditTest against a temp fixture copy."""
    data = {"entries": entries}
    with tempfile.TemporaryDirectory() as tmp:
        original = audit_mod.COVERAGE_MAP
        audit_mod.COVERAGE_MAP = Path(tmp) / "coverage.json"
        audit_mod.COVERAGE_MAP.write_text(json.dumps(data))
        try:
            result = unittest.TextTestRunner(stream=io.StringIO()).run(
                unittest.defaultTestLoader.loadTestsFromTestCase(
                    audit_mod.MediationCoverageAuditTest))
        finally:
            audit_mod.COVERAGE_MAP = original
    return result


class MediationMandatoryBindingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.entries = _entries()
        cls.by = _by_id(cls.entries)
        cls.unique_ids = sorted({tid for e in cls.entries for tid in e["test_ids"]})
        cls.texts = _texts_for(cls.unique_ids)

    # --- B1: entry-specific designated method membership ---

    def test_b1a_ast_md07_missing_own_method_rejected(self):
        # Remove future_observed only from AST-MD-07; keep under MD13-AC2.
        entries = copy.deepcopy(self.entries)
        by = _by_id(entries)
        tid = "tests.test_product_mediation_md13.MediationArrivalEvidenceConsistencyTest.test_future_observed_arrival_evidence_keeps_unresolved"
        self.assertIn(tid, by["AST-MD-07"]["test_ids"])
        self.assertIn(tid, by["MD13-AC2"]["test_ids"])
        by["AST-MD-07"]["test_ids"].remove(tid)
        # Global unique method set unchanged (still mapped under MD13-AC2).
        self.assertEqual({t for e in entries for t in e["test_ids"]}, set(self.unique_ids))
        problems = validate_assertion_refs(entries, self.texts)
        self.assertTrue(any(
            pr.startswith("AST-MD-07:") and "not mapped to responsible entry" in pr and tid in pr
            for pr in problems), problems)

    def test_b1b_md05_ac1_missing_own_method_rejected(self):
        # Remove begin_first only from MD05-AC1; keep under MD05-AC2/AST-MD-10.
        entries = copy.deepcopy(self.entries)
        by = _by_id(entries)
        tid = "tests.test_product_mediation_md17.MediationDeterministicOrderingTest.test_begin_first_forced_ordering_evidence"
        self.assertIn(tid, by["MD05-AC1"]["test_ids"])
        self.assertIn(tid, by["MD05-AC2"]["test_ids"])
        self.assertIn(tid, by["AST-MD-10"]["test_ids"])
        by["MD05-AC1"]["test_ids"].remove(tid)
        self.assertEqual({t for e in entries for t in e["test_ids"]}, set(self.unique_ids))
        problems = validate_assertion_refs(entries, self.texts)
        self.assertTrue(any(
            pr.startswith("MD05-AC1:") and "not mapped to responsible entry" in pr and tid in pr
            for pr in problems), problems)

    def test_b1_real_audit_path_rejects_missing_membership(self):
        # Real audit test path (same as diagnostic), B1-A mutation.
        entries = copy.deepcopy(self.entries)
        by = _by_id(entries)
        tid = "tests.test_product_mediation_md13.MediationArrivalEvidenceConsistencyTest.test_future_observed_arrival_evidence_keeps_unresolved"
        by["AST-MD-07"]["test_ids"].remove(tid)
        self.assertEqual({t for e in entries for t in e["test_ids"]}, set(self.unique_ids))
        result = _run_audit_on_entries(entries)
        self.assertFalse(result.wasSuccessful())
        msgs = [str(f[1]) + str(e[1]) for f in result.failures for e in []] + [str(x[1]) for x in result.failures] + [str(x[1]) for x in result.errors]
        blob = "\n".join(msgs)
        self.assertIn("AST-MD-07", blob)
        self.assertIn("not mapped to responsible entry", blob)

    # --- B2: provenance-specific MD13-AC2 observations ---

    def test_b2_both_provenance_methods_removed_rejected(self):
        entries = copy.deepcopy(self.entries)
        by = _by_id(entries)
        e = by["MD13-AC2"]
        e["test_ids"] = [t for t in e["test_ids"] if "future_observed" in t]
        e["assertion_refs"] = [r for r in e["assertion_refs"] if 'ctx.exception' in r and "unresolved_delivery" in r]
        self.assertEqual(len(e["test_ids"]), 1)
        problems = validate_assertion_refs(entries, self.texts)
        # Must reject for missing provenance method membership/citation, not pass.
        self.assertTrue(any("MD13-AC2" in pr and "not mapped to responsible entry" in pr
                            and "test_ordered_event_without_provenance_reference_keeps_unresolved" in pr
                            for pr in problems), problems)
        self.assertTrue(any("MD13-AC2" in pr and "not mapped to responsible entry" in pr
                            and "test_provenance_loss_reblocks_delivery_resolution" in pr
                            for pr in problems), problems)

    def test_b2_ordered_without_provenance_removed_rejected(self):
        entries = copy.deepcopy(self.entries)
        by = _by_id(entries)
        tid = "tests.test_product_mediation_md13.MediationArrivalEvidenceConsistencyTest.test_ordered_event_without_provenance_reference_keeps_unresolved"
        by["MD13-AC2"]["test_ids"].remove(tid)
        problems = validate_assertion_refs(entries, self.texts)
        self.assertTrue(any(
            pr.startswith("MD13-AC2:") and "not mapped to responsible entry" in pr and tid in pr
            for pr in problems), problems)

    def test_b2_provenance_loss_removed_rejected(self):
        entries = copy.deepcopy(self.entries)
        by = _by_id(entries)
        tid = "tests.test_product_mediation_md13.MediationArrivalEvidenceConsistencyTest.test_provenance_loss_reblocks_delivery_resolution"
        by["MD13-AC2"]["test_ids"].remove(tid)
        problems = validate_assertion_refs(entries, self.texts)
        self.assertTrue(any(
            pr.startswith("MD13-AC2:") and "not mapped to responsible entry" in pr and tid in pr
            for pr in problems), problems)

    def test_b2_each_provenance_observation_removal_rejected(self):
        # Remove each newly required MD13-AC2 provenance observation one at a time.
        targets = [(eid, tid, ref) for eid, tid, ref in MANDATORY_OBSERVATIONS
                   if eid == "MD13-AC2" and (
                       "ordered_event_without_provenance_reference_keeps_unresolved" in tid
                       or "provenance_loss_reblocks_delivery_resolution" in tid)]
        self.assertGreaterEqual(len(targets), 5)
        failures = []
        for entry_id, tid, ref in targets:
            mutant = copy.deepcopy(self.by[entry_id])
            mutant["assertion_refs"] = [r for r in mutant["assertion_refs"] if r != ref]
            problems = validate_assertion_refs([mutant], self.texts)
            if not any(entry_id in pr and tid in pr and
                       ("mandatory observation" in pr or "not cited" in pr)
                       for pr in problems):
                failures.append((entry_id, tid, ref, problems))
        self.assertEqual(failures, [])

    def test_b2_real_audit_path_rejects_provenance_reduction(self):
        entries = copy.deepcopy(self.entries)
        by = _by_id(entries)
        e = by["MD13-AC2"]
        e["test_ids"] = [t for t in e["test_ids"] if "future_observed" in t]
        e["assertion_refs"] = [r for r in e["assertion_refs"] if 'ctx.exception' in r and "unresolved_delivery" in r]
        # Recompute method set for B2 (per issue) - reduced map.
        result = _run_audit_on_entries(entries)
        self.assertFalse(result.wasSuccessful())
        blob = "\n".join(str(x[1]) for x in result.failures + result.errors)
        self.assertIn("MD13-AC2", blob)

    # --- positive controls / preservation ---

    def test_cross_entry_reuse_still_valid(self):
        # Same method mapped under MD05-AC2 and AST-MD-10 remains valid (clean map).
        by = self.by
        tid = "tests.test_product_mediation_md17.MediationDeterministicOrderingTest.test_begin_first_forced_ordering_evidence"
        self.assertIn(tid, by["MD05-AC1"]["test_ids"])
        self.assertIn(tid, by["MD05-AC2"]["test_ids"])
        self.assertIn(tid, by["AST-MD-10"]["test_ids"])
        # Validate the three entries together - no membership error.
        subset = [by["MD05-AC1"], by["MD05-AC2"], by["AST-MD-10"]]
        problems = validate_assertion_refs(subset, self.texts)
        self.assertEqual(problems, [])

    def test_subset_validation_preserved(self):
        # Subset containing only MD05-AC1 still validates (requirements for
        # other entries are skipped), and full-map missing-entry still fails.
        subset = [copy.deepcopy(self.by["MD05-AC1"])]
        problems = validate_assertion_refs(subset, self.texts)
        self.assertEqual(problems, [])
        missing = [e for e in self.entries if e["id"] != "MD05-AC1"]
        from tb_audit import validate_mandatory_entries
        probs = validate_mandatory_entries(missing, ["MD05-AC1"])
        self.assertTrue(any("MD05-AC1" in p for p in probs))

    def test_clean_map_passes_real_audit_path(self):
        # Positive control: unmodified map passes real audit test path.
        result = _run_audit_on_entries(self.entries)
        self.assertTrue(result.wasSuccessful(),
                        "\n".join(str(x[1]) for x in result.failures + result.errors))


if __name__ == "__main__":
    unittest.main()
