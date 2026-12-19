"""P12-RM09: observed consumption settlement for failed attempts.

Offline, synthetic only. A failed attempt's measured billing usage can
be settled as observed consumption (financial accounting only) without
accepting the work or authorizing retry; joins remain fail-closed,
settlement is exactly-once across replay/restart/interruption.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.execution import ExecutionService  # noqa: E402
from factorist.store import RequestStore  # noqa: E402
from test_product_reconciliation import REPORTED, BillingReconciliationTest  # noqa: E402
from test_product_verification import FIXTURE, NOW, patched_validator  # noqa: E402


class ObservedSettlementTest(BillingReconciliationTest):
    def _execute_failed_w2(self, admitted):
        self.fake.exit_code = 1
        self.fake.receipt = {
            "status": "failed", "id": "exec-failed-rm09",
            "report": "exec-failed-rm09/report.json", "exit_code": 1,
        }
        self.fake.report = {
            "status": "failed",
            "model_selection": {
                "requested": "demo/m",
                "selected_before": "demo/m",
                "selected_after": "demo/m",
                "compliance": "unverified",
                "first_effective_mismatch": False,
            },
            "exit_code": 1,
        }
        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        return self.execution.execute(
            self.actor("os:olga"), "cmd-exec-rm09-failed",
            {
                "admission_id": admitted["admission_id"],
                "plan_id": self._recon_plan_id,
                "work_id": "W2",
                "product_id": "factorist",
                "selector": "demo/m",
                "expected_base_commit": self.base_commit,
                "target": {
                    "repo": "factorist",
                    "base_commit": self.base_commit,
                    "allowed_paths": ["scripts/validate_manifest.py"],
                },
                "allowed_paths": ["scripts/validate_manifest.py"],
                "freshness_evidence": {
                    "evaluated_at": FIXTURE["evaluated_at"],
                    "availability": FIXTURE["state"]["resources"]["A"]["availability"],
                    "discovery": FIXTURE["state"]["resources"]["A"]["discovery"],
                },
            },
            NOW,
        )

    def _record_failed_bundle(self, attempt, admitted):
        # All seven records except artifact verdict (no verification
        # for failed work); receipt truthfully reports failure.
        self._record_all(
            attempt, admitted, skip_kinds=("artifact_verdict", "receipt_report", "billing_line")
        )
        actor = self.actor("os:olga")
        self.store.record_reconciliation_evidence(
            actor, "cmd-ev-rm09-receipt",
            {
                "attempt_id": attempt["attempt_id"],
                "claimed_attempt_id": attempt["attempt_id"],
                "kind": "receipt_report", "record_id": "receipt:failed-rm09",
                "digest": attempt["report_digest"],
                "launch_id": "launch:synthetic-001", "status": "failed",
            },
            NOW,
        )
        self.store.record_reconciliation_evidence(
            actor, "cmd-ev-rm09-billing",
            {
                "attempt_id": attempt["attempt_id"],
                "claimed_attempt_id": attempt["attempt_id"],
                "kind": "billing_line", "record_id": "billing:failed-rm09",
                "account": "acct", "model": "m", "amount": 4, "currency": "USD",
                "unit": "request", "status": "measured", "usage_scope": "whole_attempt",
                "window_start": 1767220000, "window_end": 1767230000,
                "reported_at": REPORTED,
            },
            NOW,
        )

    def test_failed_attempt_observed_consumption_settles_without_acceptance(self):
        admitted = self._admit_w2_with_reservation()
        attempt = self._execute_failed_w2(admitted)
        self.assertEqual(attempt["state"], "failed", attempt)
        self._record_failed_bundle(attempt, admitted)
        # Without the authorized disposition: unresolved, preserved.
        unresolved = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-recon-rm09-unresolved", attempt["attempt_id"], NOW
        )
        self.assertEqual(unresolved["status"], "unresolved", unresolved)
        reservation = self.store.get_allowance_reservation(
            "allowance:synthetic-shared-001", "op-recon-1"
        )
        self.assertEqual(reservation["state"], "outstanding")
        # With the disposition: observed consumption settles exactly 4.
        settled = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-recon-rm09-observed", attempt["attempt_id"], NOW,
            settle_observed=True,
        )
        self.assertEqual(settled["status"], "observed_settled", settled)
        self.assertEqual(settled["observed_consumption"], 4)
        self.assertTrue(settled["block_work"], settled)
        reservation = self.store.get_allowance_reservation(
            "allowance:synthetic-shared-001", "op-recon-1"
        )
        self.assertEqual(reservation["state"], "settled")
        self.assertEqual(reservation["confirmed_amount"], 4)
        # Acceptance remains separate: attempt is still failed.
        stored = self.store.get_attempt(self.actor("os:olga"), attempt["attempt_id"], NOW)
        self.assertEqual(stored["state"], "failed")
        # Replay does not double-settle; balances survive reopen.
        replayed = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-recon-rm09-observed-2", attempt["attempt_id"], NOW,
            settle_observed=True,
        )
        self.assertEqual(replayed["status"], "observed_settled", replayed)
        self.assertTrue(replayed.get("already_settled"), replayed)
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        balances = reopened.allowance_balances(
            "allowance:synthetic-shared-001", reservation["window_key"]
        )
        self.assertEqual(balances["confirmed"], 4)

    def test_observed_settlement_blocked_by_join_reasons(self):
        admitted = self._admit_w2_with_reservation()
        attempt = self._execute_failed_w2(admitted)
        self.assertEqual(attempt["state"], "failed", attempt)
        # Wrong-artifact billing identity (account mismatch) must hold
        # even with settle_observed: join reasons are not waivable.
        self._record_failed_bundle(attempt, admitted)
        # Tamper: billing account already recorded acct; instead use a
        # duplicate wrong billing record to force a join reason.
        self.store.record_reconciliation_evidence(
            self.actor("os:olga"), "cmd-ev-rm09-wrong",
            {
                "attempt_id": attempt["attempt_id"],
                "claimed_attempt_id": attempt["attempt_id"],
                "kind": "billing_line", "record_id": "billing:wrong-rm09",
                "account": "other-acct", "model": "m", "amount": 4, "currency": "USD",
                "unit": "request", "status": "measured", "usage_scope": "whole_attempt",
                "window_start": 1767220000, "window_end": 1767230000,
                "reported_at": REPORTED,
            },
            NOW,
        )
        result = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-recon-rm09-blocked", attempt["attempt_id"], NOW,
            settle_observed=True,
        )
        self.assertEqual(result["status"], "unresolved", result)
        reservation = self.store.get_allowance_reservation(
            "allowance:synthetic-shared-001", "op-recon-1"
        )
        self.assertEqual(reservation["state"], "outstanding")

    def test_interruption_before_settle_commit_retry_succeeds_once(self):
        admitted = self._admit_w2_with_reservation()
        attempt = self._execute_failed_w2(admitted)
        self.assertEqual(attempt["state"], "failed", attempt)
        self._record_failed_bundle(attempt, admitted)

        def hook(point):
            raise RuntimeError("simulated crash")

        hooked = RequestStore(self.db, fault_hook=hook)
        self.addCleanup(hooked.close)
        crashing = ExecutionService(
            hooked, self.fake, self.target, self.adapter_path,
            Path(self.tmp.name) / "workspaces-rm09",
            max_snapshot_age_seconds=3600, synthetic_clock=True,
        )
        with self.assertRaises(RuntimeError):
            crashing.reconcile_billing_evidence(
                self.actor("os:olga"), "cmd-recon-rm09-crash", attempt["attempt_id"], NOW,
                settle_observed=True,
            )
        reservation = self.store.get_allowance_reservation(
            "allowance:synthetic-shared-001", "op-recon-1"
        )
        self.assertEqual(reservation["state"], "outstanding")
        settled = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-recon-rm09-retry", attempt["attempt_id"], NOW,
            settle_observed=True,
        )
        self.assertEqual(settled["status"], "observed_settled", settled)
        reservation = self.store.get_allowance_reservation(
            "allowance:synthetic-shared-001", "op-recon-1"
        )
        self.assertEqual(reservation["confirmed_amount"], 4)
