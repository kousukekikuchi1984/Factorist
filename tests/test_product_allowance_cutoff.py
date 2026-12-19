"""P12-RM04-F: per-window consumption cutoff and exactly-once counting.

Offline, synthetic only. The provider aggregate (value +
other_consumption for shared keys) is total scope consumption as of
evidence.observed_at, including local settlements up to that instant.
Admission/gate count local confirmed settlements only after that
cutoff, so a settlement already reflected in the aggregate is not
counted twice, while a later settlement is counted exactly once.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.store import AdmissionDenied  # noqa: E402
from test_product_capacity_windows import CapacityWindowsTest  # noqa: E402
from test_product_verification import FIXTURE, NOW, patched_validator  # noqa: E402

KEY = "allowance:synthetic-shared-001"
FIXED = [{"kind": "fixed", "start": "2025-01-01T00:00:00Z", "end": "2030-01-01T00:00:00Z"}]


class AllowanceCutoffTest(CapacityWindowsTest):
    def _execute_w2(self, admitted, command_id):
        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        return self.execution.execute(
            self.actor("os:olga"), command_id,
            {
                "admission_id": admitted["admission_id"],
                "plan_id": self.plan_id,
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

    def _settle(self, operation_id, amount, when):
        reservation = self.store.get_allowance_reservation(KEY, operation_id)
        return self.store.settle_allowance_reservation(
            self.actor("os:olga"), KEY, operation_id, amount, when,
            window_key=reservation["window_key"],
        )

    def _release_slot(self, attempt_id, suffix):
        return self.execution.reconcile(
            self.actor("os:olga"), f"cmd-reconcile-{suffix}",
            attempt_id, "accept_outcome", NOW,
        )

    def test_settlement_before_observation_not_double_counted(self):
        self._amend_and_approve(self._policy(FIXED))
        first = self._admit(
            command_id="cmd-cut-1", operation_id="op-cut-1",
            evidence=self._evidence(value=0, other=0),
        )
        self.assertTrue(first["admitted"], first)
        outcome = self._execute_w2(first, "cmd-exec-cut-1")
        self.assertEqual(outcome["state"], "completed", outcome)
        # Settlement lands before the next observation instant.
        self._settle("op-cut-1", 80, "2025-12-30T00:00:00Z")
        self._release_slot(outcome["attempt_id"], "cut1")
        # Fresh revision (new plan) with the same policy terms.
        self._amend_and_approve(self._policy(FIXED))
        # Provider aggregate as of 2025-12-31 already includes the 80
        # (other_consumption); counting confirmed again would deny.
        second = self._admit(
            command_id="cmd-cut-2", operation_id="op-cut-2", max_bound=10,
            evidence=self._evidence(value=0, other=80),
        )
        self.assertTrue(second["admitted"], second)
        reservation = self.store.get_allowance_reservation(KEY, "op-cut-2")
        self.assertIsNotNone(reservation["external_observed_at"])
        gate = self.store.allowance_dispatch_gate(
            self.actor("os:olga"), second["admission_id"], now=NOW
        )
        self.assertEqual(gate["outcome"], "allow", gate)

    def test_settlement_after_observation_counted_once(self):
        self._amend_and_approve(self._policy(FIXED))
        first = self._admit(
            command_id="cmd-cut-3", operation_id="op-cut-3",
            evidence=self._evidence(value=0, other=0),
        )
        self.assertTrue(first["admitted"], first)
        outcome = self._execute_w2(first, "cmd-exec-cut-3")
        self.assertEqual(outcome["state"], "completed", outcome)
        # Settlement after the next observation instant (2025-12-31):
        # aggregate predates it, so local confirmed counts too.
        self._settle("op-cut-3", 95, "2026-01-01T00:00:00Z")
        self._release_slot(outcome["attempt_id"], "cut3")
        self._amend_and_approve(self._policy(FIXED))
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit(
                command_id="cmd-cut-4", operation_id="op-cut-4", max_bound=10,
                evidence=self._evidence(value=0, other=80),
            )
        self.assertEqual(ctx.exception.fields["reason"], "insufficient_capacity")

    def test_independent_sharing_ignores_cutoff(self):
        # Independent keys: aggregate is only this attempt's value and
        # cannot prove inclusion of earlier settlements, so confirmed
        # stays unfiltered (conservative) even before observed_at.
        policy = self._policy(FIXED)
        policy["sharing"] = "independent"
        self._amend_and_approve(policy)
        first = self._admit(
            command_id="cmd-cut-ind-1", operation_id="op-cut-ind-1",
            evidence=self._evidence(value=0, other=0),
        )
        self.assertTrue(first["admitted"], first)
        outcome = self._execute_w2(first, "cmd-exec-cut-ind-1")
        self.assertEqual(outcome["state"], "completed", outcome)
        self._settle("op-cut-ind-1", 95, "2025-12-30T00:00:00Z")
        self._release_slot(outcome["attempt_id"], "cutind")
        policy2 = self._policy(FIXED)
        policy2["sharing"] = "independent"
        self._amend_and_approve(policy2)
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit(
                command_id="cmd-cut-ind-2", operation_id="op-cut-ind-2",
                max_bound=10, evidence=self._evidence(value=0, other=0),
            )
        self.assertEqual(ctx.exception.fields["reason"], "insufficient_capacity")

    def test_populated_migration_restores_cutoff_column(self):
        self._amend_and_approve(self._policy(FIXED))
        admitted = self._admit(
            command_id="cmd-cut-5", operation_id="op-cut-5",
            evidence=self._evidence(value=0, other=0),
        )
        self.assertTrue(admitted["admitted"], admitted)
        import sqlite3

        from factorist.store import RequestStore

        raw = sqlite3.connect(self.db)
        raw.execute("ALTER TABLE allowance_reservations DROP COLUMN external_observed_at")
        raw.commit()
        raw.close()
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        cols = {
            row[1]
            for row in reopened._conn.execute("PRAGMA table_info(allowance_reservations)")
        }
        self.assertIn("external_observed_at", cols)
        row = reopened.get_allowance_reservation(KEY, "op-cut-5")
        self.assertIsNotNone(row)
        self.assertEqual(row["state"], "outstanding")
        self.assertIsNone(row["external_observed_at"])
