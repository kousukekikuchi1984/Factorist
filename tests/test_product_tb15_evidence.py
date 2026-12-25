"""P12-TB15 (#196): assertion-level evidence audit (offline, synthetic).

The 121-position index carries facet-level evidence validated against
an independent expected fixture (`p12_tb15_expected_evidence.json`)
through the shared `validate_tb15_evidence` entry point in
`tb_audit`. A separate execution reconciliation strictly runs every
unique mapped test method so textual claims are never counted as
execution. No product behavior changes.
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
    discover_test_id,
    format_tb15_observed_result,
    resolve_test_class,
    run_case_strict,
    run_cases_strict,
    validate_mandatory_ids,
    validate_tb15_evidence,
)

INDEX = ROOT / "tests" / "fixtures" / "p12_audit_index.json"
EXPECTED = ROOT / "tests" / "fixtures" / "p12_tb15_expected_evidence.json"
SOURCE = ROOT / "tests" / "fixtures" / "p12_tb14_source_criteria.json"
MATRIX = ROOT / "docs" / "p12-rm13-coverage-matrix.md"
AUDIT = ROOT / "docs" / "p12-tb11-audit.md"

FIVE = ["AC01-2", "AC01-3", "AC06-3", "AC09-2", "AC10-1"]


def load_index():
    return json.loads(INDEX.read_text(encoding="utf-8"))


def load_expected():
    return json.loads(EXPECTED.read_text(encoding="utf-8"))


def load_source():
    return json.loads(SOURCE.read_text(encoding="utf-8"))


def positions_by_key(data):
    return {p["position"]: p for p in data["positions"]}


def all_evidence_ids(data):
    return [ev["test_id"] for p in data["positions"] for ev in p.get("evidence", [])]


class TB15EvidenceSchemaTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = load_index()
        cls.expected = load_expected()
        cls.source = load_source()
        cls.positions = cls.data["positions"]
        cls.by = positions_by_key(cls.data)
        cls.exp_by = positions_by_key(cls.expected)

    def problems(self):
        return validate_tb15_evidence(self.data, self.expected, self.source)

    def test_schema_v3_and_121_positions(self):
        self.assertGreaterEqual(self.data.get("schema_version", 0), 3)
        self.assertEqual(len(self.positions), 121)
        by_group = {}
        for p in self.positions:
            by_group.setdefault(p["group"], []).append(p)
        self.assertEqual(len(by_group.get("original", [])), 40)
        self.assertEqual(len(by_group.get("remediation", [])), 45)
        self.assertEqual(len(by_group.get("ac", [])), 36)

    def test_every_facet_matches_independent_expectations(self):
        self.assertEqual(self.problems(), [])

    def test_totals_reported_separately(self):
        positions = len(self.positions)
        links = sum(len(p.get("evidence", [])) for p in self.positions)
        unique = len(set(all_evidence_ids(self.data)))
        proved = sum(
            1 for p in self.positions for ev in p["evidence"] if ev["coverage"] == "proved_offline"
        )
        partial = sum(
            1 for p in self.positions for ev in p["evidence"] if ev["coverage"] == "partial_offline"
        )
        self.assertEqual(positions, 121)
        self.assertEqual(proved + partial, links)
        self.assertGreater(proved, 0)
        self.assertGreater(partial, 0)
        print(
            f"TB15 totals: positions={positions} facets/links={links} "
            f"unique_methods={unique} proved_offline={proved} partial_offline={partial}"
        )

    def test_cross_position_reuse_preserved(self):
        ids = all_evidence_ids(self.data)
        self.assertGreater(len(ids), len(set(ids)), "expected some cross-position reuse")

    def test_five_priority_positions_are_proved_offline(self):
        for pos in FIVE:
            expected_facets = self.exp_by[pos]["facets"]
            self.assertGreaterEqual(len(expected_facets), 2, pos)
            self.assertTrue(
                all(f["coverage"] == "proved_offline" for f in expected_facets), pos
            )
            index_facets = self.by[pos]["evidence"]
            self.assertEqual(
                [ev["facet_id"] for ev in index_facets],
                [f["facet_id"] for f in expected_facets],
                pos,
            )


class TB15BadEvidenceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.expected = load_expected()
        cls.source = load_source()

    def problems_for(self, mutate, position="AC06-3"):
        data = copy.deepcopy(load_index())
        mutate(positions_by_key(data)[position]["evidence"])
        return validate_tb15_evidence(data, self.expected, self.source)

    def test_rejects_dropped_warning_only_facet(self):
        def drop(evidence):
            evidence.pop()

        problems = self.problems_for(drop)
        self.assertTrue(any("AC06-3" in p and "facet_coverage_mismatch" in p for p in problems), problems)

    def test_rejects_irrelevant_substitution_with_count_preserved(self):
        def substitute(evidence):
            evidence[-1]["test_id"] = (
                "tests.test_product_handoff_mcp.HandoffMcpTest."
                "test_discovery_exposes_only_the_granted_read_tool"
            )

        problems = self.problems_for(substitute)
        self.assertTrue(any("AC06-3.f5" in p and "not allowed for facet" in p for p in problems), problems)
        self.assertTrue(any("AC06-3.f5" in p and "not in mapped test class" in p for p in problems), problems)

    def test_rejects_fail_recorded_as_observed_result(self):
        def fail(evidence):
            evidence[-1]["observed_result"] = "FAIL"

        problems = self.problems_for(fail)
        self.assertTrue(any("AC06-3.f5" in p for p in problems), problems)

    def test_rejects_dropped_subclaim_and_invalid_second_method(self):
        def drop_subclaim(evidence):
            evidence[1]["subclaim"] = ""

        problems = self.problems_for(drop_subclaim)
        self.assertTrue(any("subclaim!=expected_facet_description" in p for p in problems), problems)

        def invalid_second(evidence):
            evidence[1]["test_id"] = "tests.test_product_tb11_audit.TB11AuditTest.test_DOES_NOT_EXIST"

        problems = self.problems_for(invalid_second)
        self.assertTrue(any("not discoverable" in p for p in problems), problems)

    def test_rejects_duplicate_facet_and_skipped_execution_claim(self):
        def duplicate(evidence):
            evidence.append(dict(evidence[-1]))

        problems = self.problems_for(duplicate)
        self.assertTrue(any("facet_coverage_mismatch" in p for p in problems), problems)

        def skipped(evidence):
            evidence[-1]["execution"] = {
                "status": "skipped", "tests_run": 1, "failures": 0, "errors": 0,
                "skipped": 1, "expected_failures": 0, "unexpected_successes": 0,
            }

        problems = self.problems_for(skipped)
        self.assertTrue(any("execution claim" in p for p in problems), problems)

    def test_rejects_count_preserving_substitution_on_other_positions(self):
        def substitute(evidence):
            evidence[0]["test_id"] = (
                "tests.test_product_handoff_mcp.HandoffMcpTest."
                "test_discovery_exposes_only_the_granted_read_tool"
            )

        problems = self.problems_for(substitute, position="ORIG-04")
        self.assertTrue(any("ORIG-04.f1" in p and "not allowed for facet" in p for p in problems), problems)

    def test_ast_tb06_missing_assertion_and_dropped_three_of_four(self):
        def drop_one(evidence):
            evidence[-1]["assertion_refs"] = list(evidence[-1]["assertion_refs"][:-1])
            ev = evidence[-1]
            ev["observed_result"] = format_tb15_observed_result(
                ev["facet_id"], ev["test_id"], ev["coverage"], ev["assertion_refs"], ev["execution"]
            )

        problems = self.problems_for(drop_one)
        self.assertTrue(any("AC06-3.f5" in p and "missing required assertion_refs" in p for p in problems), problems)

        def drop_three(evidence):
            evidence[-1]["assertion_refs"] = [evidence[-1]["assertion_refs"][0]]
            ev = evidence[-1]
            ev["observed_result"] = format_tb15_observed_result(
                ev["facet_id"], ev["test_id"], ev["coverage"], ev["assertion_refs"], ev["execution"]
            )

        problems = self.problems_for(drop_three)
        self.assertTrue(any("AC06-3.f5" in p and "missing required assertion_refs" in p for p in problems), problems)
        missing = [p for p in problems if "missing required assertion_refs" in p][0]
        self.assertIn("completed", missing)

    def test_ast_tb06_duplicate_extra_invalid_and_nonpriority(self):
        def duplicate_preserve_length(evidence):
            refs = list(evidence[-1]["assertion_refs"])
            refs[-1] = refs[0]
            evidence[-1]["assertion_refs"] = refs
            ev = evidence[-1]
            ev["observed_result"] = format_tb15_observed_result(
                ev["facet_id"], ev["test_id"], ev["coverage"], ev["assertion_refs"], ev["execution"]
            )

        problems = self.problems_for(duplicate_preserve_length)
        self.assertTrue(any("duplicate assertion_refs" in p for p in problems), problems)
        self.assertTrue(any("missing required assertion_refs" in p for p in problems), problems)

        def extra_invalid(evidence):
            refs = list(evidence[-1]["assertion_refs"]) + ['self.assertTrue(False, "invented")']
            evidence[-1]["assertion_refs"] = refs
            ev = evidence[-1]
            ev["observed_result"] = format_tb15_observed_result(
                ev["facet_id"], ev["test_id"], ev["coverage"], ev["assertion_refs"], ev["execution"]
            )

        problems = self.problems_for(extra_invalid)
        self.assertTrue(any("unexpected assertion_refs" in p for p in problems), problems)

        def nonpriority_drop(evidence):
            evidence[0]["assertion_refs"] = list(evidence[0]["assertion_refs"][:-1])
            ev = evidence[0]
            ev["observed_result"] = format_tb15_observed_result(
                ev["facet_id"], ev["test_id"], ev["coverage"], ev["assertion_refs"], ev["execution"]
            )

        problems = self.problems_for(nonpriority_drop, position="ORIG-01")
        self.assertTrue(any("ORIG-01.f1" in p and "missing required assertion_refs" in p for p in problems), problems)

    def test_ast_tb06_positive_control_unchanged_entry_passes(self):
        data = load_index()
        self.assertEqual(validate_tb15_evidence(data, self.expected, self.source), [])

    def test_ast_tb07_contradictory_result_and_suffix(self):
        def contradictory(evidence):
            evidence[-1]["observed_result"] = evidence[-1]["observed_result"].replace(
                "passed (1 run, no skips/failures/errors)", "FAILED (0 runs, skipped)"
            )

        problems = self.problems_for(contradictory)
        self.assertTrue(any("does not match deterministic execution/identity format" in p for p in problems), problems)

        def suffix(evidence):
            evidence[-1]["observed_result"] = evidence[-1]["observed_result"] + " FAILED despite text"

        problems = self.problems_for(suffix)
        self.assertTrue(any("does not match deterministic execution/identity format" in p for p in problems), problems)

    def test_ast_tb07_bad_counts_skip_error_xfail_and_inconsistent_struct(self):
        def bad_counts(evidence):
            evidence[-1]["execution"] = dict(evidence[-1]["execution"], tests_run=2)

        problems = self.problems_for(bad_counts)
        self.assertTrue(any("strict passed shape" in p for p in problems), problems)

        def skipped(evidence):
            evidence[-1]["execution"] = {
                "status": "skipped", "tests_run": 1, "failures": 0, "errors": 0,
                "skipped": 1, "expected_failures": 0, "unexpected_successes": 0,
            }

        problems = self.problems_for(skipped)
        self.assertTrue(any("strict passed shape" in p for p in problems), problems)

        def errored(evidence):
            evidence[-1]["execution"] = dict(evidence[-1]["execution"], errors=1)

        problems = self.problems_for(errored)
        self.assertTrue(any("strict passed shape" in p for p in problems), problems)

        def xfail(evidence):
            evidence[-1]["execution"] = dict(evidence[-1]["execution"], expected_failures=1)

        problems = self.problems_for(xfail)
        self.assertTrue(any("strict passed shape" in p for p in problems), problems)

        def inconsistent_struct(evidence):
            evidence[-1]["execution"] = dict(evidence[-1]["execution"], status="failed")

        problems = self.problems_for(inconsistent_struct)
        self.assertTrue(any("strict passed shape" in p for p in problems), problems)

    def test_old_three_negative_controls_still_rejected(self):
        # preserved controls: dropped facet, irrelevant method, literal FAIL
        def drop(evidence):
            evidence.pop()

        self.assertTrue(any("facet_coverage_mismatch" in p for p in self.problems_for(drop)), self.problems_for(drop))

        def replace(evidence):
            evidence[-1]["test_id"] = "tests.test_product_handoff_mcp.HandoffMcpTest.test_discovery_exposes_only_the_granted_read_tool"

        self.assertTrue(any("not allowed for facet" in p for p in self.problems_for(replace)), self.problems_for(replace))

        def literal_fail(evidence):
            evidence[-1]["observed_result"] = "FAIL"

        self.assertTrue(any("observed_result" in p for p in self.problems_for(literal_fail)), self.problems_for(literal_fail))

    def test_valid_reuse_across_positions_is_allowed(self):
        data = load_index()
        self.assertEqual(validate_tb15_evidence(data, self.expected, self.source), [])
        used_in = {}
        for p in data["positions"]:
            for ev in p["evidence"]:
                used_in.setdefault(ev["test_id"], set()).add(p["position"])
        self.assertTrue(any(len(v) > 1 for v in used_in.values()))

    def test_strict_runner_rejects_skipped_and_unexecuted(self):
        class _Skip(unittest.TestCase):
            def check_skip(self):
                self.skipTest("skip")

        with self.assertRaises(RuntimeError) as ctx:
            run_case_strict(_Skip, "check_skip")
        self.assertIn("skipped", str(ctx.exception))


class TB15ExecutionReconciliationTest(unittest.TestCase):
    def test_every_unique_mapped_test_passes_strictly(self):
        data = load_index()
        expected = load_expected()
        source = load_source()
        self.assertEqual(validate_tb15_evidence(data, expected, source), [])
        unique_ids = sorted(set(all_evidence_ids(data)))
        # Guard against recursive discovery: mapped evidence must never
        # point back into this audit module itself.
        for tid in unique_ids:
            self.assertNotIn("test_product_tb15_evidence", tid)
        by_class = {}
        for tid in unique_ids:
            cls, method_name = resolve_test_class(tid)
            self.assertIsNotNone(cls, tid)
            by_class.setdefault(cls, []).append(method_name)
        executed = 0
        for cls in sorted(by_class, key=lambda c: c.__name__):
            methods = sorted(by_class[cls])
            result = run_cases_strict(cls, methods)
            executed += result.testsRun
        self.assertEqual(executed, len(unique_ids))
        print(f"TB15 execution reconciliation: {executed} unique mapped tests passed strictly")

    def test_unreachable_sibling_branch_reference_detected_by_trace(self):
        # Focused negative control (no general tracing framework):
        # an assertion ref in class source but in an unreachable
        # sibling branch (same helper, different branch) is not hit.
        # Legitimate helper assertions that ARE reached remain allowed.
        import collections, inspect, sys as _sys, re as _re
        from tb_audit import resolve_test_class

        # Deterministic: omitted_inherits takes completed_inherited branch;
        # the held_unsupported assertion exists in same helper but is not reached.
        bad_tid = 'tests.test_product_observation_policy_matrix.ObservationPolicyMatrixTest.test_binding_matrix_omitted_inherits'
        bad_ref = 'self.assertEqual(outcome["state"], "held", (name, outcome))'
        # Same assertion is legitimately reached by the partial (held) row.
        good_tid = 'tests.test_product_observation_policy_matrix.ObservationPolicyMatrixTest.test_binding_matrix_partial'
        good_ref = bad_ref

        def reached(test_id, ref):
            cls, name = resolve_test_class(test_id)
            self.assertIsNotNone(cls)
            files = {inspect.getfile(cls)}
            lines, start = inspect.getsourcelines(cls)
            src = ''.join(lines)
            pat = r'\s+'.join(map(_re.escape, ref.split()))
            possible = [start + src.count('\n', 0, x.start()) for x in _re.finditer(pat, src)]
            self.assertTrue(possible, (test_id, ref))
            hits = collections.defaultdict(set)

            class R(unittest.TestResult):
                active = None
                def startTest(self, t):
                    super().startTest(t); self.active = t.id()
                def stopTest(self, t):
                    self.active = None; super().stopTest(t)
            r = R()
            def monitor(code, line):
                if code.co_filename in files and r.active:
                    hits[r.active].add((code.co_filename, line))
            mon = _sys.monitoring
            tool = 5
            mon.use_tool_id(tool, 'tb15reach')
            mon.register_callback(tool, mon.events.LINE, monitor)
            try:
                for f in vars(cls).values():
                    if hasattr(f, '__code__'):
                        mon.set_local_events(tool, f.__code__, mon.events.LINE)
                unittest.TestSuite([cls(name)]).run(r)
            finally:
                for f in vars(cls).values():
                    if hasattr(f, '__code__'):
                        try:
                            mon.set_local_events(tool, f.__code__, 0)
                        except Exception:
                            pass
                try:
                    mon.register_callback(tool, mon.events.LINE, None)
                except Exception:
                    pass
                try:
                    mon.free_tool_id(tool)
                except Exception:
                    pass
            self.assertTrue(r.wasSuccessful())
            return any(any((inspect.getfile(cls), i) in hs for hs in hits.values()) for i in possible)

        self.assertFalse(reached(bad_tid, bad_ref), 'unreachable sibling branch was reported as reached')
        self.assertTrue(reached(good_tid, good_ref), 'legitimate reached helper assertion was not detected')

    def test_replay_ast_tb_controls_and_mandatory_evidence(self):
        from test_product_tb12_audit import TB12AuditStructuralTest

        for name in [
            "test_ast_tb01_second_semicolon_ref_false_pass_reproduced_and_fixed",
            "test_ast_tb02_owner_mutation_false_pass_reproduced_and_fixed",
            "test_reference_validation_rejects_late_and_malformed_entries",
            "test_owner_map_rejects_swapped_or_wrong_source",
        ]:
            run_case_strict(TB12AuditStructuralTest, name)

        from test_product_tb13_audit import (
            MANDATORY_AUTHORITY,
            MANDATORY_FRESH_READER,
            MANDATORY_LIFECYCLE,
            MANDATORY_NEGATIVE_TRACES,
            TB13MandatoryExecutionTest,
            TB13RunnerTest,
            mandatory_vectors,
        )
        from test_product_negative_traces_ac12 import NegativeTracesAC12Test

        for cls, name in [
            (TB13RunnerTest, "test_ast_tb03_skipped_false_pass_reproduced_and_fixed"),
            (TB13RunnerTest, "test_runner_rejects_xfail_unexpected_success_and_zero_runs"),
            (TB13RunnerTest, "test_runner_preserves_diagnostics"),
            (TB13MandatoryExecutionTest, "test_negative_control_substitution_preserves_count_but_is_rejected"),
        ]:
            run_case_strict(cls, name)

        expected_traces = [
            f"tests.test_product_negative_traces_ac12.NegativeTracesAC12Test.{n}"
            for n in sorted(n for n in dir(NegativeTracesAC12Test) if n.startswith("test_trace_"))
        ]
        self.assertEqual(validate_mandatory_ids(MANDATORY_NEGATIVE_TRACES, expected_traces), [])
        for tid in MANDATORY_LIFECYCLE + MANDATORY_FRESH_READER + MANDATORY_NEGATIVE_TRACES + MANDATORY_AUTHORITY:
            ok, _ = discover_test_id(tid)
            self.assertTrue(ok, tid)
        vectors = mandatory_vectors()
        self.assertEqual(len(vectors), 12)
        for _vid, probe in vectors:
            mod_name, cls_name, method_name = probe.rsplit(".", 2)
            mod = __import__(mod_name, fromlist=[cls_name])
            cls = getattr(mod, cls_name)
            run_case_strict(cls, method_name)

    def test_d1_d7_and_no_go(self):
        matrix = MATRIX.read_text(encoding="utf-8")
        audit = AUDIT.read_text(encoding="utf-8")
        self.assertIn("#39 remains OPEN / BLOCKED / NO-GO", matrix)
        self.assertIn("No live trial was run", matrix)
        self.assertIn("BLOCKED", audit)
        for d in ["D1", "D2", "D3", "D4", "D5", "D6", "D7"]:
            self.assertIn(f"| {d} |", matrix)


if __name__ == "__main__":
    unittest.main()
