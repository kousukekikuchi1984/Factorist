"""P12-H: pre-dispatch route identity checks D1-D3 (offline, test-only).

Reference evaluator for docs/route-identity-checks.md over the
synthetic authority documents in
tests/fixtures/route-identity-cases.json. Not imported by the
product runtime. Product admission implements D1-D3 since P12-M; the product
tests in test_product_admission.py pin that behavior, while
this evaluator remains the standalone specification oracle.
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
    "route_authority_missing",
    "binding_field_missing",
    "unsupported_binding",
    "unapproved_account",
    "route_authority_mismatch",
    "account_mismatch",
    "resource_identity_mismatch",
    "provider_mismatch",
    "model_mismatch",
    "resource_selector_mismatch",
    "selector_mismatch",
    "profile_mismatch",
    "adapter_version_mismatch",
    "binding_not_permitted",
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


def _as_dict(value):
    return value if isinstance(value, dict) else {}


def evaluate(authority):
    """Return (outcome, reasons) per docs/route-identity-checks.md.

    Malformed containers fail closed as missing evidence rather
    than raising. Resource/catalog resolution is keyed: a
    `resources` map is looked up by binding.resource and a
    `catalog` map by binding.agent; the flattened singleton forms
    carry explicit `resource_key`/`catalog_key` for the same check.
    """
    reasons = []
    authority = _as_dict(authority)
    binding = _as_dict(authority.get("binding"))
    discovery = _as_dict(authority.get("discovery"))
    # Resolve resource by key.
    resources = authority.get("resources")
    if isinstance(resources, dict):
        resource = resources.get(binding.get("resource"))
    else:
        resource = authority.get("resource")
        resource_key = authority.get("resource_key", binding.get("resource"))
        if isinstance(resource, dict) and resource_key != binding.get("resource"):
            resource = None
    if not isinstance(resource, dict):
        resource = None
    # Resolve catalog entry by agent key.
    catalog_map = authority.get("catalog")
    if isinstance(catalog_map, dict):
        catalog = catalog_map.get(binding.get("agent"))
    else:
        catalog = authority.get("catalog_entry")
        catalog_key = authority.get("catalog_key", binding.get("agent"))
        if isinstance(catalog, dict) and catalog_key != binding.get("agent"):
            catalog = None
    if not isinstance(catalog, dict):
        catalog = None

    # P12-RM02-F: stored route authority is required and is the
    # approved-account source; payload required_account may only
    # restate it. No authority -> route_authority_missing, even
    # when caller documents agree (payload fallback removed).
    route_authority = authority.get("route_authority")
    authority_account = None
    if isinstance(route_authority, dict) and route_authority:
        authority_account = route_authority.get("approved_account")
        if not _present(authority_account):
            reasons.append("route_authority_mismatch")
    else:
        reasons.append("route_authority_missing")
    approved = authority_account
    if _present(authority_account):
        hint = authority.get("required_account")
        if _present(hint) and hint != authority_account:
            reasons.append("unapproved_account")

    missing_binding = [f for f in BINDING_FIELDS if not _present(binding.get(f))]
    if missing_binding:
        reasons.append("binding_field_missing")

    catalog_ok = isinstance(catalog, dict) and all(
        _present(catalog.get(f)) for f in CATALOG_FIELDS
    )
    if not catalog_ok:
        reasons.append("unsupported_binding")

    account_mismatch = (
        not _present(authority_account)
        and _present(approved)
        and _present(binding.get("account"))
        and binding["account"] != approved
    ) or (
        resource is not None
        and _present(binding.get("account"))
        and _present(resource.get("account"))
        and binding["account"] != resource["account"]
    )
    if account_mismatch:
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
        if _present(binding.get("profile")):
            # Missing discovery/resource profile evidence cannot
            # agree, so it denies as profile_mismatch; present
            # values must all be equal.
            present = {
                p
                for p in (binding.get("profile"), resource.get("profile"), discovery.get("profile"))
                if _present(p)
            }
            if (
                len(present) > 1
                or not _present(resource.get("profile"))
                or not _present(discovery.get("profile"))
            ):
                reasons.append("profile_mismatch")
    elif _present(binding.get("profile")):
        discovery_profile = discovery.get("profile")
        if not _present(discovery_profile) or discovery_profile != binding["profile"]:
            reasons.append("profile_mismatch")

    if catalog_ok and _present(binding.get("selector")) and binding["selector"] != catalog["selector"]:
        reasons.append("selector_mismatch")

    if _present(authority_account) and _present(binding.get("account")) and binding["account"] != authority_account:
        reasons.append("unapproved_account")

    if catalog_ok:
        # A missing discovery adapter version cannot agree with
        # the catalog, so it denies; the input-agent version is
        # compared only when present (per the specification).
        versions = {
            v
            for v in (catalog.get("adapter_version"), discovery.get("adapter_version"))
            if _present(v)
        }
        input_agent = _as_dict(authority.get("input_agent"))
        if _present(input_agent.get("adapter_version")):
            versions.add(input_agent["adapter_version"])
        if len(versions) > 1 or not _present(discovery.get("adapter_version")):
            reasons.append("adapter_version_mismatch")

    if isinstance(route_authority, dict) and route_authority and "route_authority_mismatch" not in reasons:
        permitted = route_authority.get("permitted_bindings")
        matched = False
        if isinstance(permitted, list):
            for constraint in permitted:
                if not isinstance(constraint, dict) or not constraint:
                    continue
                if all(
                    (catalog.get(field) if field == "adapter_version" and catalog else binding.get(field))
                    == constraint[field]
                    for field in constraint
                ):
                    matched = True
                    break
        if not matched:
            reasons.append("binding_not_permitted")

    if not resource_missing:
        capabilities = resource.get("capabilities") if resource else None
        exact = capabilities.get("exact_selection") if isinstance(capabilities, dict) else None
        if (
            exact is not True
            or discovery.get("selection_supported") is not True
            or discovery.get("complete") is not True
        ):
            reasons.append("selection_unenforceable")

    if _present(binding.get("selector")):
        advertised = discovery.get("advertised")
        if not isinstance(advertised, list) or binding["selector"] not in advertised:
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
                "unapproved_account",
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

    def test_map_forms_resolve_by_binding_keys(self):
        # Real Allocist input shape: resources/catalog keyed maps.
        authority = copy.deepcopy(self.base)
        resource = authority.pop("resource")
        authority.pop("resource_key")
        authority["resources"] = {"A": resource}
        catalog = authority.pop("catalog_entry")
        authority.pop("catalog_key")
        authority["catalog"] = {"agent1": catalog}
        outcome, reasons = evaluate(authority)
        self.assertEqual((outcome, reasons), ("admit_candidate", []))
        authority["resources"] = {"B": resource}
        outcome, reasons = evaluate(authority)
        self.assertEqual(outcome, "deny")
        self.assertIn("resource_identity_mismatch", reasons)
        authority["resources"] = {"A": resource}
        authority["catalog"] = {"nobody": catalog}
        outcome, reasons = evaluate(authority)
        self.assertIn("unsupported_binding", reasons)
        # Non-dict capabilities fail closed, never raise.
        authority = copy.deepcopy(self.base)
        authority["resource"]["capabilities"] = "x"
        outcome, reasons = evaluate(authority)
        self.assertEqual(outcome, "deny")
        self.assertIn("selection_unenforceable", reasons)

    def test_malformed_containers_fail_closed(self):
        outcome, reasons = evaluate(
            {"required_account": "acct", "binding": "x", "resource": [], "discovery": "y"}
        )
        self.assertEqual(outcome, "deny")
        self.assertIn("binding_field_missing", reasons)
        self.assertIn("resource_identity_mismatch", reasons)

    def test_target_denies_d3_combined_shape(self):
        # Mirror of the former product D3 characterization shape
        # (now denied by admission since P12-M): discovery
        # adapter version AND profile both changed together.
        authority = deep_merge(
            self.base,
            {"discovery": {"adapter_version": "9.9.9", "profile": "other-profile"}},
        )
        outcome, reasons = evaluate(authority)
        self.assertEqual(outcome, "deny")
        self.assertEqual(reasons, ["profile_mismatch", "adapter_version_mismatch"])

    def test_spec_precedence_matches_evaluator(self):
        doc = (ROOT / "docs/route-identity-checks.md").read_text(encoding="utf-8")
        section = doc.split("## Deterministic rejection reasons (target)")[1].split(
            "On **any** denial"
        )[0]
        for reason in PRECEDENCE:
            self.assertIn(f"`{reason}`", section, reason)
        ordered = [
            line.split("`")[1]
            for line in section.splitlines()
            if line[:2] in ("1.", "2.", "3.", "4.", "5.", "6.", "7.", "8.", "9.")
            or line.startswith(("4aa.", "4b.", "10.", "11.", "11b.", "12.", "13."))
        ]
        self.assertEqual(ordered, PRECEDENCE)

    def test_target_and_product_deny_d1_d2_shapes(self):
        # Same shapes admission now denies since P12-M (D1/D2)
        # must deny under the target contract too. The product
        # evidence stays in test_product_admission.py.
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
        # P12-RM02-F: omitted hint resolves from stored authority;
        # binding account differs from it -> unapproved_account primary.
        self.assertEqual(reasons[0], "unapproved_account")
        self.assertIn("account_mismatch", reasons)
        self.assertIn("provider_mismatch", reasons)
        self.assertIn("model_mismatch", reasons)
        self.assertIn("profile_mismatch", reasons)


if __name__ == "__main__":
    unittest.main()
