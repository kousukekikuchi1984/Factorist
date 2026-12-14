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
            },
        )
        for name, findings in mutations.items():
            self.assertTrue(findings, f"mutation {name} went undetected")


class RegistryTest(unittest.TestCase):
    def test_committed_registry_is_valid(self):
        self.assertEqual(compat.validate_registry(REGISTRY, MANIFEST), [])

    def test_baseline_matches_manifest_pins_and_has_evidence(self):
        baseline = next(
            row
            for row in REGISTRY["configurations"]
            if row["id"] == REGISTRY["baseline_id"]
        )
        pinned = {c["name"]: c["commit"] for c in MANIFEST["components"]}
        for name, commit in pinned.items():
            self.assertEqual(baseline["components"][name]["commit"], commit)
        self.assertTrue(baseline["evidence"])
        self.assertIn("baseline", baseline["categories"])
        self.assertIn("coordinated", baseline["categories"])

    def test_alpha2_row_distinguishes_tag_from_investigated_commit(self):
        row = next(
            r for r in REGISTRY["configurations"] if r["id"] == "delegist-alpha.2"
        )
        pinned_delegist = next(
            c for c in MANIFEST["components"] if c["name"] == "Delegist"
        )["commit"]
        entry = row["components"]["Delegist"]
        self.assertNotEqual(entry["commit"], pinned_delegist)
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
        ]
        summary = compat.summarize(results)
        self.assertEqual(summary["compatible"], 1)
        self.assertEqual(summary["incompatible"], 1)
        self.assertEqual(summary["untested"], 2)
        self.assertEqual(summary["total"], 4)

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

    def test_evaluating_a_candidate_does_not_mutate_the_registry(self):
        registry = copy.deepcopy(REGISTRY)
        before = copy.deepcopy(registry)
        # Simulate candidate evaluation over a registry copy: building a
        # row manifest and summarizing results must not touch the baseline.
        row_manifest = compat.build_row_manifest(
            MANIFEST, registry["configurations"][1]
        )
        self.assertEqual(len(row_manifest["components"]), 3)
        compat.summarize([{"id": "candidate", "result": "incompatible"}])
        self.assertEqual(registry, before)


if __name__ == "__main__":
    unittest.main()
