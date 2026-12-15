import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

import integration_host as host  # noqa: E402

FIXTURE = ROOT / "tests/fixtures/allocist-selected.input.json"


def selected_decision():
    return {
        "outcome": {
            "kind": "Selected",
            "binding": {
                "resource": "A",
                "agent": "agent1",
                "model": "m",
                "selector": "demo/m",
                "provider": "vendor",
                "account": "acct",
                "profile": "isolated",
            },
        }
    }


def load_input():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


class BlockedAdmissionTest(unittest.TestCase):
    def test_non_selected_outcomes_rejected(self):
        data = load_input()
        for kind in ("Deferred", "Rejected"):
            with self.subTest(kind=kind):
                with self.assertRaises(host.HostError):
                    host.admit({"outcome": {"kind": kind}}, data)

    def test_unsupported_binding_rejected(self):
        data = load_input()
        data["catalog_revision"] = "rX"
        with self.assertRaisesRegex(host.HostError, "unsupported binding"):
            host.admit(selected_decision(), data)

    def test_stale_facts_rejected(self):
        data = load_input()
        data["evaluated_at"] = 120  # evidence expires at 110
        for kind in ("availability", "discovery"):
            data["state"]["resources"]["A"][kind]["expires_at"] = 110
        with self.assertRaisesRegex(host.HostError, "stale facts"):
            host.admit(selected_decision(), data)

    def test_unenforceable_route_rejected(self):
        data = load_input()
        data["state"]["resources"]["A"]["discovery"]["value"]["selection_supported"] = False
        with self.assertRaisesRegex(host.HostError, "cannot enforce"):
            host.admit(selected_decision(), data)

    def test_unexact_route_rejected(self):
        data = load_input()
        data["resources"]["A"]["capabilities"]["exact_selection"] = False
        with self.assertRaisesRegex(host.HostError, "cannot enforce"):
            host.admit(selected_decision(), data)

    def test_required_account_mismatch_rejected(self):
        with self.assertRaisesRegex(host.HostError, "required account"):
            host.admit(
                selected_decision(),
                load_input(),
                policy={"required_account": "other-acct"},
            )


class ReservationTest(unittest.TestCase):
    def test_reservation_failure_never_switches_candidates(self):
        admission = host.admit(selected_decision(), load_input())
        with self.assertRaisesRegex(host.HostError, "reservation failed.*not switching"):
            host.reserve(admission, unavailable_resources={"A"})
        reservation = host.reserve(admission, unavailable_resources={"B"})
        self.assertEqual(reservation["status"], "reserved")


class PostExecutionCheckTest(unittest.TestCase):
    def setUp(self):
        self.admission = host.admit(selected_decision(), load_input())

    def test_clean_report_not_blocked(self):
        report = {
            "model_selection": {
                "requested": "demo/m",
                "selected_after": "demo/m",
                "compliance": "unverified",
            }
        }
        result = host.post_execution_check(report, self.admission)
        self.assertFalse(result["publication_blocked"])

    def test_substituted_model_blocks_publication(self):
        report = {
            "model_selection": {
                "requested": "demo/m",
                "selected_after": "demo/other",
                "compliance": "unverified",
            }
        }
        result = host.post_execution_check(report, self.admission)
        self.assertTrue(result["substitution_detected"])
        self.assertTrue(result["publication_blocked"])

    def test_effective_model_violation_blocks_publication(self):
        report = {
            "model_selection": {
                "requested": "demo/m",
                "selected_after": "demo/m",
                "compliance": "violation",
                "first_effective_mismatch": "demo/other",
            }
        }
        result = host.post_execution_check(report, self.admission)
        self.assertTrue(result["publication_blocked"])

    def test_missing_report_with_no_evidence_not_flagged_as_substitution(self):
        # A missing report yields no substitution evidence; callers that
        # require a report must check separately (the F05 summary records
        # the receipt, and only an observed mismatch blocks here).
        result = host.post_execution_check(None, self.admission)
        self.assertFalse(result["substitution_detected"])


if __name__ == "__main__":
    unittest.main()
