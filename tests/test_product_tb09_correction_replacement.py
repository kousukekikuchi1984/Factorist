"""P12-TB09 (#176): corrections bound to independent replacement values.

Offline, synthetic only. Identical original/proof digests are reused
across isolated databases (one harness DB per test method): the
independent replacement row supports amount 1, so 1 matches and 7
does not. A registered document digest without a verified
replacement row is never sufficient.
"""

import sqlite3
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.store import AdmissionDenied, RequestStore, StaleVersion  # noqa: E402
from test_product_reconciliation import REPORTED, WINDOW  # noqa: E402
from test_product_reconciliation_corrections import (  # noqa: E402
    ReconciliationCorrectionTest,
)
from test_product_verification import NOW  # noqa: E402

KEY = "allowance:synthetic-shared-001"


class TB09CorrectionReplacementTest(ReconciliationCorrectionTest):
    def _record_billing_no_time_amount(self, attempt, amount=1,
                                       command_id="cmd-tb09-billing"):
        return self.store.record_reconciliation_evidence(
            self.actor("os:olga"), command_id,
            {
                "attempt_id": attempt["attempt_id"],
                "claimed_attempt_id": attempt["attempt_id"],
                "kind": "billing_line", "record_id": "billing:correction-001",
                "account": "acct", "model": "m", "amount": amount,
                "currency": "USD", "unit": "request", "status": "measured",
                "usage_scope": "whole_attempt",
                "window_start": WINDOW["start"], "window_end": WINDOW["end"],
                "source": "provider_billing",
            },
            NOW,
        )

    def _preload_replacement(self, attempt, **field_overrides):
        fields = {
            "kind": "billing_line", "record_id": "billing:correction-001",
            "account": "acct", "model": "m", "amount": 1,
            "currency": "USD", "unit": "request", "status": "measured",
            "usage_scope": "whole_attempt", "window_start": WINDOW["start"],
            "window_end": WINDOW["end"], "reported_at": REPORTED,
        }
        fields.update(field_overrides)
        self.preload_external_fact(fields, attempt["attempt_id"])

    def _setup(self, amount=1):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted, skip_kinds=("billing_line",))
        recorded = self._record_billing_no_time_amount(attempt, amount=amount)
        return admitted, attempt, recorded["evidence_id"]

    def _reservation(self):
        return self.store.get_allowance_reservation(KEY, "op-recon-1")

    def _evaluate(self, attempt):
        return self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)

    def _assert_unresolved(self, attempt, *reasons):
        evaluation = self._evaluate(attempt)
        self.assertEqual(evaluation["status"], "unresolved", evaluation)
        for reason in reasons:
            self.assertIn(reason, evaluation["reasons"], evaluation)
        self.assertEqual(self._reservation()["state"], "outstanding")
        return evaluation

    # --- AC2: identical digests, fresh stores; accept 1, reject 7 ---

    def test_ac2_missing_time_correction_amount_1_accepted_and_restart_stable(self):
        admitted, attempt, evidence_id = self._setup(amount=1)
        self._preload_replacement(attempt)
        correction = self._correct(attempt, evidence_id, "cmd-tb09-corr-1", preload=False)
        self.assertEqual(correction["version"], 2)
        evaluation = self._evaluate(attempt)
        self.assertEqual(evaluation["status"], "matched", evaluation)
        result = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-tb09-recon-1", attempt["attempt_id"],
            "2026-01-01T01:00:00Z")
        self.assertEqual(result["status"], "matched", result)
        self.assertEqual(self._reservation()["confirmed_amount"], 1)
        # restart: chain revalidates from durable capture, no second charge
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        self.assertEqual(
            reopened.evaluate_reconciliation(
                attempt["attempt_id"], "2026-01-01T01:00:00Z")["status"], "matched")
        balances = reopened.allowance_balances(KEY, self._reservation()["window_key"])
        self.assertEqual(balances["confirmed"], 1)
        reopened2 = RequestStore(self.db)
        self.addCleanup(reopened2.close)
        self.assertEqual(
            reopened2.allowance_balances(KEY, self._reservation()["window_key"]), balances)

    def test_ac2_missing_time_correction_amount_7_rejected(self):
        admitted, attempt, evidence_id = self._setup(amount=1)
        balances_before = self.store.allowance_balances(KEY, self._reservation()["window_key"])
        self._preload_replacement(attempt)  # independent row supports amount 1 only
        self._correct(attempt, evidence_id, "cmd-tb09-corr-7", preload=False, amount=7)
        self._assert_unresolved(attempt, "external_source_mismatch:billing_line")
        result = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-tb09-recon-7", attempt["attempt_id"], NOW)
        self.assertEqual(result["status"], "unresolved", result)
        self.assertEqual(
            self.store.allowance_balances(KEY, self._reservation()["window_key"]),
            balances_before)

    def test_ac2_changed_time_against_replacement_rejected(self):
        admitted, attempt, evidence_id = self._setup(amount=1)
        self._preload_replacement(attempt)
        self._correct(attempt, evidence_id, "cmd-tb09-corr-time", preload=False,
                      reported_at=REPORTED - 10)
        self._assert_unresolved(attempt, "external_source_mismatch:billing_line")

    def test_ac2_changed_unit_against_replacement_rejected(self):
        admitted, attempt, evidence_id = self._setup(amount=1)
        self._preload_replacement(attempt)
        self._correct(attempt, evidence_id, "cmd-tb09-corr-unit", preload=False, unit="token")
        self._assert_unresolved(
            attempt, "external_source_mismatch:billing_line", "unit_incompatible")

    def test_ac2_changed_model_against_replacement_rejected(self):
        admitted, attempt, evidence_id = self._setup(amount=1)
        self._preload_replacement(attempt)
        self._correct(attempt, evidence_id, "cmd-tb09-corr-model", preload=False,
                      model="other-model")
        self._assert_unresolved(
            attempt, "external_source_mismatch:billing_line", "billing_model_mismatch")

    def test_ac1_wrong_original_digest_denied_at_record(self):
        admitted, attempt, evidence_id = self._setup(amount=1)
        self._preload_replacement(attempt)
        with self.assertRaises(AdmissionDenied) as ctx:
            self._correct(attempt, evidence_id, "cmd-tb09-corr-wrongorig",
                          preload=False, original_digest="0" * 64)
        self.assertEqual(ctx.exception.fields.get("reason"),
                         "correction_original_digest_mismatch")
        self.assertEqual(
            self.store.list_reconciliation_corrections(attempt["attempt_id"]), [])

    def test_ac2_self_asserted_correction_without_row_cannot_match(self):
        admitted, attempt, evidence_id = self._setup(amount=1)
        # No replacement row preloaded anywhere: source text + claimed
        # IDs + registered-document proof alone must not match.
        self._correct(attempt, evidence_id, "cmd-tb09-corr-self", preload=False)
        self._assert_unresolved(attempt, "external_source_unresolved:billing_line")

    # --- AC3: chain integrity, replay, legacy, post-settlement, restart ---

    def test_ac3_competing_version_stale_denied(self):
        admitted, attempt, evidence_id = self._setup(amount=1)
        self._preload_replacement(attempt)
        self._correct(attempt, evidence_id, "cmd-tb09-corr-v2", preload=False)
        with self.assertRaises(StaleVersion):
            self._correct(attempt, evidence_id, "cmd-tb09-corr-competing", preload=False)
        corrections = self.store.list_reconciliation_corrections(attempt["attempt_id"])
        self.assertEqual(len(corrections), 1)
        self.assertEqual(corrections[0]["version"], 2)

    def test_ac3_stale_replay_same_command_single_correction(self):
        admitted, attempt, evidence_id = self._setup(amount=1)
        self._preload_replacement(attempt)
        first = self._correct(attempt, evidence_id, "cmd-tb09-corr-replay", preload=False)
        self.assertFalse(first["replayed"])
        replay = self._correct(attempt, evidence_id, "cmd-tb09-corr-replay", preload=False)
        self.assertTrue(replay["replayed"])
        self.assertEqual(
            len(self.store.list_reconciliation_corrections(attempt["attempt_id"])), 1)
        self.assertEqual(self._evaluate(attempt)["status"], "matched")

    def test_ac3_legacy_unverified_correction_fails_closed(self):
        admitted, attempt, evidence_id = self._setup(amount=1)
        original = next(
            r for r in self.store.list_reconciliation_evidence(attempt["attempt_id"])
            if r["evidence_id"] == evidence_id)
        row = dict(original)
        row.update({
            "correction_id": "cr-900", "version": 2,
            "source": "provider_billing", "registered_source": None,
            "registered_source_revision": None, "registered_source_digest": None,
            "evidence_source": None, "original_digest": None,
            "command_id": "cmd-tb09-legacy", "reason": "legacy correction",
            "amount": 7, "reported_at": REPORTED,
            "created_by": "olga", "grant_id": "grant-olga", "created_at": NOW,
        })
        columns = [
            "correction_id", "evidence_id", "attempt_id", "kind", "record_id", "version",
            "source", "registered_source", "registered_source_revision",
            "registered_source_digest", "evidence_source", "original_digest", "command_id",
            "reason", "digest", "account", "model", "selector", "artifact_digest", "revision",
            "launch_id", "decision_id", "admission_id", "amount", "currency", "unit",
            "usage_scope", "window_start", "window_end", "started_at", "ended_at",
            "reported_at", "status", "claimed_attempt_id", "created_by", "grant_id", "created_at",
        ]
        raw = sqlite3.connect(self.db)
        raw.execute(
            f"INSERT INTO reconciliation_corrections ({', '.join(columns)}) "
            f"VALUES ({', '.join('?' for _ in columns)})",
            tuple(row[c] for c in columns))
        raw.commit()
        raw.close()
        self._assert_unresolved(attempt, "correction_proof_invalid:billing_line")

    def test_ac3_post_settlement_correction_no_second_charge(self):
        admitted, attempt, evidence_id = self._setup(amount=1)
        self._preload_replacement(attempt)
        self._correct(attempt, evidence_id, "cmd-tb09-corr-settle-1", preload=False)
        result = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-tb09-recon-settle", attempt["attempt_id"], NOW)
        self.assertEqual(result["status"], "matched", result)
        self.assertEqual(self._reservation()["confirmed_amount"], 1)
        # Post-settlement correction to amount 7 (replacement still supports 1).
        payload = {
            "attempt_id": attempt["attempt_id"],
            "evidence_id": evidence_id,
            "expected_version": 2,
            "source": "provider_billing",
            "amount": 7,
            "reported_at": REPORTED,
            **self._proof_fields(attempt, evidence_id),
        }
        self.store.record_reconciliation_correction(
            self.actor("os:olga"), "cmd-tb09-corr-postsettle", payload, NOW,
            reason="Provider export corrected the amount after settlement")
        evaluation = self._evaluate(attempt)
        self.assertEqual(evaluation["status"], "unresolved", evaluation)
        self.assertIn("external_source_mismatch:billing_line", evaluation["reasons"])
        self.assertIn("settled_correction_pending_disposition", evaluation["reasons"])
        again = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-tb09-recon-postsettle", attempt["attempt_id"], NOW)
        self.assertEqual(again["status"], "unresolved", again)
        # No second charge, no implicit acceptance.
        self.assertEqual(self._reservation()["state"], "settled")
        self.assertEqual(self._reservation()["confirmed_amount"], 1)
        attempt_row = self.store._conn.execute(
            "SELECT disposition FROM attempts WHERE attempt_id=?",
            (attempt["attempt_id"],)).fetchone()
        self.assertIsNone(attempt_row["disposition"])


if __name__ == "__main__":
    unittest.main()
