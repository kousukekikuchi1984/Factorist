"""P12-RM08-F2: audited append-only corrections to immutable evidence.

Offline, synthetic only. Corrections reference the original record,
its chain version, an independent source, and a reason; originals are
never overwritten, missing fields are never inferred, and settled
discrepancies hold for explicit disposition (#105).
"""

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.store import AdmissionDenied, NotFound, RequestStore, StaleVersion  # noqa: E402
from test_product_reconciliation import REPORTED, WINDOW, BillingReconciliationTest  # noqa: E402
from test_product_verification import NOW  # noqa: E402


PROOF_SOURCE_ID = "provider-billing-export"
PROOF_DIGEST = hashlib.sha256(b"ac09-provider-billing-export").hexdigest()


def _original_digest(store, attempt, evidence_id):
    for row in store.list_reconciliation_evidence(attempt["attempt_id"]):
        if row["evidence_id"] == evidence_id:
            return RequestStore._evidence_original_digest(row)
    return "0" * 64  # missing row: let the store deny NotFound


class ReconciliationCorrectionTest(BillingReconciliationTest):
    def setUp(self):
        super().setUp()
        doc = json.loads(self.mapping_path.read_text(encoding="utf-8"))
        for principal in doc["principals"]:
            if principal["external_id"] == "os:carol":
                principal["operations"] = sorted(set(principal["operations"] + ["register_source"]))
        self.mapping_path.write_text(json.dumps(doc), encoding="utf-8")
        self.store.register_source(
            self.actor("os:carol"), "cmd-ac09-register-proof-source",
            {
                "source_id": PROOF_SOURCE_ID,
                "product_id": "factorist",
                "scope_type": "product",
                "locator": "synthetic://provider-billing-export/2026-01",
                "digest": PROOF_DIGEST,
                "authority_class": "observation",
                "custodian": "provider-export-office",
            },
            NOW,
        )

    def _proof_fields(self, attempt, evidence_id):
        return {
            "registered_source": PROOF_SOURCE_ID,
            "registered_source_revision": 1,
            "registered_source_digest": PROOF_DIGEST,
            "original_digest": _original_digest(self.store, attempt, evidence_id),
        }

    def _record_billing_no_time(self, attempt, command_id="cmd-ev-corr-billing"):
        return self.store.record_reconciliation_evidence(
            self.actor("os:olga"), command_id,
            {
                "attempt_id": attempt["attempt_id"],
                "claimed_attempt_id": attempt["attempt_id"],
                "kind": "billing_line",
                "record_id": "billing:correction-001",
                "account": "acct", "model": "m", "amount": 3, "currency": "USD",
                "unit": "request", "status": "measured", "usage_scope": "whole_attempt",
                "window_start": 1767220000, "window_end": 1767230000,
                "source": "provider_billing",
            },
            NOW,
        )

    def _billing_evidence_id(self, attempt):
        for row in self.store.list_reconciliation_evidence(attempt["attempt_id"]):
            if row["kind"] == "billing_line":
                return row["evidence_id"]
        raise AssertionError("billing evidence missing")

    def _correct(self, attempt, evidence_id, command_id, *, preload=True, **overrides):
        payload = {
            "attempt_id": attempt["attempt_id"],
            "evidence_id": evidence_id,
            "expected_version": 1,
            "source": "provider_billing",
            "reported_at": REPORTED,
            **self._proof_fields(attempt, evidence_id),
        }
        payload.update(overrides)
        if preload:
            # P12-TB09: freeze the corrected effective fields as the
            # independent replacement row unless the caller opts out
            # (reject/no-evidence cases preload a different row).
            original = next(
                (r for r in self.store.list_reconciliation_evidence(attempt["attempt_id"])
                 if r["evidence_id"] == evidence_id),
                None,
            )
            if original is not None and original["kind"] in ("external_launch", "billing_line"):
                effective = {"kind": original["kind"], "record_id": original["record_id"]}
                for field in ("amount", "currency", "unit", "account", "model", "status",
                              "usage_scope", "window_start", "window_end", "reported_at",
                              "selector", "started_at", "ended_at"):
                    value = payload.get(field, original.get(field))
                    if value is not None:
                        effective[field] = value
                self.preload_external_fact(effective, attempt["attempt_id"])
        return self.store.record_reconciliation_correction(
            self.actor("os:olga"), command_id, payload, NOW,
            reason="Independent provider export supplied reported_at",
        )

    def test_missing_time_corrected_and_original_preserved(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted, skip_kinds=("billing_line",))
        recorded = self._record_billing_no_time(attempt)
        evidence_id = recorded["evidence_id"]
        unresolved = self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertIn("billing_timing_unknown", unresolved["reasons"])
        correction = self._correct(attempt, evidence_id, "cmd-corr-1")
        self.assertEqual(correction["version"], 2)
        self.assertFalse(correction["replayed"])
        # Original row is unchanged (immutable); correction is separate.
        originals = self.store.list_reconciliation_evidence(attempt["attempt_id"])
        billing = [r for r in originals if r["kind"] == "billing_line"][0]
        self.assertIsNone(billing["reported_at"])
        self.assertEqual(
            len(self.store.list_reconciliation_corrections(attempt["attempt_id"])), 1
        )
        matched = self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertEqual(matched["status"], "matched", matched)
        # Identical replay returns the same correction, no duplicate.
        replayed = self._correct(attempt, evidence_id, "cmd-corr-1")
        self.assertTrue(replayed["replayed"])
        self.assertEqual(
            len(self.store.list_reconciliation_corrections(attempt["attempt_id"])), 1
        )

    def test_stale_version_and_cycle_rejected(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted, skip_kinds=("billing_line",))
        recorded = self._record_billing_no_time(attempt)
        evidence_id = recorded["evidence_id"]
        self._correct(attempt, evidence_id, "cmd-corr-2a")
        with self.assertRaises(StaleVersion):
            self._correct(attempt, evidence_id, "cmd-corr-2b")
        # A correction cannot reference another correction (cycle).
        with self.assertRaises(NotFound):
            self._correct(attempt, "cr-1", "cmd-corr-2c")

    def test_forged_claim_and_missing_source_rejected(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted, skip_kinds=("billing_line",))
        recorded = self._record_billing_no_time(attempt)
        evidence_id = recorded["evidence_id"]
        with self.assertRaises(AdmissionDenied) as ctx:
            self._correct(
                attempt, evidence_id, "cmd-corr-3a", claimed_attempt_id="attempt-999"
            )
        self.assertEqual(ctx.exception.fields["reason"], "cross_attempt_reuse")
        with self.assertRaises(AdmissionDenied):
            self._correct(attempt, evidence_id, "cmd-corr-3b", source=" ")

    def test_rollback_leaves_no_correction(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted, skip_kinds=("billing_line",))
        recorded = self._record_billing_no_time(attempt)
        evidence_id = recorded["evidence_id"]

        def hook(point):
            raise RuntimeError("simulated crash")

        hooked = RequestStore(self.db, fault_hook=hook)
        self.addCleanup(hooked.close)
        with self.assertRaises(RuntimeError):
            hooked.record_reconciliation_correction(
                self.actor("os:olga"), "cmd-corr-4",
                {
                    "attempt_id": attempt["attempt_id"],
                    "evidence_id": evidence_id,
                    "expected_version": 1,
                    "source": "provider_billing",
                    "reported_at": REPORTED,
                    **self._proof_fields(attempt, evidence_id),
                },
                NOW, reason="Independent provider export supplied reported_at",
            )
        self.assertEqual(
            self.store.list_reconciliation_corrections(attempt["attempt_id"]), []
        )
        unresolved = self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertIn("billing_timing_unknown", unresolved["reasons"])

    def test_settled_discrepancy_holds_for_disposition(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted)
        settled = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-recon-corr-settle", attempt["attempt_id"], NOW
        )
        self.assertEqual(settled["status"], "matched", settled)
        evidence_id = self._billing_evidence_id(attempt)
        self._correct(attempt, evidence_id, "cmd-corr-5", reported_at=REPORTED)
        result = self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertEqual(result["status"], "unresolved")
        self.assertIn("settled_correction_pending_disposition", result["reasons"])



    def _record_billing_amount(self, attempt, amount=3, command_id="cmd-ev-billing-amt"):
        return self.store.record_reconciliation_evidence(
            self.actor("os:olga"), command_id,
            {
                "attempt_id": attempt["attempt_id"],
                "claimed_attempt_id": attempt["attempt_id"],
                "kind": "billing_line", "record_id": "billing:synthetic-001",
                "account": "acct", "model": "m", "amount": amount,
                "currency": "USD", "unit": "request", "status": "measured",
                "usage_scope": "whole_attempt", "window_start": WINDOW["start"],
                "window_end": WINDOW["end"], "reported_at": REPORTED,
                "source": "provider_billing",
            },
            NOW,
        )

    def _preload_corrected_billing_amount_1(self, attempt):
        # P12-TB09: freeze the replacement row supporting amount 1
        # (all other decision fields as originally recorded).
        self.preload_external_fact({
            "kind": "billing_line", "record_id": "billing:synthetic-001",
            "account": "acct", "model": "m", "amount": 1,
            "currency": "USD", "unit": "request", "status": "measured",
            "usage_scope": "whole_attempt", "window_start": WINDOW["start"],
            "window_end": WINDOW["end"], "reported_at": REPORTED,
        }, attempt["attempt_id"])

    def test_settlement_uses_effective_corrected_amount(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted, skip_kinds=("billing_line",))
        self._record_billing_amount(attempt, amount=3)
        evidence_id = self._billing_evidence_id(attempt)
        self._preload_corrected_billing_amount_1(attempt)
        # Correction before settlement changes amount 3 -> 1.
        self.store.record_reconciliation_correction(
            self.actor("os:olga"), "cmd-corr-amt",
            {
                "attempt_id": attempt["attempt_id"],
                "evidence_id": evidence_id,
                "expected_version": 1,
                "source": "provider_billing",
                "amount": 1,
                **self._proof_fields(attempt, evidence_id),
            },
            NOW, reason="Provider export corrected the amount",
        )
        settled = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-recon-corr-amt", attempt["attempt_id"],
            "2026-01-01T01:00:00Z",
        )
        self.assertEqual(settled["status"], "matched", settled)
        reservation = self.store.get_allowance_reservation(
            "allowance:synthetic-shared-001", "op-recon-1"
        )
        self.assertEqual(reservation["confirmed_amount"], 1)
        # Correction predates settlement: later evaluation stays matched.
        again = self.store.evaluate_reconciliation(
            attempt["attempt_id"], "2026-01-01T01:00:00Z"
        )
        self.assertEqual(again["status"], "matched", again)

    def test_second_correction_preserves_first_amount(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted, skip_kinds=("billing_line",))
        self._record_billing_amount(attempt, amount=3, command_id="cmd-ev-billing-amt-chain")
        evidence_id = self._billing_evidence_id(attempt)
        self._preload_corrected_billing_amount_1(attempt)
        self.store.record_reconciliation_correction(
            self.actor("os:olga"), "cmd-corr-chain-1",
            {
                "attempt_id": attempt["attempt_id"],
                "evidence_id": evidence_id,
                "expected_version": 1,
                "source": "provider_billing",
                "amount": 1,
                **self._proof_fields(attempt, evidence_id),
            },
            NOW, reason="Provider export corrected the amount",
        )
        # Second correction touches only reported_at (same value);
        # the amount correction from v2 must survive into v3.
        second = self.store.record_reconciliation_correction(
            self.actor("os:olga"), "cmd-corr-chain-2",
            {
                "attempt_id": attempt["attempt_id"],
                "evidence_id": evidence_id,
                "expected_version": 2,
                "source": "provider_billing",
                "reported_at": REPORTED,
                **self._proof_fields(attempt, evidence_id),
            },
            NOW, reason="Provider export re-attested timing",
        )
        self.assertEqual(second["version"], 3)
        self.assertEqual(second["amount"], 1)
        # Third correction must not collide on correction_id sequence.
        third = self.store.record_reconciliation_correction(
            self.actor("os:olga"), "cmd-corr-chain-3",
            {
                "attempt_id": attempt["attempt_id"],
                "evidence_id": evidence_id,
                "expected_version": 3,
                "source": "provider_billing",
                "currency": "USD",
                **self._proof_fields(attempt, evidence_id),
            },
            NOW, reason="Provider export re-attested currency",
        )
        self.assertEqual(third["version"], 4)
        self.assertEqual(third["amount"], 1)
        self.assertNotEqual(third["correction_id"], second["correction_id"])
        settled = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-recon-corr-chain", attempt["attempt_id"],
            "2026-01-01T01:00:00Z",
        )
        self.assertEqual(settled["status"], "matched", settled)
        reservation = self.store.get_allowance_reservation(
            "allowance:synthetic-shared-001", "op-recon-1"
        )
        self.assertEqual(reservation["confirmed_amount"], 1)

    def test_correction_survives_restart(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted, skip_kinds=("billing_line",))
        recorded = self._record_billing_no_time(attempt)
        self._correct(attempt, recorded["evidence_id"], "cmd-corr-6")
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        matched = reopened.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertEqual(matched["status"], "matched", matched)
