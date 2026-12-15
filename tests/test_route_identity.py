"""P12-H: pre-dispatch route identity checks D1-D3 (offline, test-only).

Reference evaluator for docs/route-identity-checks.md over the
synthetic authority documents in
tests/fixtures/route-identity-cases.json. Not imported by the
product runtime. Current product behavior differs where the
specification marks D1-D3 gaps; the characterization tests in
test_product_admission.py pin that current behavior.
"""

import copy
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "tests/fixtures/route-identity-cases.json"

BINDING_FIELDS = ("resource", "agent", "model", "selector", "provider", "account", "profile")
CATALOG_FIELDS = ("launcher_agent", "adapter_executable", "adapter_version", "selector")
PRECEDENCE = [
    "approved_account_missing",
    "binding_field_missing",
    "unsupported_binding",
    "account_mismatch",
    "resource_identity_mismatch",
    "provider_mismatch",
    "model_mismatch",
    "resource_selector_mismatch",
    "selector_mismatch",
    "profile_mismatch",
    "adapter_version_mismatch",
    "selection_unenforceable",
    "selector_not_advertised",
]


def _present(value):
    return isinstance(value, str) and value.strip() != ""


def deep_merge(base, overrides):
    merged = copy.deepcopy(base)
    for key, value in (overrides or {}).items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def evaluate(authority):
    """Return (outcome, reasons) per docs/route-identity-checks.md."""
    reasons = []
    binding = authority.get("binding") or {}
    resource = authority.get("resource")
    catalog = authority.get("catalog_entry")
    discovery = authority.get("discovery") or {}

    approved = authority.get("required_account")
    if not _present(approved):
        reasons.append("approved_account_missing")

    missing_binding = [f for f in BINDING_FIELDS if not _present(binding.get(f))]
    if missing_binding:
        reasons.append("binding_field_missing")

    catalog_ok = isinstance(catalog, dict) and all(
        _present(catalog.get(f)) for f in CATALOG_FIELDS
    )
    if not catalog_ok:
        reasons.append("unsupported_binding")

    if _present(approved) and _present(binding.get("account")) and binding["account"] != approved:
        reasons.append("account_mismatch")

    resource_missing = not isinstance(resource, dict)
    if resource_missing or (
        _present(binding.get("agent")) and resource.get("agent") != binding["agent"]
    ):
        reasons.append("resource_identity_mismatch")

    if not resource_missing:
        if _present(binding.get("provider")) and binding["provider"] != resource.get("provider"):
            reasons.append("provider_mismatch")
        if _present(binding.get("model")) and binding["model"] != resource.get("model"):
            reasons.append("model_mismatch")
        if _present(binding.get("selector")) and binding["selector"] != resource.get("selector"):
            reasons.append("resource_selector_mismatch")
        profiles = {
            binding.get("profile"),
            resource.get("profile"),
            discovery.get("profile"),
        }
        if _present(binding.get("profile")) and len([p for p in profiles if _present(p)]) > 0 and len(profiles) > 1:
            reasons.append("profile_mismatch")
    elif _present(binding.get("profile")):
        discovery_profile = discovery.get("profile")
        if _present(discovery_profile) and discovery_profile != binding["profile"]:
            reasons.append("profile_mismatch")

    if catalog_ok and _present(binding.get("selector")) and binding["selector"] != catalog["selector"]:
        reasons.append("selector_mismatch")

    if catalog_ok:
        versions = {catalog.get("adapter_version"), discovery.get("adapter_version")}
        input_agent = authority.get("input_agent") or {}
        if "adapter_version" in input_agent:
            versions.add(input_agent.get("adapter_version"))
        if len(versions) > 1:
            reasons.append("adapter_version_mismatch")

    if not resource_missing:
        exact = ((resource or {}).get("capabilities") or {}).get("exact_selection")
        if exact is not True or discovery.get("selection_supported") is not True:
            reasons.append("selection_unenforceable")

    if _present(binding.get("selector")):
        advertised = discovery.get("advertised") or []
        if binding["selector"] not in advertised:
            reasons.append("selector_not_advertised")

    reasons = [r for r in PRECEDENCE if r in reasons]
    outcome = "deny" if reasons else "admit_candidate"
    return outcome, reasons


class RouteIdentityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.doc = json.loads(FIXTURE.read_text(encoding="utf-8"))
        cls.base = cls.doc["base"]
        cls.cases = {c["id"]: c for c in cls.doc["cases"]}

    def run_case(self, case_id):
        case = self.cases[case_id]
        authority = deep_merge(self.base, case["overrides"])
        return evaluate(authority), case["expected"]

    def test_matching_fixture_admits_candidate(self):
        (outcome, reasons), expected = self.run_case("matching")
        self.assertEqual(outcome, "admit_candidate")
        self.assertEqual(reasons, [])
        self.assertEqual(expected["outcome"], "admit_candidate")

    def test_every_case_classifies_as_expected(self):
        self.assertEqual(len(self.doc["cases"]), len(self.cases), "duplicate case ids")
        for case_id, case in self.cases.items():
            with self.subTest(case=case_id):
                (outcome, reasons), expected = self.run_case(case_id)
                self.assertEqual(outcome, expected["outcome"])
                self.assertEqual(reasons, expected["reasons"])

    def test_multi_mismatch_primary_and_full_order(self):
        (_, reasons), _ = self.run_case("multi_mismatch")
        self.assertEqual(
            reasons,
            [
                "account_mismatch",
                "provider_mismatch",
                "model_mismatch",
                "adapter_version_mismatch",
            ],
        )

    def test_model_id_and_selector_are_distinct(self):
        # Binding model disagrees while selector agrees everywhere:
        # still denied on the model, proving they are not conflated.
        (outcome, reasons), _ = self.run_case("model_mismatch")
        self.assertEqual(outcome, "deny")
        self.assertEqual(reasons, ["model_mismatch"])
        # And the converse: selector disagrees with the resource
        # document while the model agrees.
        (outcome, reasons), _ = self.run_case("resource_selector_mismatch")
        self.assertEqual(reasons, ["resource_selector_mismatch"])

    def test_target_denies_what_current_admission_characterizes(self):
        # Same shapes the product characterization tests admit
        # today (D1/D2) must deny under the target contract. The
        # product-side evidence stays in test_product_admission.py.
        authority = deep_merge(
            self.base,
            {
                "required_account": None,
                "binding": {
                    "provider": "other-vendor",
                    "account": "other-acct",
                    "model": "other-model",
                    "profile": "other-profile",
                },
            },
        )
        outcome, reasons = evaluate(authority)
        self.assertEqual(outcome, "deny")
        self.assertEqual(reasons[0], "approved_account_missing")
        # account_mismatch itself is suppressed while the approved
        # account is missing; the other mismatches still report.
        self.assertNotIn("account_mismatch", reasons)
        self.assertIn("provider_mismatch", reasons)
        self.assertIn("model_mismatch", reasons)
        self.assertIn("profile_mismatch", reasons)


if __name__ == "__main__":
    unittest.main()
