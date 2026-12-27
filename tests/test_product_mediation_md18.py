"""P12-MD18 (#240): reassess AST-MD-05..AST-MD-10 after MD16/MD17.

Replay of the structural-only (AST-MD-09) and corrupt-evidence
matrix through the real traced validator, on top of the MD15
AST-MD-05..08 replays and MD17 forced orderings inherited here.
Clean subsets pass; each corrupted copy fails for its intended,
attributed reason. Synthetic only; no live trial.
"""

from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from tb_audit import (  # noqa: E402
    traced_test_id_texts,
    validate_assertion_refs,
    validate_mandatory_entries,
)
from test_product_mediation_md07_audit import MANDATORY_ENTRY_IDS  # noqa: E402
from test_product_mediation_md15 import MediationReassessmentTest  # noqa: E402

COVERAGE_MAP = ROOT / "tests" / "fixtures" / "mediation-coverage-map.json"

AST05_TIDS = [
    "tests.test_product_mediation_md08.MediationTransitionTableTest."
    "test_ast_md05_register_only_cannot_activate_arrive_or_settle",
    "tests.test_product_mediation_md09.MediationSendStartEvidenceTest."
    "test_arrival_without_send_start_refused_and_preserved",
]
MD17_STOP_TID = ("tests.test_product_mediation_md17."
                 "MediationDeterministicOrderingTest."
                 "test_stop_first_forced_ordering_evidence")
SYNTHETIC_TID = ("tests.test_product_mediation_md07_audit."
                 "_HelperReachabilityCase.test_reaches_helper")


def _load_entry(entry_id):
    data = json.loads(COVERAGE_MAP.read_text(encoding="utf-8"))
    return next(e for e in data["entries"] if e["id"] == entry_id), data["entries"]


class MediationReassessment18Test(MediationReassessmentTest):
    def test_ast_md09_structural_only_and_empty_rejected_replay(self):
        entry, _entries = _load_entry("AST-MD-05")
        texts = {tid: traced_test_id_texts(tid) for tid in AST05_TIDS}
        self.assertEqual(validate_assertion_refs([entry], texts), [])
        structural = copy.deepcopy(entry)
        structural["assertion_refs"] = [
            "with self.assertRaises(AdmissionDenied) as ctx:"]
        problems = validate_assertion_refs([structural], texts)
        self.assertTrue(any("no observation-bearing" in pr for pr in problems), problems)
        for tid in AST05_TIDS:
            self.assertTrue(any(tid in pr for pr in problems), problems)
        empty = copy.deepcopy(entry)
        empty["assertion_refs"] = []
        problems_empty = validate_assertion_refs([empty], texts)
        self.assertTrue(any("assertion_refs is empty" in pr for pr in problems_empty), problems_empty)

    def test_corrupt_copies_matrix_rejected(self):
        entry, all_entries = _load_entry("AST-MD-05")
        texts = {tid: traced_test_id_texts(tid) for tid in AST05_TIDS}
        texts[SYNTHETIC_TID] = traced_test_id_texts(SYNTHETIC_TID)
        texts[MD17_STOP_TID] = traced_test_id_texts(MD17_STOP_TID)

        def rejects(mutant, token):
            problems = validate_assertion_refs([mutant], texts)
            self.assertTrue(any(token in pr for pr in problems), (token, problems))
            return problems

        # Missing mandatory entry (validator's mandatory path).
        pruned = [e for e in all_entries if e["id"] != "MD09-AC1"]
        problems_mand = validate_mandatory_entries(pruned, MANDATORY_ENTRY_IDS)
        self.assertTrue(any("MD09-AC1" in pr for pr in problems_mand), problems_mand)

        # Missing mapped method.
        missing_method = {"id": "AST-MD-05", "test_ids": ["tests.nope.Missing.test_nope"],
                          "assertion_refs": ['self.assertEqual(1, 1)']}
        rejects(missing_method, "no traced execution")

        # Unreachable sibling assertion.
        sibling = copy.deepcopy(entry)
        sibling["assertion_refs"] = ['self.assertFalse(noop["replayed"])']
        rejects(sibling, "noop")

        # Unreachable branch in exercised helper (+ reached control passes).
        unreached = {"id": "SYNTH-UNREACHED", "test_ids": [SYNTHETIC_TID],
                     "assertion_refs": ['self.assertEqual("MD14_UNTAKEN_SENTINEL", "x")']}
        rejects(unreached, "MD14_UNTAKEN_SENTINEL")
        reached = {"id": "SYNTH-REACHED", "test_ids": [SYNTHETIC_TID],
                   "assertion_refs": ["self.assertEqual(1, 1)"]}
        self.assertEqual(validate_assertion_refs([reached], texts), [])

        # Generic prefix and truncated assertion.
        generic = copy.deepcopy(entry)
        generic["assertion_refs"] = ["self.assertEqual("]
        rejects(generic, "incomplete or generic")
        truncated = copy.deepcopy(entry)
        truncated["assertion_refs"] = ['self.assertEqual(ctx.exception.fields["reason"],']
        rejects(truncated, "incomplete or generic")

        # Wrong expected observation (complete syntax, never executed).
        wrong = copy.deepcopy(entry)
        wrong["assertion_refs"] = ['self.assertEqual(ctx.exception.fields["reason"], "wrong_reason_xyz")']
        rejects(wrong, "wrong_reason_xyz")

        # Structural-only and empty references.
        structural = copy.deepcopy(entry)
        structural["assertion_refs"] = ["with self.assertRaises(AdmissionDenied) as ctx:"]
        rejects(structural, "no observation-bearing")
        empty = copy.deepcopy(entry)
        empty["assertion_refs"] = []
        rejects(empty, "assertion_refs is empty")

        # One mapped method missing its observation (mixed entry).
        mixed = copy.deepcopy(entry)
        mixed["assertion_refs"] = ['self.assertEqual(ctx.exception.fields["reason"], "send_start_missing")']
        rejects(mixed, "test_ast_md05_register_only_cannot_activate_arrive_or_settle")

        # Missing ordering-specific observation for the forced stop-first method.
        ordering = {"id": "MD05-AC1", "test_ids": [MD17_STOP_TID],
                    "assertion_refs": ['self.assertEqual(ctx.exception.fields["reason"], "stop_active")']}
        rejects(ordering, "test_stop_first_forced_ordering_evidence")


if __name__ == "__main__":
    unittest.main()
