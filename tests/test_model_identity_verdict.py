"""P12-J: post-execution model identity verdicts (offline, test-only).

Reference evaluator for docs/model-identity-verdict.md over
synthetic admission/report shapes. Not imported by the product
runtime. Current execution.py behavior differs at D4 (see the
characterization tests in test_product_execution.py).
"""

import unittest


SELECTOR = "demo/m"
ADMISSION = {"selector": SELECTOR, "provider": "vendor", "account": "acct"}


def _ident(value, default_namespace="selector"):
    """Normalize an identifier to (value, namespace) or None if absent.

    Bare strings take the field's native namespace (selector for
    model-selection fields, provider/account for observations);
    dicts carry an explicit namespace, defaulting to the field's.
    """
    if value is None:
        return None
    if isinstance(value, dict):
        raw = value.get("value")
        if not isinstance(raw, str) or not raw.strip():
            return None
        namespace = value.get("namespace")
        return raw, default_namespace if namespace is None else namespace
    if isinstance(value, str) and value.strip():
        return value, default_namespace
    return None


def evaluate(admission, report, receipt_status="completed"):
    """Return (verdict, reasons) per docs/model-identity-verdict.md."""
    violations = []
    missing = []

    if report is None:
        return "insufficient_evidence", ["report_missing"]
    if not isinstance(report, dict):
        return "insufficient_evidence", ["malformed_report"]

    report_status = report.get("status")
    if report_status is not None and receipt_status is not None and report_status != receipt_status:
        missing.append("contradictory_report")

    selector = admission["selector"]
    namespace_mismatch_seen = False

    def compare(field_label, raw_value, expected, expected_namespace="selector"):
        nonlocal namespace_mismatch_seen
        ident = _ident(raw_value, default_namespace=expected_namespace)
        if ident is None:
            missing.append(f"{field_label}_missing")
            return
        value, namespace = ident
        if namespace != expected_namespace:
            if not namespace_mismatch_seen:
                missing.append("incompatible_namespace")
                namespace_mismatch_seen = True
            return
        if value != expected:
            violations.append(f"{field_label}_mismatch")

    model_selection = report.get("model_selection")
    if model_selection is not None and not isinstance(model_selection, dict):
        missing.append("malformed_report")
        model_selection = {}
    if model_selection is None:
        model_selection = {}

    compare("requested", model_selection.get("requested"), selector)
    compare("selected_before", model_selection.get("selected_before"), selector)
    compare("selected_after", model_selection.get("selected_after"), selector)
    compare("effective", model_selection.get("effective"), selector)

    if model_selection.get("compliance") == "violation":
        violations.append("compliance_violation")
    flag = model_selection.get("first_effective_mismatch")
    if flag is True or (isinstance(flag, str) and flag.strip()):
        # Boolean true, or a non-empty model-string form as used by
        # the product test hosts, is positive mismatch proof.
        violations.append("first_effective_mismatch")
    elif flag is not None and flag is not False:
        missing.append("malformed_report")

    usage = report.get("worker_usage")
    if usage is not None and not isinstance(usage, dict):
        missing.append("malformed_report")
    elif isinstance(usage, dict) and usage.get("requested_model") is not None:
        compare("usage_requested_model", usage.get("requested_model"), selector)

    for field, key in (("provider", "provider_observation"), ("account", "account_observation")):
        raw = report.get(key)
        if raw is None or _ident(raw, default_namespace=field) is None:
            missing.append(f"{field}_observation_missing")
        else:
            compare(field, raw, admission[field], expected_namespace=field)

    if violations:
        return "identity_violation", violations
    if missing:
        # Deterministic order: report-level reasons first as appended.
        return "insufficient_evidence", missing
    return "identity_confirmed", []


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
        # Today this completes (D4 characterization); target holds.
        verdict, reasons = self.verdict({"exit_code": 0})
        self.assertEqual(verdict, "insufficient_evidence")
        self.assertEqual(
            reasons,
            [
                "requested_missing",
                "selected_before_missing",
                "selected_after_missing",
                "effective_missing",
                "provider_observation_missing",
                "account_observation_missing",
            ],
        )

    def test_missing_report_is_insufficient_not_violation(self):
        verdict, reasons = self.verdict(None)
        self.assertEqual((verdict, reasons), ("insufficient_evidence", ["report_missing"]))

    def test_missing_effective_identity_is_insufficient(self):
        report = complete_report()
        del report["model_selection"]["effective"]
        verdict, reasons = self.verdict(report)
        self.assertEqual(verdict, "insufficient_evidence")
        self.assertEqual(reasons, ["effective_missing"])

    def test_conflicting_before_after_is_violation(self):
        report = complete_report()
        report["model_selection"]["selected_before"] = "demo/other"
        verdict, reasons = self.verdict(report)
        self.assertEqual(verdict, "identity_violation")
        self.assertEqual(reasons, ["selected_before_mismatch"])

    def test_effective_substitution_despite_clear_flag_is_violation(self):
        report = complete_report()
        report["model_selection"]["effective"] = "demo/other"
        self.assertFalse(report["model_selection"]["first_effective_mismatch"])
        verdict, reasons = self.verdict(report)
        self.assertEqual(verdict, "identity_violation")
        self.assertEqual(reasons, ["effective_mismatch"])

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

    def test_missing_provider_account_observations_are_insufficient(self):
        report = complete_report()
        del report["provider_observation"]
        del report["account_observation"]
        verdict, reasons = self.verdict(report)
        self.assertEqual(verdict, "insufficient_evidence")
        self.assertEqual(
            reasons, ["provider_observation_missing", "account_observation_missing"]
        )

    def test_incompatible_namespace_is_insufficient_not_violation(self):
        report = complete_report()
        report["model_selection"]["effective"] = {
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
                "effective_missing",
                "provider_observation_missing",
                "account_observation_missing",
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


if __name__ == "__main__":
    unittest.main()
