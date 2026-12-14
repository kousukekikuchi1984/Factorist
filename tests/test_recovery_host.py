import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

import integration_host as host  # noqa: E402


def intent():
    return {
        "worker_snapshot": {
            host.ARTIFACT_NAME: host.sha256_hex(b"stale\n"),
            "criteria.txt": host.sha256_hex(host.EXPECTED_TEXT.encode()),
        }
    }


def inspection(launches=1, files=None, report=True):
    return {
        "launches": launches,
        "files": files if files is not None else {host.ARTIFACT_NAME: host.sha256_hex(b"x\n")},
        "report_present": report,
        "pids": {},
    }


class ReceiptOutcomeTest(unittest.TestCase):
    def test_missing_receipt_unresolved(self):
        self.assertEqual(host.receipt_outcome(None, 0)["status"], "unknown")
        self.assertEqual(host.receipt_outcome("", 0)["reason"], "receipt missing")

    def test_malformed_receipt_unresolved(self):
        self.assertEqual(host.receipt_outcome("not json", 0)["reason"], "receipt malformed")

    def test_contradictory_status_exit_unresolved(self):
        outcome = host.receipt_outcome('{"status":"completed"}', 1)
        self.assertEqual(outcome["status"], "unknown")
        self.assertIn("contradictory", outcome["reason"])

    def test_valid_receipts(self):
        for status, code in (("completed", 0), ("failed", 1), ("unknown", 2)):
            outcome = host.receipt_outcome('{"status":"%s"}' % status, code)
            self.assertEqual(outcome["status"], status)
            self.assertIsNone(outcome["reason"])

    def test_receipt_report_contradiction(self):
        reason = host.check_receipt_report_consistency(
            {"status": "completed"}, {"status": "failed"}
        )
        self.assertIn("contradictory", reason)
        self.assertIsNone(
            host.check_receipt_report_consistency({"status": "completed"}, {"status": "completed"})
        )


class ReconcileTest(unittest.TestCase):
    def test_unresolved_never_retries(self):
        decision = host.reconcile(
            intent(), host.receipt_outcome(None, 0), inspection(launches=1)
        )
        self.assertEqual(decision["state"], "unresolved")
        self.assertFalse(decision["may_retry"])
        self.assertFalse(decision["may_new_attempt"])

    def test_never_started_requires_fresh_authorization(self):
        files = dict(intent()["worker_snapshot"])
        outcome = host.receipt_outcome(None, None)
        blocked = host.reconcile(
            intent(), outcome, inspection(launches=0, files=files, report=False)
        )
        self.assertEqual(blocked["state"], "not_started")
        self.assertTrue(blocked["never_started"])
        self.assertFalse(blocked["may_new_attempt"])

        allowed = host.reconcile(
            intent(),
            outcome,
            inspection(launches=0, files=files, report=False),
            fresh_authorization=True,
        )
        self.assertTrue(allowed["may_new_attempt"])

    def test_residual_changes_reported(self):
        decision = host.reconcile(
            intent(),
            host.receipt_outcome('{"status":"failed"}', 1),
            inspection(),
        )
        self.assertEqual(decision["state"], "failed")
        self.assertIn(host.ARTIFACT_NAME, decision["residual_files"])
        self.assertFalse(decision["may_retry"])


class IntentTest(unittest.TestCase):
    def test_intent_persisted_before_launch(self):
        admission = {"resource": "A", "selector": "demo/m", "account": "acct"}
        with tempfile.TemporaryDirectory() as tmp:
            intent = host.write_intent(Path(tmp) / "case", admission)
            text = (Path(tmp) / "case" / "intent.json").read_text()
            self.assertIn('"state": "prepared"', text)
            self.assertEqual(intent["state"], "prepared")


if __name__ == "__main__":
    unittest.main()
