"""P12-TB13 (#191): execution + authority-separation audit (offline, synthetic).

Addresses AST-TB-03 and AST-TB-05. Reproduces the skipped-test false
pass in the baseline runner, hardens mandatory-case execution, and
replaces suite-size-only authority evidence with behavioral assertions.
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


VECTORS = ROOT / "tests" / "fixtures" / "trust-boundary-vectors.json"

MANDATORY_NEGATIVE_TRACES = [
    "tests.test_product_negative_traces_ac12.NegativeTracesAC12Test.test_trace_changed_snapshot_reopen",
    "tests.test_product_negative_traces_ac12.NegativeTracesAC12Test.test_trace_missing_authority_reopen",
    "tests.test_product_negative_traces_ac12.NegativeTracesAC12Test.test_trace_model_substitution_reopen_replay",
    "tests.test_product_negative_traces_ac12.NegativeTracesAC12Test.test_trace_quota_exhaustion_reopen",
    "tests.test_product_negative_traces_ac12.NegativeTracesAC12Test.test_trace_revoked_access_reopen",
    "tests.test_product_negative_traces_ac12.NegativeTracesAC12Test.test_trace_stale_evidence_reopen",
    "tests.test_product_negative_traces_ac12.NegativeTracesAC12Test.test_trace_unmatched_charges_reopen",
]

MANDATORY_LIFECYCLE = [
    "tests.test_product_full_lifecycle_ac11.FullLifecycleAC11Test.test_one_attempt_full_lifecycle_continuity",
]

MANDATORY_FRESH_READER = [
    "tests.test_product_handoff_scoped_evidence.HandoffScopedEvidenceTest.test_fresh_reader_answers_both_questions_from_mcp_only",
]

MANDATORY_AUTHORITY = [
    "tests.test_product_handoff_approval.HandoffApprovalTest.test_owner_preview_and_approve_binds_exact_snapshot",
    "tests.test_product_handoff_grants.HandoffGrantTest.test_timeline_approval_alone_denies_then_grant_allows",
    "tests.test_product_handoff_mcp.HandoffMcpTest.test_cross_work_snapshot_denied",
    "tests.test_product_handoff_grants.HandoffGrantTest.test_exact_expiry_denies",
    "tests.test_product_handoff_grants.HandoffGrantTest.test_revocation_and_fresh_authorization_for_regrant",
    "tests.test_product_handoff_grants.HandoffGrantTest.test_evaluation_completion_ends_access",
    "tests.test_product_handoff_evaluation.HandoffEvaluationExpiryTest.test_accepted_artifact_and_expired_implementation_rights_still_readable_until_evaluation_ends",
    "tests.test_product_handoff_approval.HandoffApprovalTest.test_replay_and_conflicting_replay",
]


def normalize_probe_id(probe: str) -> str:
    class_name, method_name = probe.split(".")
    mod = PROBE_MODULES[class_name]
    mod = mod if mod.startswith("tests.") else f"tests.{mod}"
    return f"{mod}.{class_name}.{method_name}"


MANDATORY_VECTORS = None


def mandatory_vectors():
    global MANDATORY_VECTORS
    if MANDATORY_VECTORS is None:
        data = json.loads(VECTORS.read_text(encoding="utf-8"))
        out = []
        for v in data["vectors"]:
            if v["status"] != "current":
                continue
            out.append((v["id"], normalize_probe_id(v["probe"])))
        MANDATORY_VECTORS = out
    return MANDATORY_VECTORS


def baseline_run_case_weak(cls, method):
    """Pre-TB13 runner: treats skip/xfail as success (false pass)."""
    case = cls(method)
    result = unittest.TestResult()
    case.run(result)
    assert result.wasSuccessful(), (result.failures, result.errors)


class _SkipCase(unittest.TestCase):
    def check_skip(self):
        self.skipTest("boom")


class _XFailCase(unittest.TestCase):
    @unittest.expectedFailure
    def check_xfail(self):
        self.assertTrue(False)


class _UnexpectedSuccessCase(unittest.TestCase):
    @unittest.expectedFailure
    def check_unexpected_success(self):
        self.assertTrue(True)


class _SubtestSkipCase(unittest.TestCase):
    def check_subtest_skip(self):
        with self.subTest(i=1):
            self.skipTest("sub")


class TB13RunnerTest(unittest.TestCase):
    def test_ast_tb03_skipped_false_pass_reproduced_and_fixed(self):
        # Baseline weak runner false pass on skip.
        baseline_run_case_weak(_SkipCase, "check_skip")  # no exception

        with self.assertRaises(RuntimeError) as ctx:
            run_case_strict(_SkipCase, "check_skip")
        self.assertIn("skipped", str(ctx.exception))

    def test_runner_rejects_xfail_unexpected_success_and_zero_runs(self):
        with self.assertRaises(RuntimeError) as ctx:
            run_case_strict(_XFailCase, "check_xfail")
        self.assertIn("expectedFailures", str(ctx.exception))

        with self.assertRaises(RuntimeError) as ctx:
            run_case_strict(_UnexpectedSuccessCase, "check_unexpected_success")
        self.assertIn("unexpectedSuccesses", str(ctx.exception))

        # zero executions: force a case whose run() never starts a test.
        class _ZeroRun(unittest.TestCase):
            def check_never(self):
                pass

            def run(self, result=None):
                if result is None:
                    result = self.defaultTestResult()
                # do not call startTest/stopTest: testsRun stays 0
                return result

        with self.assertRaises(RuntimeError) as ctx:
            run_case_strict(_ZeroRun, "check_never")
        self.assertIn("testsRun=0", str(ctx.exception))

        # explicit: a skip via subtest is also rejected.
        with self.assertRaises(RuntimeError) as ctx:
            run_case_strict(_SubtestSkipCase, "check_subtest_skip")
        self.assertIn("skipped", str(ctx.exception))

    def test_runner_preserves_diagnostics(self):
        class _Fail(unittest.TestCase):
            def check_fail(self):
                self.assertEqual(1, 2)

        with self.assertRaises(RuntimeError) as ctx:
            run_case_strict(_Fail, "check_fail")
        msg = str(ctx.exception)
        self.assertIn("failures=1", msg)
        self.assertIn("_Fail.check_fail", msg)


class TB13MandatoryExecutionTest(unittest.TestCase):
    def test_mandatory_case_lists_are_exact_and_disjointly_accounted(self):
        # Independent source for traces: actual test_trace_* methods on the class.
        from test_product_negative_traces_ac12 import NegativeTracesAC12Test
        expected_traces = [
            f"tests.test_product_negative_traces_ac12.NegativeTracesAC12Test.{name}"
            for name in sorted(n for n in dir(NegativeTracesAC12Test) if n.startswith("test_trace_"))
        ]
        self.assertEqual(validate_mandatory_ids(MANDATORY_NEGATIVE_TRACES, expected_traces), [])

        expected_lifecycle = [
            "tests.test_product_full_lifecycle_ac11.FullLifecycleAC11Test.test_one_attempt_full_lifecycle_continuity",
        ]
        expected_fresh = [
            "tests.test_product_handoff_scoped_evidence.HandoffScopedEvidenceTest.test_fresh_reader_answers_both_questions_from_mcp_only",
        ]
        self.assertEqual(validate_mandatory_ids(MANDATORY_LIFECYCLE, expected_lifecycle), [])
        self.assertEqual(validate_mandatory_ids(MANDATORY_FRESH_READER, expected_fresh), [])

        vectors = mandatory_vectors()
        self.assertEqual(len(vectors), 12)
        self.assertEqual(len({v[0] for v in vectors}), 12)
        self.assertEqual(len({v[1] for v in vectors}), 12)
        # Independent vector source is the fixture itself (status+probe fields).
        data = json.loads(VECTORS.read_text(encoding="utf-8"))
        expected_vectors = [
            (v["id"], normalize_probe_id(v["probe"]))
            for v in data["vectors"] if v["status"] == "current"
        ]
        self.assertEqual(vectors, expected_vectors)

        # No duplicate accounting across mandatory categories (except known
        # overlap: TB-V12 uses the quota-exhaustion trace as its probe).
        all_ids = list(MANDATORY_NEGATIVE_TRACES) + MANDATORY_LIFECYCLE + MANDATORY_FRESH_READER + [v[1] for v in vectors] + MANDATORY_AUTHORITY
        overlap = {x for x in all_ids if all_ids.count(x) > 1}
        allowed_overlap = {
            "tests.test_product_negative_traces_ac12.NegativeTracesAC12Test.test_trace_quota_exhaustion_reopen",
        }
        self.assertEqual(overlap, allowed_overlap)
        self.assertEqual(len(set(all_ids)), len(all_ids) - len(allowed_overlap))

    def test_mandatory_cases_discoverable_and_not_substituted(self):
        # Discovery exists, but execution is verified separately below.
        for tid in MANDATORY_NEGATIVE_TRACES + MANDATORY_LIFECYCLE + MANDATORY_FRESH_READER + MANDATORY_AUTHORITY:
            ok, obj = discover_test_id(tid)
            self.assertTrue(ok, tid)
            self.assertTrue(callable(obj))

        # Negative control (real validator): count-preserving substitution is rejected.
        from test_product_negative_traces_ac12 import NegativeTracesAC12Test
        expected_traces = [
            f"tests.test_product_negative_traces_ac12.NegativeTracesAC12Test.{name}"
            for name in sorted(n for n in dir(NegativeTracesAC12Test) if n.startswith("test_trace_"))
        ]
        substituted = list(expected_traces)
        substituted[0] = MANDATORY_LIFECYCLE[0]  # preserves count
        problems = validate_mandatory_ids(substituted, expected_traces)
        self.assertTrue(problems)
        self.assertTrue(any("identity_mismatch" in p or "missing=" in p or "extra=" in p for p in problems), problems)

        # missing case detected
        missing = list(expected_traces[:-1])
        problems = validate_mandatory_ids(missing, expected_traces)
        self.assertTrue(problems)
        self.assertIn("count_mismatch", problems)

        # duplicate case detected
        duped = list(expected_traces) + [expected_traces[0]]
        problems = validate_mandatory_ids(duped, expected_traces)
        self.assertTrue(problems)

    def test_execute_all_mandatory_lifecycle_traces_vectors_and_fresh_reader(self):
        # Actual execution (not discovery). Each case run via strict runner.
        for tid in MANDATORY_LIFECYCLE + MANDATORY_FRESH_READER + MANDATORY_NEGATIVE_TRACES:
            ok, method = discover_test_id(tid)
            self.assertTrue(ok, tid)
            # method is bound to class? discover_test_id returns the function.
            mod_name, cls_name, method_name = tid.rsplit(".", 2)
            mod = __import__(mod_name, fromlist=[cls_name])
            cls = getattr(mod, cls_name)
            run_case_strict(cls, method_name)

        # vectors: execute current probes (strict). Skip IDs already executed.
        executed = set(MANDATORY_LIFECYCLE + MANDATORY_FRESH_READER + MANDATORY_NEGATIVE_TRACES)
        for vector_id, probe_id in mandatory_vectors():
            if probe_id in executed:
                continue
            mod_name, cls_name, method_name = probe_id.rsplit(".", 2)
            mod = __import__(mod_name, fromlist=[cls_name])
            cls = getattr(mod, cls_name)
            run_case_strict(cls, method_name)
            executed.add(probe_id)

    def test_authority_separation_behavioral_assertions(self):
        # Replaces suite-size-only evidence (AST-TB-05).
        for tid in MANDATORY_AUTHORITY:
            mod_name, cls_name, method_name = tid.rsplit(".", 2)
            mod = __import__(mod_name, fromlist=[cls_name])
            cls = getattr(mod, cls_name)
            run_case_strict(cls, method_name)

        # artifact acceptance alone neither grants read access nor terminates
        # an otherwise valid read: proven by the evaluation case above.
        # wrong-scope and replay controls are included in MANDATORY_AUTHORITY.
        self.assertIn(
            "tests.test_product_handoff_mcp.HandoffMcpTest.test_cross_work_snapshot_denied",
            MANDATORY_AUTHORITY,
        )
        self.assertIn(
            "tests.test_product_handoff_approval.HandoffApprovalTest.test_replay_and_conflicting_replay",
            MANDATORY_AUTHORITY,
        )

    def test_fresh_reader_questions_verbatim(self):
        scoped = (ROOT / "tests" / "test_product_handoff_scoped_evidence.py").read_text(encoding="utf-8")
        trial = (ROOT / "docs" / "product" / "trial.md").read_text(encoding="utf-8")
        for question in ("Can I now pin a 12-character revision?", "Has the change shipped?"):
            self.assertIn(question, scoped)
            self.assertIn(question, trial)

    def test_negative_control_substitution_preserves_count_but_is_rejected(self):
        # Preserves count while substituting an unrelated case => real validator rejects.
        from test_product_negative_traces_ac12 import NegativeTracesAC12Test
        expected = [
            f"tests.test_product_negative_traces_ac12.NegativeTracesAC12Test.{name}"
            for name in sorted(n for n in dir(NegativeTracesAC12Test) if n.startswith("test_trace_"))
        ]
        self.assertEqual(validate_mandatory_ids(MANDATORY_NEGATIVE_TRACES, expected), [])

        substituted = list(expected)
        substituted[3] = "tests.test_product_handoff_approval.HandoffApprovalTest.test_non_owner_preview_denied"
        self.assertEqual(len(substituted), len(expected))  # count preserved
        problems = validate_mandatory_ids(substituted, expected)
        self.assertTrue(any("identity_mismatch" in p or "missing=" in p or "extra=" in p for p in problems), problems)

        removed = expected[:-1] + ["tests.test_product_handoff_approval.HandoffApprovalTest.test_non_owner_preview_denied"]
        self.assertEqual(len(removed), len(expected))
        self.assertTrue(validate_mandatory_ids(removed, expected))

    def test_p11_p12_rehearsals_discoverable_for_ci(self):
        # Keep original P11 and P12 rehearsals; verify offline CI discovery.
        rehearsal_files = [
            ROOT / "tests" / "run_product_p11.py",
            ROOT / "tests" / "test_product_rehearsal_p12w.py",
        ]
        for p in rehearsal_files:
            self.assertTrue(p.exists(), p)
        ok, _ = discover_test_id("tests.test_product_rehearsal_p12w.P12WRehearsalTest.test_full_rehearsal_admission_to_mcp_continuity")
        self.assertTrue(ok)
        # CI workflow still has P11 job.
        wf = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("product-p11", wf)
        self.assertIn("run_product_p11.py", wf)


if __name__ == "__main__":
    unittest.main()
