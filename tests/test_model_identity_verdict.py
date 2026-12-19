"""P12-J/Q: post-execution model identity verdicts (offline).

The #65 synthetic cases, re-expressed against the P12-Q product
evaluator in factorist.identity (pinned-Delegist semantics).
"""

import unittest
from pathlib import Path


SELECTOR = "demo/m"
ADMISSION = {"selector": SELECTOR, "provider": "vendor", "account": "acct"}


def evaluate(admission, report, receipt_status="completed"):
    """Return (verdict, reasons) via the P12-Q product evaluator.

    Since P12-Q the product implements the verdict contract in
    factorist.identity (with pinned-Delegist semantics: effective
    is a native label adjudicated by compliance/flag, and
    provider/account observations are evaluated only when the
    report carries them). This test module now exercises that
    product evaluator directly over the #65 synthetic cases.
    """
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
    from factorist.identity import evaluate_identity

    verdict, violations, missing = evaluate_identity(admission, report, receipt_status)
    return verdict, violations if verdict == "identity_violation" else missing


def complete_report():
    return {
        "status": "completed",
        "model_selection": {
            "requested": SELECTOR,
            "selected_before": SELECTOR,
            "selected_after": SELECTOR,
            "effective": SELECTOR,
            "compliance": "compliant",
            "first_effective_mismatch": False,
        },
        "worker_usage": {"requested_model": SELECTOR},
        "provider_observation": "vendor",
        "account_observation": "acct",
    }


class ModelIdentityVerdictTest(unittest.TestCase):
    def verdict(self, report, receipt_status="completed"):
        return evaluate(ADMISSION, report, receipt_status)

    def test_complete_matching_evidence_confirms(self):
        verdict, reasons = self.verdict(complete_report())
        self.assertEqual(verdict, "identity_confirmed")
        self.assertEqual(reasons, [])

    def test_report_without_model_selection_is_insufficient(self):
        # P12-Q: absent model_selection is insufficient proof.
        verdict, reasons = self.verdict({"exit_code": 0})
        self.assertEqual(verdict, "insufficient_evidence")
        self.assertEqual(
            reasons,
            [
                "requested_missing",
                "selected_before_missing",
                "selected_after_missing",
            ],
        )

    def test_missing_report_is_insufficient_not_violation(self):
        verdict, reasons = self.verdict(None)
        self.assertEqual((verdict, reasons), ("insufficient_evidence", ["report_missing"]))

    def test_missing_effective_identity_is_advisory_absent(self):
        # Pinned Delegist: effective is a Claude-only native label;
        # absent effective evidence does not block confirmation
        # (selected_* + compliance/flag carry the verdict).
        report = complete_report()
        del report["model_selection"]["effective"]
        verdict, reasons = self.verdict(report)
        self.assertEqual((verdict, reasons), ("identity_confirmed", []))

    def test_conflicting_before_after_is_violation(self):
        report = complete_report()
        report["model_selection"]["selected_before"] = "demo/other"
        verdict, reasons = self.verdict(report)
        self.assertEqual(verdict, "identity_violation")
        self.assertEqual(reasons, ["selected_before_mismatch"])

    def test_effective_substitution_despite_clear_flag_is_unverified(self):
        # A differing bare native label alone cannot diagnose
        # substitution (pinned Delegist semantics); with the
        # exact-ID flag clear it is unverified, hence held as
        # insufficient evidence rather than a confirmed violation.
        report = complete_report()
        report["model_selection"]["effective"] = "demo/other"
        self.assertFalse(report["model_selection"]["first_effective_mismatch"])
        verdict, reasons = self.verdict(report)
        self.assertEqual(verdict, "insufficient_evidence")
        self.assertEqual(reasons, ["effective_unverified"])

    def test_mismatch_flag_set_is_violation_even_if_effective_matches(self):
        report = complete_report()
        report["model_selection"]["first_effective_mismatch"] = True
        verdict, reasons = self.verdict(report)
        self.assertEqual(verdict, "identity_violation")
        self.assertEqual(reasons, ["first_effective_mismatch"])

    def test_requested_and_selected_after_mismatches_are_violations(self):
        for field in ("requested", "selected_after"):
            with self.subTest(field=field):
                report = complete_report()
                report["model_selection"][field] = "demo/other"
                verdict, reasons = self.verdict(report)
                self.assertEqual(verdict, "identity_violation")
                self.assertEqual(reasons, [f"{field}_mismatch"])

    def test_compliance_and_usage_mismatches_are_violations(self):
        report = complete_report()
        report["model_selection"]["compliance"] = "violation"
        verdict, reasons = self.verdict(report)
        self.assertEqual((verdict, reasons), ("identity_violation", ["compliance_violation"]))
        report = complete_report()
        report["worker_usage"]["requested_model"] = "demo/other"
        verdict, reasons = self.verdict(report)
        self.assertEqual(
            (verdict, reasons),
            ("identity_violation", ["usage_requested_model_mismatch"]),
        )

    def test_provider_and_account_observation_mismatches_are_violations(self):
        report = complete_report()
        report["provider_observation"] = "other-vendor"
        verdict, reasons = self.verdict(report)
        self.assertEqual((verdict, reasons), ("identity_violation", ["provider_mismatch"]))
        report = complete_report()
        report["account_observation"] = "other-acct"
        verdict, reasons = self.verdict(report)
        self.assertEqual((verdict, reasons), ("identity_violation", ["account_mismatch"]))

    def test_missing_provider_account_observations_still_confirm(self):
        # Pinned Delegist reports carry no provider/account
        # observations; absence is unavailable evidence (never
        # manufactured), evaluated only when present.
        report = complete_report()
        del report["provider_observation"]
        del report["account_observation"]
        verdict, reasons = self.verdict(report)
        self.assertEqual((verdict, reasons), ("identity_confirmed", []))

    def test_effective_in_model_id_namespace_is_advisory(self):
        # A native-label effective value in another namespace is
        # advisory only; selector-namespace fields carry the verdict.
        report = complete_report()
        report["model_selection"]["effective"] = {
            "value": SELECTOR,
            "namespace": "model_id",
        }
        verdict, reasons = self.verdict(report)
        self.assertEqual((verdict, reasons), ("identity_confirmed", []))
        # But a selector-namespace field in the wrong namespace
        # remains insufficient evidence, never a violation.
        report = complete_report()
        report["model_selection"]["selected_after"] = {
            "value": SELECTOR,
            "namespace": "model_id",
        }
        verdict, reasons = self.verdict(report)
        self.assertEqual(verdict, "insufficient_evidence")
        self.assertEqual(reasons, ["incompatible_namespace"])

    def test_flag_forms_and_malformed_usage(self):
        # String-form flag is violation proof; other truthy
        # non-boolean forms are malformed, never silently ignored.
        report = complete_report()
        report["model_selection"]["first_effective_mismatch"] = "demo/other"
        verdict, reasons = self.verdict(report)
        self.assertEqual((verdict, reasons), ("identity_violation", ["first_effective_mismatch"]))
        report = complete_report()
        report["model_selection"]["first_effective_mismatch"] = 1
        verdict, reasons = self.verdict(report)
        self.assertEqual((verdict, reasons), ("insufficient_evidence", ["malformed_report"]))
        # Malformed worker_usage container is malformed, not absent.
        report = complete_report()
        report["worker_usage"] = "not-a-dict"
        verdict, reasons = self.verdict(report)
        self.assertEqual((verdict, reasons), ("insufficient_evidence", ["malformed_report"]))
        # Dict provider observation without explicit namespace
        # takes the field-native namespace and can confirm.
        report = complete_report()
        report["provider_observation"] = {"value": "vendor"}
        verdict, reasons = self.verdict(report)
        self.assertEqual((verdict, reasons), ("identity_confirmed", []))
        # Explicit null namespace falls back to the field default.
        report = complete_report()
        report["provider_observation"] = {"value": "vendor", "namespace": None}
        verdict, reasons = self.verdict(report)
        self.assertEqual((verdict, reasons), ("identity_confirmed", []))
        # Other falsy namespaces are explicit (malformed) namespaces,
        # not absent ones: they classify incompatible, not defaulted.
        report = complete_report()
        report["provider_observation"] = {"value": "vendor", "namespace": ""}
        verdict, reasons = self.verdict(report)
        self.assertEqual(
            (verdict, reasons), ("insufficient_evidence", ["incompatible_namespace"])
        )

    def test_contradictory_and_malformed_reports_are_insufficient(self):
        report = complete_report()
        report["status"] = "failed"
        verdict, reasons = self.verdict(report, receipt_status="completed")
        self.assertEqual(verdict, "insufficient_evidence")
        self.assertEqual(reasons, ["contradictory_report"])
        verdict, reasons = self.verdict({"model_selection": "not-a-dict"})
        self.assertEqual(verdict, "insufficient_evidence")
        self.assertEqual(
            reasons,
            [
                "malformed_report",
                "requested_missing",
                "selected_before_missing",
                "selected_after_missing",
            ],
        )
        # Top-level non-dict report.
        verdict, reasons = self.verdict("not-a-report")
        self.assertEqual(
            (verdict, reasons), ("insufficient_evidence", ["malformed_report"])
        )

    def test_violation_outranks_missing_proof(self):
        report = complete_report()
        report["model_selection"]["selected_after"] = "demo/other"
        del report["model_selection"]["effective"]
        verdict, reasons = self.verdict(report)
        self.assertEqual(verdict, "identity_violation")
        self.assertEqual(reasons, ["selected_after_mismatch"])



class RoutePolicyIdentityTest(unittest.TestCase):
    """P12-RM07: mandatory observations come from trusted route policy."""

    def evaluate(self, report, route_policy=None, adapter_capabilities=None):
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
        from factorist.identity import evaluate_identity
        verdict, violations, missing = evaluate_identity(
            ADMISSION, report, "completed",
            route_policy=route_policy,
            adapter_capabilities=adapter_capabilities,
        )
        return verdict, (violations if verdict == "identity_violation" else missing)

    def test_legacy_no_policy_keeps_provider_account_advisory(self):
        report = complete_report()
        del report["provider_observation"]
        del report["account_observation"]
        verdict, reasons = self.evaluate(report, route_policy=None)
        self.assertEqual((verdict, reasons), ("identity_confirmed", []))

    def test_required_provider_account_missing_with_pinned_adapter_is_unsupported(self):
        # Trusted route policy (route authority) binds provider/account,
        # but pinned adapter cannot observe them: insufficient evidence,
        # not confirmation and not substitution.
        report = complete_report()
        del report["provider_observation"]
        del report["account_observation"]
        route_policy = {"permitted_bindings": [{"provider": "vendor", "account": "acct"}]}
        verdict, reasons = self.evaluate(report, route_policy=route_policy)
        self.assertEqual(verdict, "insufficient_evidence")
        self.assertIn("provider_observation_unsupported_by_adapter", reasons)
        self.assertIn("account_observation_unsupported_by_adapter", reasons)
        self.assertNotIn("provider_mismatch", reasons)
        self.assertNotIn("account_mismatch", reasons)

    def test_required_observation_missing_when_adapter_can_prove(self):
        report = complete_report()
        del report["account_observation"]
        route_policy = {"permitted_bindings": [{"provider": "vendor", "account": "acct"}]}
        verdict, reasons = self.evaluate(
            report, route_policy=route_policy,
            adapter_capabilities={"provider_observation": True, "account_observation": True},
        )
        self.assertEqual(verdict, "insufficient_evidence")
        self.assertEqual(reasons, ["account_observation_missing"])

    def test_valid_synthetic_control_when_adapter_proves_required_observations(self):
        report = complete_report()
        route_policy = {"permitted_bindings": [{"provider": "vendor", "account": "acct"}]}
        verdict, reasons = self.evaluate(
            report, route_policy=route_policy,
            adapter_capabilities={"provider_observation": True, "account_observation": True},
        )
        self.assertEqual((verdict, reasons), ("identity_confirmed", []))

    def test_required_observation_conflict_is_violation_not_unavailable(self):
        report = complete_report()
        report["account_observation"] = "other-acct"
        route_policy = {"permitted_bindings": [{"provider": "vendor", "account": "acct"}]}
        verdict, reasons = self.evaluate(
            report, route_policy=route_policy,
            adapter_capabilities={"provider_observation": True, "account_observation": True},
        )
        self.assertEqual((verdict, reasons), ("identity_violation", ["account_mismatch"]))

    def test_unsupported_required_observations_prelaunch_helper(self):
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
        from factorist.identity import unsupported_required_observations
        route_policy = {"permitted_bindings": [{"provider": "vendor", "account": "acct"}]}
        self.assertEqual(
            unsupported_required_observations(route_policy),
            ["account_observation", "provider_observation"],
        )
        self.assertEqual(unsupported_required_observations(None), [])
        self.assertEqual(
            unsupported_required_observations(
                route_policy,
                {"provider_observation": True, "account_observation": True},
            ),
            [],
        )


if __name__ == "__main__":
    unittest.main()

