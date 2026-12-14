import copy
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

import compatibility_host as compat  # noqa: E402

EXPECTATIONS = compat.load_json(
    ROOT / "tests/fixtures/contract-expectations.json"
)
MANIFEST = compat.load_json(ROOT / "workspace/manifest.json")
REGISTRY = compat.load_json(ROOT / "workspace/compatibility.json")

PINNED_HELP = (
    "delegist --version\n"
    "delegist doctor\n"
    "delegist models --agent codex|claude|opencode --cwd DIR\n"
    "delegist run --agent codex|claude|opencode [--model ID] --task ID --cwd DIR --prompt-file FILE\n"
)
ALPHA2_HELP = (
    "delegist --version\n"
    "delegist doctor\n"
    "delegist run --agent codex|claude|opencode --task ID --cwd DIR --prompt-file FILE\n"
)


def codes(findings):
    return [finding["code"] for finding in findings]


class DetectorTest(unittest.TestCase):
    def test_valid_allocist_decision_has_no_findings(self):
        decision = compat._valid_allocist_decision()
        self.assertEqual(
            compat.validate_allocist_decision(decision, 0, EXPECTATIONS), []
        )

    def test_missing_binding_field_is_detected_with_path(self):
        decision = compat._valid_allocist_decision()
        del decision["outcome"]["binding"]["selector"]
        findings = compat.validate_allocist_decision(decision, 0, EXPECTATIONS)
        self.assertIn("missing_required_field", codes(findings))
        self.assertIn(
            "outcome.binding.selector", [f["detail"] for f in findings]
        )

    def test_unknown_outcome_kind_is_detected(self):
        decision = compat._valid_allocist_decision()
        decision["outcome"]["kind"] = "Chosen"
        findings = compat.validate_allocist_decision(decision, 0, EXPECTATIONS)
        self.assertIn("unknown_state", codes(findings))

    def test_unknown_receipt_status_and_exit_mismatch_are_detected(self):
        findings = compat.validate_delegist_receipt(
            {"status": "succeeded"}, 0, EXPECTATIONS
        )
        self.assertIn("unknown_state", codes(findings))
        findings = compat.validate_delegist_receipt(
            {"status": "completed"}, 1, EXPECTATIONS
        )
        self.assertIn("exit_code_mismatch", codes(findings))
        self.assertEqual(
            compat.validate_delegist_receipt(
                {"status": "completed", "id": "x"}, 0, EXPECTATIONS
            ),
            [],
        )

    def test_missing_capabilities_detected_from_help_text(self):
        self.assertEqual(
            compat.validate_delegist_capabilities(PINNED_HELP, EXPECTATIONS), []
        )
        findings = compat.validate_delegist_capabilities(
            ALPHA2_HELP, EXPECTATIONS
        )
        self.assertEqual(codes(findings), ["missing_capability"] * 2)
        details = " ".join(f["detail"] for f in findings)
        self.assertIn("delegist.models", details)
        self.assertIn("delegist.run_model_selection", details)

    def test_contextist_missing_checkpoint_is_detected(self):
        read_result = {
            "head": {"revision": 1, "generation": 1},
            "mandatory": {
                "objectives": [],
                "constraints": [],
                "evidence": [],
                "questions": [],
            },
        }
        findings = compat.validate_contextist_read(read_result, EXPECTATIONS)
        self.assertIn("missing_required_field", codes(findings))
        self.assertIn(
            "mandatory.checkpoint", [f["detail"] for f in findings]
        )

    def test_wrong_shaped_documents_are_detected(self):
        decision = compat._valid_allocist_decision()
        decision["outcome"] = "Selected"
        findings = compat.validate_allocist_decision(decision, 0, EXPECTATIONS)
        self.assertIn("wrong_type", codes(findings))
        decision = compat._valid_allocist_decision()
        decision["outcome"]["binding"] = "res-1"
        findings = compat.validate_allocist_decision(decision, 0, EXPECTATIONS)
        self.assertIn("wrong_type", codes(findings))
        self.assertNotIn("missing_required_field", codes(findings))
        read_result = {
            "head": "x",
            "mandatory": [],
        }
        findings = compat.validate_contextist_read(read_result, EXPECTATIONS)
        self.assertEqual(codes(findings).count("wrong_type"), 2)

    def test_every_deliberate_regression_is_detected(self):
        mutations = compat.deliberate_regression_findings(EXPECTATIONS)
        self.assertEqual(
            set(mutations),
            {
                "allocist_missing_binding_selector",
                "allocist_unknown_outcome_kind",
                "delegist_unknown_status",
                "delegist_missing_models_capability",
                "contextist_missing_checkpoint",
                "allocist_outcome_wrong_type",
                "contextist_head_wrong_type",
            },
        )
        for name, findings in mutations.items():
            self.assertTrue(findings, f"mutation {name} went undetected")


class RegistryTest(unittest.TestCase):
    def test_committed_registry_is_valid(self):
        self.assertEqual(compat.validate_registry(REGISTRY, MANIFEST), [])

    def test_baseline_has_evidence_and_may_diverge_from_tracking(self):
        baseline = next(
            row
            for row in REGISTRY["configurations"]
            if row["id"] == REGISTRY["baseline_id"]
        )
        self.assertTrue(baseline["evidence"])
        self.assertTrue(baseline["tested"])
        self.assertIn("baseline", baseline["categories"])
        self.assertIn("coordinated", baseline["categories"])
        # Tracking (manifest) may move to a new candidate without forcing
        # promotion: divergence stays valid and the baseline is untouched.
        before = copy.deepcopy(baseline["components"])
        tracking = copy.deepcopy(MANIFEST)
        for component in tracking["components"]:
            if component["name"] == "Allocist":
                component["commit"] = "0" * 40
        self.assertEqual(compat.validate_registry(REGISTRY, tracking), [])
        self.assertEqual(baseline["components"], before)

    def test_alpha2_row_distinguishes_tag_from_investigated_commit(self):
        row = next(
            r for r in REGISTRY["configurations"] if r["id"] == "delegist-alpha.2"
        )
        pinned_delegist = next(
            c for c in MANIFEST["components"] if c["name"] == "Delegist"
        )["commit"]
        entry = row["components"]["Delegist"]
        self.assertNotEqual(entry["commit"], pinned_delegist)
        self.assertNotEqual(entry["tag_object"], entry["commit"])
        self.assertEqual(entry["tag"], "v0.1.0-alpha.2")
        self.assertEqual(len(entry["tag_object"]), len(pinned_delegist))
        self.assertIn("single-component", row["categories"])
        self.assertIn("older-version", row["categories"])
        self.assertEqual(row["expected"], "incompatible")
        # Only Delegist differs from the baseline configuration.
        baseline = next(
            r for r in REGISTRY["configurations"] if r["id"] == "baseline"
        )
        for name in ("Allocist", "Contextist"):
            self.assertEqual(
                row["components"][name]["commit"],
                baseline["components"][name]["commit"],
            )

    def test_tested_row_without_probe_scope_is_invalid(self):
        registry = copy.deepcopy(REGISTRY)
        registry["configurations"][0]["probe_scope"] = []
        errors = compat.validate_registry(registry, MANIFEST)
        self.assertTrue(any("probe_scope" in e for e in errors), errors)

    def test_short_commit_is_invalid(self):
        registry = copy.deepcopy(REGISTRY)
        registry["configurations"][0]["components"]["Allocist"]["commit"] = "891abe3"
        errors = compat.validate_registry(registry, MANIFEST)
        self.assertTrue(any("hex" in e for e in errors), errors)

    def test_path_unsafe_configuration_id_is_invalid(self):
        registry = copy.deepcopy(REGISTRY)
        registry["configurations"][0]["id"] = "../escape"
        registry["baseline_id"] = "../escape"
        errors = compat.validate_registry(registry, MANIFEST)
        self.assertTrue(any("id must match" in e for e in errors), errors)

    def test_untested_baseline_is_invalid(self):
        registry = copy.deepcopy(REGISTRY)
        registry["configurations"][0]["tested"] = False
        errors = compat.validate_registry(registry, MANIFEST)
        self.assertTrue(any("baseline" in e and "tested" in e for e in errors), errors)

    def test_baseline_without_evidence_is_invalid(self):
        registry = copy.deepcopy(REGISTRY)
        registry["configurations"][0]["evidence"] = []
        errors = compat.validate_registry(registry, MANIFEST)
        self.assertTrue(any("evidence" in e for e in errors), errors)

    def test_build_row_manifest_replaces_only_commits(self):
        row = REGISTRY["configurations"][1]
        row_manifest = compat.build_row_manifest(MANIFEST, row)
        for component in row_manifest["components"]:
            self.assertEqual(
                component["commit"], row["components"][component["name"]]["commit"]
            )
        # The source manifest is untouched (candidate evaluation is pure).
        self.assertEqual(
            MANIFEST["components"][0]["commit"],
            "fafc9aabac3a890d990171e2d7a3becee2d7a40d447a06fe9a59742a31633e1a",
        )


class SummaryTest(unittest.TestCase):
    def test_untested_rows_are_never_counted_as_passing(self):
        results = [
            {"id": "a", "result": "compatible"},
            {"id": "b", "result": "incompatible"},
            {"id": "c"},  # never probed
            {"id": "d", "result": None},
            {"id": "e", "tested": False, "result": "compatible"},  # stray result
        ]
        summary = compat.summarize(results)
        self.assertEqual(summary["compatible"], 1)
        self.assertEqual(summary["incompatible"], 1)
        self.assertEqual(summary["untested"], 3)
        self.assertEqual(summary["total"], 5)

    def test_expectation_requires_an_actual_probe_result(self):
        self.assertTrue(
            compat.expectation_met({"expected": "compatible"}, "compatible")
        )
        self.assertFalse(
            compat.expectation_met({"expected": "compatible"}, "untested")
        )
        self.assertFalse(
            compat.expectation_met({"expected": "compatible"}, "incompatible")
        )
        self.assertTrue(
            compat.expectation_met({"expected": "incompatible"}, "incompatible")
        )
        self.assertFalse(
            compat.expectation_met({"expected": "incompatible"}, "compatible")
        )
        self.assertFalse(
            compat.expectation_met(
                {"expected": "compatible", "tested": False}, "compatible"
            )
        )

    def test_probe_error_cannot_satisfy_an_incompatible_expectation(self):
        row = {"expected": "incompatible", "tested": True}
        genuine = [{"component": "Delegist", "code": "missing_capability", "detail": "x"}]
        crashed = [{"component": "Delegist", "code": "probe_error", "detail": "boom"}]
        self.assertTrue(
            compat.expectation_met_with_findings(row, "incompatible", genuine)
        )
        self.assertFalse(
            compat.expectation_met_with_findings(row, "incompatible", crashed)
        )
        self.assertFalse(
            compat.expectation_met_with_findings(row, "incompatible", [])
        )

    def test_registry_helpers_do_not_mutate_their_inputs(self):
        registry = copy.deepcopy(REGISTRY)
        before = copy.deepcopy(registry)
        self.assertEqual(compat.validate_registry(registry, MANIFEST), [])
        row_manifest = compat.build_row_manifest(
            MANIFEST, registry["configurations"][1]
        )
        # Mutating the built manifest must not leak into the source or registry.
        row_manifest["components"][0]["commit"] = "f" * 64
        self.assertEqual(registry, before)
        self.assertEqual(
            MANIFEST["components"][0]["commit"],
            "fafc9aabac3a890d990171e2d7a3becee2d7a40d447a06fe9a59742a31633e1a",
        )


if __name__ == "__main__":
    unittest.main()
