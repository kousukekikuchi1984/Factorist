"""P12-I: admission freshness and availability boundaries (offline, test-only).

Reference evaluator for docs/evidence-freshness.md over synthetic
cases on a fixed clock. Not imported by the product runtime.
Current admission behavior differs at D6/D7; the characterization
tests in test_product_admission.py pin today's behavior.
"""

import copy
import math
import unittest


def _valid_ts(value):
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value >= 0
    if isinstance(value, float):
        return math.isfinite(value) and value >= 0
    return False


def _valid_policy(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def evaluate(case):
    """Return (outcome, reasons) for one synthetic freshness case.

    Case shape: {admission_time, max_age, evaluation_time,
    availability: {expires_at, value} | None,
    discovery: {expires_at} | None, operator_list: [...] | None,
    resource: str}
    """
    reasons = []
    admission = case.get("admission_time")
    admission_valid = _valid_ts(admission)
    if not admission_valid:
        reasons.append("admission_time_invalid")
    evaluation = case.get("evaluation_time")
    eval_valid = _valid_ts(evaluation)

    if not _valid_policy(case.get("max_age")):
        reasons.append("freshness_policy_missing")
    if not eval_valid:
        reasons.append("evaluation_time_invalid")

    age = None
    if eval_valid and admission_valid:
        if evaluation > admission:
            reasons.append("future_evaluation")
        age = admission - evaluation
        max_age = case.get("max_age")
        if _valid_policy(max_age) and age > max_age:
            reasons.append("stale_snapshot")

    for kind in ("availability", "discovery"):
        entry = case.get(kind)
        if not isinstance(entry, dict):
            reasons.append(f"{kind}_evidence_missing")
            continue
        expires = entry.get("expires_at")
        if not _valid_ts(expires):
            reasons.append(f"{kind}_expiry_missing")
        elif eval_valid:
            if expires <= evaluation:
                reasons.append(f"{kind}_stale")
            elif admission_valid and expires <= admission:
                reasons.append(f"{kind}_expired_by_admission")
        if kind == "availability" and entry.get("value") != "ready":
            reasons.append("availability_unavailable")

    operator_list = case.get("operator_list")
    if operator_list is not None and (
        not isinstance(operator_list, list) or case.get("resource") not in operator_list
    ):
        reasons.append("resource_unavailable")

    outcome = "deny" if reasons else "admit_candidate"
    return outcome, reasons


BASE = {
    "admission_time": 1000,
    "max_age": 100,
    "evaluation_time": 950,
    "availability": {"expires_at": 1200, "value": "ready"},
    "discovery": {"expires_at": 1200},
    "operator_list": None,
    "resource": "A",
}


def variant(**overrides):
    case = copy.deepcopy(BASE)
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(case.get(key), dict):
            case[key].update(value)
        else:
            case[key] = value
    return case


class FreshnessPositiveTest(unittest.TestCase):
    def test_positive_path_admits_candidate(self):
        outcome, reasons = evaluate(BASE)
        self.assertEqual((outcome, reasons), ("admit_candidate", []))

    def test_age_below_and_at_bound_admit(self):
        # age 50 < 100, and age exactly 100 == max_age (inclusive).
        for evaluation in (950, 900):
            with self.subTest(evaluation=evaluation):
                outcome, reasons = evaluate(variant(evaluation_time=evaluation))
                self.assertEqual((outcome, reasons), ("admit_candidate", []))

    def test_evaluation_equal_admission_admits(self):
        outcome, reasons = evaluate(variant(evaluation_time=1000))
        self.assertEqual((outcome, reasons), ("admit_candidate", []))


class FreshnessDenialTest(unittest.TestCase):
    def assert_denied(self, case, expected_reasons):
        outcome, reasons = evaluate(case)
        self.assertEqual(outcome, "deny")
        self.assertEqual(reasons, expected_reasons)

    def test_age_above_bound_denies_stale_snapshot(self):
        self.assert_denied(variant(evaluation_time=899), ["stale_snapshot"])

    def test_expiry_equality_is_stale(self):
        self.assert_denied(
            variant(availability={"expires_at": 950}), ["availability_stale"]
        )
        self.assert_denied(
            variant(discovery={"expires_at": 950}), ["discovery_stale"]
        )

    def test_expiry_between_evaluation_and_admission_denies(self):
        self.assert_denied(
            variant(availability={"expires_at": 975}),
            ["availability_expired_by_admission"],
        )
        self.assert_denied(
            variant(discovery={"expires_at": 1000}),
            ["discovery_expired_by_admission"],
        )

    def test_future_evaluation_denies(self):
        self.assert_denied(variant(evaluation_time=1001), ["future_evaluation"])

    def test_missing_and_invalid_evaluation_times_deny(self):
        for bad in (None, "950", True, float("inf"), float("nan"), -5):
            with self.subTest(evaluation=bad):
                self.assert_denied(
                    variant(evaluation_time=bad), ["evaluation_time_invalid"]
                )

    def test_missing_or_invalid_policy_denies(self):
        for bad in (None, -1, 1.5, True, "100"):
            with self.subTest(max_age=bad):
                self.assert_denied(
                    variant(max_age=bad), ["freshness_policy_missing"]
                )

    def test_missing_expiry_per_kind_denies_separately(self):
        self.assert_denied(
            variant(availability={"expires_at": None}),
            ["availability_expiry_missing"],
        )
        self.assert_denied(
            variant(discovery={"expires_at": float("inf")}),
            ["discovery_expiry_missing"],
        )

    def test_missing_evidence_entries_deny_separately(self):
        self.assert_denied(
            variant(availability=None), ["availability_evidence_missing"]
        )
        self.assert_denied(variant(discovery=None), ["discovery_evidence_missing"])

    def test_availability_and_discovery_checked_independently(self):
        # Availability fine, discovery stale: only discovery denies.
        self.assert_denied(
            variant(discovery={"expires_at": 900}), ["discovery_stale"]
        )
        # Availability unavailable, discovery fine: only availability.
        self.assert_denied(
            variant(availability={"value": "maintenance"}),
            ["availability_unavailable"],
        )

    def test_operator_list_never_establishes_readiness(self):
        # Listed by the operator, but underlying evidence says no.
        self.assert_denied(
            variant(availability={"value": "unavailable"}, operator_list=["A"]),
            ["availability_unavailable"],
        )
        self.assert_denied(
            variant(availability=None, operator_list=["A"]),
            ["availability_evidence_missing"],
        )
        self.assert_denied(
            variant(availability={"expires_at": 900}, operator_list=["A"]),
            ["availability_stale"],
        )

    def test_operator_list_miss_denies_even_with_fresh_evidence(self):
        self.assert_denied(
            variant(operator_list=["B"]), ["resource_unavailable"]
        )

    def test_suppression_cascades(self):
        # Invalid policy + invalid evaluation: both reported, no
        # age/expiry comparisons invented from the invalid time.
        self.assert_denied(
            variant(max_age=None, evaluation_time=None),
            ["freshness_policy_missing", "evaluation_time_invalid"],
        )
        # Invalid evaluation suppresses expired-by-admission but
        # not the availability value check.
        self.assert_denied(
            variant(evaluation_time=None, availability={"value": "down"}),
            ["evaluation_time_invalid", "availability_unavailable"],
        )
        # Future evaluation plus already-stale expiry: both report.
        self.assert_denied(
            variant(evaluation_time=1001, availability={"expires_at": 900}),
            ["future_evaluation", "availability_stale"],
        )

    def test_huge_and_invalid_admission_times_deny(self):
        # Huge ints are finite and classifiable (no float overflow).
        outcome, reasons = evaluate(variant(evaluation_time=10**400))
        self.assertEqual(outcome, "deny")
        self.assertIn("future_evaluation", reasons)
        # Invalid admission clock fails closed, never admits.
        for bad in (None, "1000", True, float("nan")):
            with self.subTest(admission=bad):
                outcome, reasons = evaluate(variant(admission_time=bad))
                self.assertEqual(outcome, "deny")
                self.assertEqual(reasons, ["admission_time_invalid"])
        # Entry-level checks still report when the admission clock
        # is invalid (only dependent comparisons are suppressed).
        outcome, reasons = evaluate(
            variant(admission_time=None, availability={"value": "down"})
        )
        self.assertEqual(
            reasons, ["admission_time_invalid", "availability_unavailable"]
        )
        # Non-list operator list fails closed instead of substring match.
        self.assert_denied(variant(operator_list="A"), ["resource_unavailable"])

    def test_operator_list_positive_control_and_availability_expiry_equality(self):
        # Fresh evidence + listed resource admits (no spurious deny).
        outcome, reasons = evaluate(variant(operator_list=["A"]))
        self.assertEqual((outcome, reasons), ("admit_candidate", []))
        # Availability expiry exactly at admission (after evaluation).
        self.assert_denied(
            variant(availability={"expires_at": 1000}),
            ["availability_expired_by_admission"],
        )

    def test_multiple_reasons_reported_in_order(self):
        outcome, reasons = evaluate(
            variant(
                evaluation_time=800,
                availability={"expires_at": 700, "value": "down"},
                discovery={"expires_at": None},
            )
        )
        self.assertEqual(outcome, "deny")
        self.assertEqual(
            reasons,
            [
                "stale_snapshot",
                "availability_stale",
                "availability_unavailable",
                "discovery_expiry_missing",
            ],
        )


if __name__ == "__main__":
    unittest.main()
