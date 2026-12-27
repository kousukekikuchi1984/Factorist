"""P12-MD20 (#245): final bounded reassessment of AST-MD-05..12.

Replays the four Astra mutations by meaning (duplicate evidence,
begin-first observation removal, historical-reduction of MD05-AC2,
thread-completion-only AST-MD-10) plus one-at-a-time removal of
every pinned mandatory observation, through the real validator.
Inherits the MD18 AST-MD-05..09 replays and MD15 lifecycle
regressions. Synthetic only; no live trial.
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
    MANDATORY_OBSERVATIONS,
    traced_test_id_texts,
    validate_assertion_refs,
)
from test_product_mediation_md18 import MediationReassessment18Test  # noqa: E402

COVERAGE_MAP = ROOT / "tests" / "fixtures" / "mediation-coverage-map.json"

BEGIN_REFS = {
    "self.assertEqual(sink.count, 1)",
    "self.assertEqual(len(started), 1)",
    'self.assertLess(started[0]["seq"], stops[0]["seq"])',
}
HISTORICAL_AC2_REFS = [
    "self.assertEqual(len(stops), 1)",
    "self.assertFalse(any(t.is_alive() for t in threads))",
    'self.assertEqual(ctx.exception.fields["reason"], "expired")',
]


def _entries():
    return json.loads(COVERAGE_MAP.read_text(encoding="utf-8"))["entries"]


def _texts_for(tids):
    return {tid: traced_test_id_texts(tid) for tid in tids}


class MediationFinalReassessmentTest(MediationReassessment18Test):
    def test_ast_md11_duplicate_rejected_replay(self):
        entries = _entries()
        ac1 = next(e for e in entries if e["id"] == "MD05-AC1")
        dup = copy.deepcopy(ac1)
        dup["test_ids"] = dup["test_ids"] + [dup["test_ids"][0]]
        problems = validate_assertion_refs([dup], _texts_for(ac1["test_ids"]))
        self.assertTrue(any(
            pr.startswith("MD05-AC1:") and "duplicate mapped test id" in pr
            for pr in problems), problems)
        # Clean entry (same methods, no duplicate) still validates.
        self.assertEqual(
            validate_assertion_refs([ac1], _texts_for(ac1["test_ids"])), [])

    def test_ast_md12_mutations_rejected_replay(self):
        entries = _entries()
        ac1 = next(e for e in entries if e["id"] == "MD05-AC1")
        ac2 = next(e for e in entries if e["id"] == "MD05-AC2")
        ast10 = next(e for e in entries if e["id"] == "AST-MD-10")
        tids = sorted(set(ac1["test_ids"]) | set(ac2["test_ids"]) | set(ast10["test_ids"]))
        texts = _texts_for(tids)

        # 12a by meaning: begin-first crossing/order refs removed.
        drop1 = copy.deepcopy(ac1)
        drop1["assertion_refs"] = [r for r in drop1["assertion_refs"]
                                   if r not in BEGIN_REFS]
        problems = validate_assertion_refs([drop1], texts)
        self.assertTrue(any("MD05-AC1:" in pr and "mandatory observation" in pr
                            for pr in problems), problems)
        drop2 = copy.deepcopy(ac2)
        drop2["assertion_refs"] = [r for r in drop2["assertion_refs"]
                                   if r not in BEGIN_REFS]
        problems = validate_assertion_refs([drop2], texts)
        self.assertTrue(any("MD05-AC2:" in pr and "mandatory observation" in pr
                            for pr in problems), problems)

        # 12b by meaning: MD05-AC2 reduced to historical three refs.
        reduced = copy.deepcopy(ac2)
        reduced["assertion_refs"] = list(HISTORICAL_AC2_REFS)
        problems = validate_assertion_refs([reduced], texts)
        self.assertTrue(any("MD05-AC2:" in pr and "mandatory observation" in pr
                            for pr in problems), problems)

        # 12c by meaning: AST-MD-10 thread-completion only.
        thread_only = copy.deepcopy(ast10)
        thread_only["assertion_refs"] = [
            "self.assertFalse(any(t.is_alive() for t in threads))"]
        problems = validate_assertion_refs([thread_only], texts)
        self.assertTrue(any(pr.startswith("AST-MD-10:") and "mandatory observation" in pr
                            for pr in problems), problems)

        # Unrelated evidence intact: clean entries validate with same texts.
        self.assertEqual(validate_assertion_refs([ac1, ac2, ast10], texts), [])

    def test_every_mandatory_observation_removal_rejected(self):
        entries = _entries()
        by_id = {e["id"]: e for e in entries}
        designated = sorted({tid for _eid, tid, _ref in MANDATORY_OBSERVATIONS})
        texts = _texts_for(designated)
        failures = []
        for entry_id, tid, ref in MANDATORY_OBSERVATIONS:
            mutant = copy.deepcopy(by_id[entry_id])
            mutant["assertion_refs"] = [
                r for r in mutant["assertion_refs"] if r != ref]
            problems = validate_assertion_refs([mutant], texts)
            if not any(entry_id in pr and "mandatory observation" in pr
                       for pr in problems):
                failures.append((entry_id, tid, ref))
        self.assertEqual(failures, [])


if __name__ == "__main__":
    unittest.main()
