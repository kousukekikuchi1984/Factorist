"""P12-TB11 (#178): machine-checked final audit of all acceptance positions.

Offline, synthetic only. Parses the published coverage matrix and
TB11 audit tables, verifies row counts/sequence/columns and every
referenced path, detects duplicate/shadowed test methods, verifies
all trust-boundary vectors are current with real probes, and runs
the correlated lifecycle + fresh-reader question methods.
"""

import ast
import importlib
import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

MATRIX = ROOT / "docs" / "p12-rm13-coverage-matrix.md"
AUDIT = ROOT / "docs" / "p12-tb11-audit.md"
VECTORS = ROOT / "tests" / "fixtures" / "trust-boundary-vectors.json"

EXPECTED_33 = {
    "ORIG-02", "ORIG-10", "ORIG-14", "ORIG-15", "ORIG-16",
    "ORIG-20", "ORIG-22", "ORIG-38",
    "REM-10", "REM-13", "REM-15", "REM-16", "REM-21", "REM-25",
    "REM-28", "REM-29", "REM-31", "REM-32", "REM-44",
    "AC01-1", "AC01-3", "AC03-2", "AC04-1", "AC06-1", "AC06-2",
    "AC06-3", "AC08-1", "AC08-2", "AC09-1", "AC09-2", "AC10-1",
    "AC10-2", "AC12-2",
}

EXPECTED_TRACES = {
    "test_trace_missing_authority_reopen",
    "test_trace_stale_evidence_reopen",
    "test_trace_quota_exhaustion_reopen",
    "test_trace_model_substitution_reopen_replay",
    "test_trace_unmatched_charges_reopen",
    "test_trace_changed_snapshot_reopen",
    "test_trace_revoked_access_reopen",
}


def _section_rows(text, heading):
    start = text.index(heading)
    rest = text[start:]
    lines = []
    for line in rest.splitlines()[1:]:
        if line.startswith("## "):
            break
        lines.append(line)
    return [ln for ln in lines if ln.strip().startswith("|")]


def _cells(line):
    return [c.strip() for c in line.strip().strip("|").split("|")]


from tb_audit import run_case_strict


def _run_case(cls, method):
    # TB13 (AST-TB-03): strict execution required (no skip/xfail/zero-run).
    return run_case_strict(cls, method)


class TB11AuditTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.matrix = MATRIX.read_text(encoding="utf-8")
        cls.audit = AUDIT.read_text(encoding="utf-8")

    def test_matrix_40_45_ac_counts_sequence_and_columns(self):
        rows40 = [ln for ln in _section_rows(self.matrix, "## 40-criteria mapping")
                  if re.match(r"\|\s*\d+\s*\|", ln)]
        self.assertEqual(len(rows40), 40)
        self.assertEqual([int(_cells(r)[0]) for r in rows40], list(range(1, 41)))
        for row in rows40:
            self.assertEqual(len(_cells(row)), 7, row)

        rows45 = [ln for ln in _section_rows(self.matrix, "## Remediation mapping")
                  if re.match(r"\|\s*\d+\s*\|", ln)]
        self.assertEqual(len(rows45), 45)
        self.assertEqual([int(_cells(r)[0]) for r in rows45], list(range(1, 46)))
        for row in rows45:
            self.assertEqual(len(_cells(row)), 7, row)

        rowsac = [ln for ln in _section_rows(self.matrix, "## P12-AC follow-up mapping")
                  if re.match(r"\|\s*AC\d+\s*\|", ln)]
        self.assertEqual(len(rowsac), 12)
        self.assertEqual(
            [_cells(r)[0] for r in rowsac],
            [f"AC{n:02d}" for n in range(1, 13)])
        for row in rowsac:
            self.assertEqual(len(_cells(row)), 6, row)
            self.assertEqual(_cells(row)[2], "1-3", row)

    def test_matrix_referenced_paths_exist(self):
        # Strengthened by TB12 (AST-TB-01): check every semicolon-separated
        # reference (including later entries) with explicit path rules.
        from tb_audit import collect_path_refs, validate_paths_exist
        refs = []
        for line in self.matrix.splitlines():
            refs.extend(collect_path_refs(line))
        missing = validate_paths_exist(refs)
        self.assertEqual(missing, [], f"matrix references missing path(s): {missing}")

    def test_tb11_audit_33_positions_complete(self):
        rows = []
        in_section = False
        for line in self.audit.splitlines():
            if line.startswith("## The 33 previously open positions"):
                in_section = True
                continue
            if in_section and line.startswith("## "):
                break
            if in_section and re.match(r"\|\s*(?:ORIG-\d+|REM-\d+|AC\d+-\d+)\s*\|", line):
                rows.append(line)
        self.assertEqual(len(rows), 33, f"expected 33 position rows, got {len(rows)}")
        keys = [_cells(r)[0] for r in rows]
        self.assertEqual(len(keys), len(set(keys)), "duplicate position rows")
        self.assertEqual(set(keys), EXPECTED_33)
        for row in rows:
            self.assertEqual(len(_cells(row)), 6, row)
            linked = []
            for chunk in re.findall(r"`(tests/[^`]+)`", row):
                linked.extend(part.strip() for part in chunk.split(";"))
            self.assertTrue(linked, row)
            for path in linked:
                self.assertTrue((ROOT / path).exists(), f"{keys}: missing {path}")

    def test_no_duplicate_or_shadowed_test_methods(self):
        offenders = []
        for path in sorted((ROOT / "tests").glob("test_*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.ClassDef):
                    continue
                seen = {}
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        if item.name in seen:
                            offenders.append(f"{path.name}:{node.name}.{item.name}")
                        seen[item.name] = True
        self.assertEqual(offenders, [])

    def test_all_vectors_current_with_real_probes(self):
        from test_trust_boundary_vectors import PROBE_MODULES

        data = json.loads(VECTORS.read_text(encoding="utf-8"))
        self.assertEqual(len(data["vectors"]), 12)
        for vector in data["vectors"]:
            self.assertEqual(vector["status"], "current", vector["id"])
            self.assertIsNotNone(vector["probe"], vector["id"])
            class_name, method_name = vector["probe"].split(".")
            module = importlib.import_module(PROBE_MODULES[class_name])
            cls = getattr(module, class_name)
            self.assertTrue(callable(getattr(cls, method_name, None)), vector["id"])

    def test_lifecycle_traces_and_fresh_reader_discovered(self):
        from test_product_full_lifecycle_ac11 import FullLifecycleAC11Test
        from test_product_handoff_scoped_evidence import HandoffScopedEvidenceTest
        from test_product_negative_traces_ac12 import NegativeTracesAC12Test

        self.assertTrue(callable(getattr(
            FullLifecycleAC11Test, "test_one_attempt_full_lifecycle_continuity")))
        traces = {
            name for name in dir(NegativeTracesAC12Test)
            if name.startswith("test_trace_")
        }
        self.assertEqual(traces, EXPECTED_TRACES)
        self.assertTrue(callable(getattr(
            HandoffScopedEvidenceTest,
            "test_fresh_reader_answers_both_questions_from_mcp_only")))

    def test_correlated_lifecycle_method_passes(self):
        from test_product_full_lifecycle_ac11 import FullLifecycleAC11Test

        _run_case(FullLifecycleAC11Test, "test_one_attempt_full_lifecycle_continuity")

    def test_fresh_reader_questions_verbatim_and_method_passes(self):
        from test_product_handoff_scoped_evidence import HandoffScopedEvidenceTest

        scoped = (ROOT / "tests" / "test_product_handoff_scoped_evidence.py").read_text(
            encoding="utf-8")
        for question in (
            "Can I now pin a 12-character revision?",
            "Has the change shipped?",
        ):
            self.assertIn(question, scoped)
            self.assertIn(question, (ROOT / "docs" / "product" / "trial.md").read_text(
                encoding="utf-8"))
        _run_case(
            HandoffScopedEvidenceTest,
            "test_fresh_reader_answers_both_questions_from_mcp_only")

    def test_authority_separation_behavioral_evidence(self):
        # TB13 (AST-TB-05): suite-size is insufficient; execute specific
        # behavioral cases proving separated authorities.
        from test_product_handoff_approval import HandoffApprovalTest
        from test_product_handoff_evaluation import HandoffEvaluationExpiryTest
        from test_product_handoff_grants import HandoffGrantTest
        from test_product_handoff_mcp import HandoffMcpTest

        # separate owner approval (bound to snapshot) and denial before grant
        _run_case(HandoffApprovalTest, "test_owner_preview_and_approve_binds_exact_snapshot")
        _run_case(HandoffGrantTest, "test_timeline_approval_alone_denies_then_grant_allows")
        # scoped read allowed only with grant; wrong-scope denied
        _run_case(HandoffMcpTest, "test_cross_work_snapshot_denied")
        # expiry / revocation / evaluation completion
        _run_case(HandoffGrantTest, "test_exact_expiry_denies")
        _run_case(HandoffGrantTest, "test_revocation_and_fresh_authorization_for_regrant")
        _run_case(HandoffGrantTest, "test_evaluation_completion_ends_access")
        # implementation authority expiry/revocation separate from read; artifact
        # acceptance alone neither grants read nor terminates valid read
        _run_case(
            HandoffEvaluationExpiryTest,
            "test_accepted_artifact_and_expired_implementation_rights_still_readable_until_evaluation_ends",
        )
        # replay / wrong-scope controls
        _run_case(HandoffApprovalTest, "test_replay_and_conflicting_replay")


if __name__ == "__main__":
    unittest.main()
