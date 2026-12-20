"""P12-RM08: causal ordering / timing validation for reconciliation.

Offline, synthetic only. Billing evidence reported before launch start is
unresolved; unknown timing is rejected; valid boundaries remain matchable.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.store import AdmissionDenied  # noqa: E402
from test_product_reconciliation import BillingReconciliationTest, STARTED, REPORTED, NOW  # noqa: E402


class ReconciliationOrderingTest(BillingReconciliationTest):
    def _record_billing(self, attempt, admitted, command_id, **overrides):
        record = {
            "kind": "billing_line", "record_id": "billing:synthetic-001",
            "account": "acct", "model": "m", "amount": 3, "currency": "USD",
            "unit": "request", "status": "measured", "usage_scope": "whole_attempt",
            "window_start": 1767220000, "window_end": 1767230000,
            "reported_at": REPORTED, "source": "provider_billing",
        }
        record.update(overrides)
        return self.store.record_reconciliation_evidence(
            self.actor("os:olga"), command_id,
            {"attempt_id": attempt["attempt_id"], **record}, NOW,
        )
    def test_populated_migration_restores_claimed_column(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted, skip_kinds=("billing_line",))
        self._record_billing(
            attempt, admitted, "cmd-ev-rm08f1-mig",
            claimed_attempt_id=attempt["attempt_id"],
        )
        import sqlite3

        from factorist.store import RequestStore

        raw = sqlite3.connect(self.db)
        raw.execute("ALTER TABLE reconciliation_evidence DROP COLUMN claimed_attempt_id")
        raw.commit()
        raw.close()
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        cols = {
            row[1]
            for row in reopened._conn.execute("PRAGMA table_info(reconciliation_evidence)")
        }
        self.assertIn("claimed_attempt_id", cols)
        rows = reopened.list_reconciliation_evidence(attempt["attempt_id"])
        self.assertEqual(len(rows), 7)
        self.assertTrue(all(r["claimed_attempt_id"] is None for r in rows))

    def test_missing_attribution_unresolved(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted, skip_kinds=("billing_line",))
        self._record_billing(attempt, admitted, "cmd-ev-rm08f1-attr")
        result = self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertEqual(result["status"], "unresolved")
        self.assertIn("missing_attribution:billing_line", result["reasons"])

    def test_claimed_mismatch_denied_at_record_time(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        with self.assertRaises(AdmissionDenied) as ctx:
            self._record_billing(
                attempt, admitted, "cmd-ev-rm08f1-claim",
                claimed_attempt_id="attempt-999",
            )
        self.assertEqual(ctx.exception.fields["reason"], "cross_attempt_reuse")

    def test_duplicate_billing_record_unresolved(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted)
        self._record_billing(
            attempt, admitted, "cmd-ev-rm08f1-dup",
            record_id="billing:synthetic-002", claimed_attempt_id=attempt["attempt_id"],
        )
        result = self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertEqual(result["status"], "unresolved")
        self.assertIn("duplicate_record:billing_line", result["reasons"])

    def test_window_conflict_unresolved(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted, skip_kinds=("billing_line",))
        self._record_billing(
            attempt, admitted, "cmd-ev-rm08f1-window",
            window_start=STARTED + 100, claimed_attempt_id=attempt["attempt_id"],
        )
        result = self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertIn("window_conflict", result["reasons"])

    def test_reported_before_launch_start_unresolved(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted, reported_at=STARTED - 1)
        result = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-recon-rm08-before", attempt["attempt_id"], NOW
        )
        self.assertEqual(result["status"], "unresolved")
        self.assertIn("billing_reported_before_launch", result["reasons"])
        reservation = self.store.get_allowance_reservation(
            "allowance:synthetic-shared-001", "op-recon-1"
        )
        self.assertEqual(reservation["state"], "outstanding")

    def test_reported_at_launch_start_boundary_matches(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted, reported_at=STARTED)
        result = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-recon-rm08-boundary", attempt["attempt_id"], NOW
        )
        self.assertEqual(result["status"], "matched", result)

    def test_unknown_reported_at_unresolved(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        # Record all except billing, then record billing without reported_at.
        actor = self.actor("os:olga")
        attempt_id = attempt["attempt_id"]
        admission_row = self.store._conn.execute(
            "SELECT e.decision_digest AS decision_digest FROM admissions a"
            " JOIN evaluations e ON e.evaluation_id = a.evaluation_id"
            " WHERE a.admission_id = ?",
            (admitted["admission_id"],),
        ).fetchone()
        link = self.store._conn.execute(
            "SELECT head_revision FROM context_links WHERE request_id = 'R1'"
        ).fetchone()
        records = [
            {"kind": "allocist_decision", "record_id": "decision:synthetic-001", "digest": admission_row["decision_digest"], "source": "allocist"},
            {"kind": "admission", "record_id": admitted["admission_id"], "source": "factorist_admission"},
            {"kind": "external_launch", "record_id": "launch:synthetic-001", "selector": "demo/m", "account": "acct", "started_at": STARTED, "ended_at": 1767225500, "source": "external_launch"},
            {"kind": "receipt_report", "record_id": "receipt:synthetic-001", "digest": attempt["report_digest"], "launch_id": "launch:synthetic-001", "status": "completed", "source": "delegist_receipt"},
            {"kind": "artifact_verdict", "record_id": "verdict:synthetic-001", "artifact_digest": attempt["tree_digest_after"], "source": "independent_verification"},
            {"kind": "contextist_record", "record_id": "contextist:synthetic-001", "revision": (str(link["head_revision"]) if link and link["head_revision"] else "ctx-syn-7"), "source": "contextist"},
            {"kind": "billing_line", "record_id": "billing:synthetic-001", "account": "acct", "model": "m", "amount": 3, "currency": "USD", "unit": "request", "status": "measured", "usage_scope": "whole_attempt", "window_start": 1767220000, "window_end": 1767230000, "source": "provider_billing"},
        ]
        for i, record in enumerate(records):
            self.store.record_reconciliation_evidence(
                actor, f"cmd-ev-rm08-{i}-{record['kind']}", {"attempt_id": attempt_id, "claimed_attempt_id": attempt_id, **record}, NOW
            )
        result = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-recon-rm08-unknown", attempt["attempt_id"], NOW
        )
        self.assertEqual(result["status"], "unresolved")
        self.assertIn("billing_timing_unknown", result["reasons"])
