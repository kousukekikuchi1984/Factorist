"""P12-F: provider-neutral entitlement evidence contract (offline).

Test-only reference classifier for docs/entitlement-evidence.md.
This file is not imported by the product runtime; it validates the
synthetic fixture shape and the expected classification of every
case. Passing these tests proves nothing about any real provider.
"""

import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

FIXTURE = ROOT / "tests/fixtures/entitlement-evidence.json"

PRECEDENCE = [
    "unsupported_source",
    "stale_evidence",
    "incompatible_unit",
    "missing_denominator",
    "partial_coverage",
    "unknown_consumption",
    "ambiguous_sharing",
    "unsupported_enforcement",
]

NON_ENTITLEMENT_SOURCES = {"token_count", "price_label", "billing_line", "final_message"}


def parse_ts(value):
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def classify(case, decided_at):
    """Reference classification per docs/entitlement-evidence.md."""
    allowance = case["allowance"]
    obs = case["observation"]
    reasons = []
    if obs["status"] == "unsupported" or obs["source_kind"] in NON_ENTITLEMENT_SOURCES:
        reasons.append("unsupported_source")
    expires = obs.get("expires_at")
    if expires is None or parse_ts(expires) <= decided_at:
        reasons.append("stale_evidence")
    if obs["unit"] != allowance["unit"]:
        reasons.append("incompatible_unit")
    if allowance.get("denominator") is None:
        reasons.append("missing_denominator")
    if obs["coverage"] != "whole_attempt":
        reasons.append("partial_coverage")
    if obs["status"] == "unavailable":
        reasons.append("unknown_consumption")
    if allowance["sharing"] == "shared" and case.get("other_consumption") is None:
        reasons.append("ambiguous_sharing")
    reasons = [r for r in PRECEDENCE if r in reasons]
    if reasons:
        return reasons[0], reasons, None
    if allowance["enforcement"] not in ("provider_enforced", "host_reserved"):
        return "unsupported_enforcement", ["unsupported_enforcement"], None
    value = obs["value"]
    remaining = allowance["denominator"] - value
    if allowance["sharing"] == "shared":
        remaining -= case["other_consumption"]
    outcome = "verified_zero" if value == 0 else "measurable_complete"
    return outcome, [], remaining


def validate_case(case, decided_at):
    allowance = case["allowance"]
    obs = case["observation"]
    assert allowance["sharing"] in ("shared", "independent")
    assert allowance["enforcement"] in (
        "provider_enforced", "host_reserved", "observation_only", "none",
    )
    assert allowance["key"] and allowance["scope_id"] and allowance["unit"]
    window = allowance["window"]
    if window["kind"] == "fixed":
        start, end = parse_ts(window["start"]), parse_ts(window["end"])
        assert start < end
        assert start <= decided_at < end, case["id"]
    elif window["kind"] == "rolling":
        assert window["duration_seconds"] > 0
        anchor = parse_ts(window["anchor_at"])
        # Decision time falls inside some anchored rolling window.
        elapsed = (decided_at - anchor).total_seconds()
        assert elapsed >= 0 and elapsed % window["duration_seconds"] >= 0
    else:  # pragma: no cover - fixture guard
        raise AssertionError(window["kind"])
    if allowance.get("denominator") is not None:
        assert isinstance(allowance["denominator"], int) and allowance["denominator"] >= 0
    assert obs["status"] in ("measured", "estimated", "unavailable", "unsupported")
    if obs["status"] in ("measured", "estimated"):
        assert isinstance(obs["value"], int) and obs["value"] >= 0, case["id"]
    else:
        assert obs["value"] is None and obs.get("reason"), case["id"]
    assert parse_ts(obs["observed_at"]) <= decided_at, case["id"]
    if obs.get("expires_at") is not None:
        assert parse_ts(obs["expires_at"]) > parse_ts(obs["observed_at"]), case["id"]
    charge = case["charge"]
    assert charge["currency"] == "USD"
    if charge["status"] == "measured":
        assert isinstance(charge["value"], (int, float)) and charge["value"] >= 0
    else:
        assert charge["value"] is None


class EntitlementEvidenceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.doc = json.loads(FIXTURE.read_text(encoding="utf-8"))
        cls.decided_at = parse_ts(cls.doc["decided_at"])
        cls.cases = {c["id"]: c for c in cls.doc["cases"]}

    def test_fixture_shape_is_valid(self):
        self.assertEqual(self.doc["schema_version"], 1)
        self.assertGreaterEqual(len(self.cases), 12)
        for case in self.cases.values():
            validate_case(case, self.decided_at)

    def test_every_case_classifies_as_expected(self):
        for case_id, case in self.cases.items():
            with self.subTest(case=case_id):
                outcome, reasons, remaining = classify(case, self.decided_at)
                expected = case["expected"]
                self.assertEqual(outcome, expected["outcome"])
                self.assertEqual(reasons, expected["reasons"])
                self.assertEqual(remaining, expected["remaining_capacity"])

    def test_required_scenarios_present(self):
        outcomes = {c["expected"]["outcome"] for c in self.cases.values()}
        for outcome in [
            "measurable_complete",
            "verified_zero",
            "unknown_consumption",
            "unsupported_source",
            "stale_evidence",
            "ambiguous_sharing",
            "incompatible_unit",
            "missing_denominator",
            "unsupported_enforcement",
        ]:
            self.assertIn(outcome, outcomes, outcome)
        # partial_coverage is a collected reason (its fixture case
        # also carries unsupported_source, which outranks it).
        all_reasons = {
            reason
            for case in self.cases.values()
            for reason in case["expected"]["reasons"]
        }
        self.assertIn("partial_coverage", all_reasons)
        # Shared allowance across two fictional actors + independent.
        self.assertIn("shared_two_actors_complete", self.cases)
        self.assertIn("independent_complete", self.cases)
        self.assertIn("rolling_window_complete", self.cases)

    def test_charge_evidence_never_establishes_entitlement(self):
        # A measured charge with only price-label / billing-line
        # entitlement sources still classifies unsupported_source.
        for case_id in ("price_label_only", "billing_line_is_charge_only"):
            case = self.cases[case_id]
            self.assertEqual(case["charge"]["status"], "measured")
            outcome, _, remaining = classify(case, self.decided_at)
            self.assertEqual(outcome, "unsupported_source", case_id)
            self.assertIsNone(remaining, case_id)

    def test_token_count_never_establishes_entitlement(self):
        case = self.cases["token_count_only"]
        outcome, reasons, remaining = classify(case, self.decided_at)
        self.assertEqual(outcome, "unsupported_source")
        self.assertEqual(reasons, ["unsupported_source"])
        self.assertIsNone(remaining)


if __name__ == "__main__":
    unittest.main()
