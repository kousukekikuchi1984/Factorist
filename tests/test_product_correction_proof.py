"""P12-AC09: independent proof for append-only evidence corrections.

Offline, synthetic only. A correction may only fix a record when
it references an independently registered observation source
(source_id + current revision + digest), is bound to the original
evidence row digest, the attempt, the actor authority, an audited
reason, and the expected chain version. Arbitrary source text
never makes a join matched or settles a reservation.
"""

import hashlib
import sqlite3
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.store import AdmissionDenied, ChangedPayload, NotFound, StaleVersion
from test_product_verification import NOW
from test_product_reconciliation_corrections import PROOF_DIGEST, PROOF_SOURCE_ID, _original_digest, ReconciliationCorrectionTest


class CorrectionProofTest(ReconciliationCorrectionTest):
    def _billing_no_time_setup(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted, skip_kinds=("billing_line",))
        recorded = self._record_billing_no_time(attempt)
        return admitted, attempt, recorded["evidence_id"]

    def _assert_outstanding(self):
        reservation = self.store.get_allowance_reservation(
            "allowance:synthetic-shared-001", "op-recon-1")
        self.assertEqual(reservation["state"], "outstanding")

    def test_arbitrary_source_text_never_matches_or_settles(self):
        _admitted, attempt, evidence_id = self._billing_no_time_setup()
        unresolved = self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertIn("billing_timing_unknown", unresolved["reasons"])

        bad_digest = hashlib.sha256(b"arbitrary").hexdigest()
        attempts = [
            ("unregistered", {"registered_source": "arbitrary-text", "registered_source_digest": bad_digest}),
            ("wrong-digest", {"registered_source_digest": "0" * 64}),
            ("wrong-revision", {"registered_source_revision": 2}),
        ]
        for name, overrides in attempts:
            with self.subTest(case=name):
                with self.assertRaises(AdmissionDenied) as ctx:
                    self._correct(attempt, evidence_id, f"cmd-ac09-bad-{name}", **overrides)
                self.assertEqual(ctx.exception.fields["reason"], "correction_proof_invalid")

        # A registered but non-observation authority source also fails.
        self.store.register_source(
            self.actor("os:carol"), "cmd-ac09-register-spec-source",
            {
                "source_id": "spec-source",
                "product_id": "factorist",
                "scope_type": "product",
                "locator": "synthetic://spec-source",
                "digest": hashlib.sha256(b"ac09-spec").hexdigest(),
                "authority_class": "specification",
                "custodian": "spec-office",
            },
            NOW,
        )
        with self.assertRaises(AdmissionDenied) as ctx:
            self._correct(
                attempt, evidence_id, "cmd-ac09-bad-spec",
                registered_source="spec-source",
                registered_source_digest=hashlib.sha256(b"ac09-spec").hexdigest(),
            )
        self.assertEqual(ctx.exception.fields["reason"], "correction_proof_invalid")

        self.assertEqual(self.store.list_reconciliation_corrections(attempt["attempt_id"]), [])
        evaluation = self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertEqual(evaluation["status"], "unresolved")
        self.assertIn("billing_timing_unknown", evaluation["reasons"])
        result = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-ac09-recon-arbitrary", attempt["attempt_id"], NOW)
        self.assertEqual(result["status"], "unresolved")
        self._assert_outstanding()

    def test_registered_proof_binds_correction_and_settles_once(self):
        _admitted, attempt, evidence_id = self._billing_no_time_setup()
        before_calls = self.fake.calls
        correction = self._correct(attempt, evidence_id, "cmd-ac09-good-1")
        self.assertEqual(correction["version"], 2)
        self.assertFalse(correction["replayed"])
        self.assertEqual(correction["registered_source"], PROOF_SOURCE_ID)
        self.assertEqual(correction["registered_source_revision"], 1)
        self.assertEqual(correction["registered_source_digest"], PROOF_DIGEST)
        self.assertEqual(correction["evidence_source"], "provider_billing")
        self.assertEqual(
            correction["original_digest"],
            _original_digest(self.store, attempt, evidence_id),
        )
        self.assertEqual(correction["reason"], "Independent provider export supplied reported_at")
        self.assertEqual(correction["created_by"], "olga")
        # Immutable original preserved.
        originals = self.store.list_reconciliation_evidence(attempt["attempt_id"])
        billing = [r for r in originals if r["kind"] == "billing_line"][0]
        self.assertIsNone(billing["reported_at"])
        self.assertEqual(self.fake.calls, before_calls)

        matched = self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertEqual(matched["status"], "matched", matched)
        settled = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-ac09-recon-good", attempt["attempt_id"], NOW)
        self.assertEqual(settled["status"], "matched", settled)
        reservation = self.store.get_allowance_reservation(
            "allowance:synthetic-shared-001", "op-recon-1")
        self.assertEqual(reservation["confirmed_amount"], 3)
        # Correction/reconciliation launched nothing and granted no acceptance.
        self.assertEqual(self.fake.calls, before_calls)
        acceptances = self.store._conn.execute(
            "SELECT COUNT(*) FROM acceptances WHERE attempt_id = ?", (attempt["attempt_id"],)
        ).fetchone()[0]
        self.assertEqual(acceptances, 0)
        # Identical replay: same correction, no duplicate, no double charge.
        replayed = self._correct(attempt, evidence_id, "cmd-ac09-good-1")
        self.assertTrue(replayed["replayed"])
        self.assertEqual(replayed["correction_id"], correction["correction_id"])
        self.assertEqual(len(self.store.list_reconciliation_corrections(attempt["attempt_id"])), 1)
        balances = self.store.allowance_balances(
            "allowance:synthetic-shared-001", reservation["window_key"])
        self.assertEqual(balances["confirmed"], 3)

    def test_wrong_original_digest_denied(self):
        _admitted, attempt, evidence_id = self._billing_no_time_setup()
        with self.assertRaises(AdmissionDenied) as ctx:
            self._correct(attempt, evidence_id, "cmd-ac09-bad-digest", original_digest="0" * 64)
        self.assertEqual(ctx.exception.fields["reason"], "correction_original_digest_mismatch")
        self.assertEqual(self.store.list_reconciliation_corrections(attempt["attempt_id"]), [])
        evaluation = self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertIn("billing_timing_unknown", evaluation["reasons"])
        self._assert_outstanding()

    def test_competing_corrections_same_version_single_winner(self):
        _admitted, attempt, evidence_id = self._billing_no_time_setup()
        winner = self._correct(attempt, evidence_id, "cmd-ac09-compete-a", amount=1)
        self.assertEqual(winner["version"], 2)
        with self.assertRaises(StaleVersion):
            self._correct(attempt, evidence_id, "cmd-ac09-compete-b", amount=2)
        self.assertEqual(len(self.store.list_reconciliation_corrections(attempt["attempt_id"])), 1)
        settled = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-ac09-recon-compete", attempt["attempt_id"], NOW)
        self.assertEqual(settled["status"], "matched", settled)
        reservation = self.store.get_allowance_reservation(
            "allowance:synthetic-shared-001", "op-recon-1")
        self.assertEqual(reservation["confirmed_amount"], 1)

    def test_conflicting_command_replay_denied(self):
        _admitted, attempt, evidence_id = self._billing_no_time_setup()
        self._correct(attempt, evidence_id, "cmd-ac09-replay-x")
        with self.assertRaises(ChangedPayload):
            self._correct(attempt, evidence_id, "cmd-ac09-replay-x", amount=9)
        self.assertEqual(len(self.store.list_reconciliation_corrections(attempt["attempt_id"])), 1)
        self._assert_outstanding()

    def test_forged_attempt_scope_denied(self):
        _admitted, attempt, evidence_id = self._billing_no_time_setup()
        forged = {"attempt_id": self._w1_attempt["attempt_id"]}
        with self.assertRaises(NotFound):
            self._correct(forged, evidence_id, "cmd-ac09-forged-scope")
        self.assertEqual(self.store.list_reconciliation_corrections(attempt["attempt_id"]), [])

    def test_legacy_correction_without_proof_fails_closed_at_evaluation(self):
        _admitted, attempt, evidence_id = self._billing_no_time_setup()
        original = next(
            r for r in self.store.list_reconciliation_evidence(attempt["attempt_id"])
            if r["evidence_id"] == evidence_id
        )
        row = dict(original)
        row.update({
            "correction_id": "cr-900",
            "version": 2,
            "source": "provider_billing",
            "registered_source": None,
            "registered_source_revision": None,
            "registered_source_digest": None,
            "evidence_source": None,
            "original_digest": None,
            "command_id": "cmd-ac09-legacy",
            "reason": "legacy correction",
            "reported_at": 1767225550,
            "created_by": "olga",
            "grant_id": "grant-olga",
            "created_at": NOW,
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
            tuple(row[c] for c in columns),
        )
        raw.commit()
        raw.close()
        evaluation = self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertEqual(evaluation["status"], "unresolved")
        self.assertIn("correction_proof_invalid:billing_line", evaluation["reasons"])
        self._assert_outstanding()

    def test_superseded_source_revision_pinned_current_required_for_new(self):
        _admitted, attempt, evidence_id = self._billing_no_time_setup()
        self._correct(attempt, evidence_id, "cmd-ac09-pin-v1")
        digest_v2 = hashlib.sha256(b"ac09-provider-billing-export-v2").hexdigest()
        self.store.register_source(
            self.actor("os:carol"), "cmd-ac09-register-proof-source-v2",
            {
                "source_id": PROOF_SOURCE_ID,
                "product_id": "factorist",
                "scope_type": "product",
                "locator": "synthetic://provider-billing-export/2026-02",
                "digest": digest_v2,
                "authority_class": "observation",
                "custodian": "provider-export-office",
                "supersedes_revision": 1,
            },
            NOW,
        )
        # Pinned rev1 proof still re-verifies at evaluation.
        self.assertEqual(
            self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)["status"], "matched")
        # New correction must use the current revision.
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.record_reconciliation_correction(
                self.actor("os:olga"), "cmd-ac09-stale-rev",
                {
                    "attempt_id": attempt["attempt_id"],
                    "evidence_id": evidence_id,
                    "expected_version": 2,
                    "source": "provider_billing",
                    "currency": "USD",
                    **self._proof_fields(attempt, evidence_id),
                },
                NOW, reason="re-attest currency with stale revision",
            )
        self.assertEqual(ctx.exception.fields["reason"], "correction_proof_invalid")
        healed = self.store.record_reconciliation_correction(
            self.actor("os:olga"), "cmd-ac09-current-rev",
            {
                "attempt_id": attempt["attempt_id"],
                "evidence_id": evidence_id,
                "expected_version": 2,
                "source": "provider_billing",
                "currency": "USD",
                "registered_source": PROOF_SOURCE_ID,
                "registered_source_revision": 2,
                "registered_source_digest": digest_v2,
                "original_digest": _original_digest(self.store, attempt, evidence_id),
            },
            NOW, reason="re-attest currency with current revision",
        )
        self.assertEqual(healed["version"], 3)
        self.assertEqual(
            self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)["status"], "matched")

    def test_settled_discrepancy_holds_without_second_charge(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted)
        settled = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-ac09-recon-settle-first", attempt["attempt_id"], NOW)
        self.assertEqual(settled["status"], "matched", settled)
        before_calls = self.fake.calls
        evidence_id = self._billing_evidence_id(attempt)
        self._correct(attempt, evidence_id, "cmd-ac09-post-settle", expected_version=1, amount=9)
        evaluation = self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertEqual(evaluation["status"], "unresolved")
        self.assertIn("settled_correction_pending_disposition", evaluation["reasons"])
        self.assertNotIn("correction_proof_invalid:billing_line", evaluation["reasons"])
        reservation = self.store.get_allowance_reservation(
            "allowance:synthetic-shared-001", "op-recon-1")
        self.assertEqual(reservation["state"], "settled")
        self.assertEqual(reservation["confirmed_amount"], 3)
        balances = self.store.allowance_balances(
            "allowance:synthetic-shared-001", reservation["window_key"])
        self.assertEqual(balances["confirmed"], 3)
        self.assertEqual(self.fake.calls, before_calls)


if __name__ == "__main__":
    unittest.main()


class CorrectionProofTokenLeakTest(ReconciliationCorrectionTest):
    def test_multi_correction_chain_does_not_leak_attesting_id_into_token(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted, skip_kinds=("billing_line",))
        actor = self.actor("os:olga")
        recorded = self.store.record_reconciliation_evidence(
            actor, "cmd-ac09-notoken-billing",
            {
                "attempt_id": attempt["attempt_id"],
                "claimed_attempt_id": attempt["attempt_id"],
                "kind": "billing_line",
                "record_id": "billing:correction-notoken",
                "account": "acct", "model": "m", "amount": 3, "currency": "USD",
                "unit": "request", "status": "measured", "usage_scope": "whole_attempt",
                "window_start": 1767220000, "window_end": 1767230000,
                # no evidence source token at all
            },
            NOW,
        )
        evidence_id = recorded["evidence_id"]
        # v2: proven correction, no token override.
        self._correct(attempt, evidence_id, "cmd-ac09-notoken-v2", source=None)
        evaluation = self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertEqual(evaluation["status"], "unresolved")
        self.assertIn("missing_source:billing_line", evaluation["reasons"])
        self.assertNotIn("correction_proof_invalid:billing_line", evaluation["reasons"])
        # v3: proven correction, still no token override; attesting
        # id must not leak into the effective evidence token.
        second = self._correct(
            attempt, evidence_id, "cmd-ac09-notoken-v3",
            expected_version=2, source=None, currency="USD",
        )
        self.assertIsNone(second["evidence_source"])
        evaluation = self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertEqual(evaluation["status"], "unresolved")
        self.assertIn("missing_source:billing_line", evaluation["reasons"])

    def test_raw_insert_wrong_original_digest_invalid_at_evaluation(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted, skip_kinds=("billing_line",))
        recorded = self._record_billing_no_time(attempt)
        evidence_id = recorded["evidence_id"]
        original = next(
            r for r in self.store.list_reconciliation_evidence(attempt["attempt_id"])
            if r["evidence_id"] == evidence_id
        )
        row = dict(original)
        row.update({
            "correction_id": "cr-901",
            "version": 2,
            "source": PROOF_SOURCE_ID,
            "registered_source": PROOF_SOURCE_ID,
            "registered_source_revision": 1,
            "registered_source_digest": PROOF_DIGEST,
            "evidence_source": "provider_billing",
            "original_digest": "0" * 64,
            "command_id": "cmd-ac09-rawdigest",
            "reason": "raw inserted",
            "reported_at": 1767225550,
            "created_by": "olga",
            "grant_id": "grant-olga",
            "created_at": NOW,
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
            tuple(row[c] for c in columns),
        )
        raw.commit()
        raw.close()
        evaluation = self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertEqual(evaluation["status"], "unresolved")
        self.assertIn("correction_proof_invalid:billing_line", evaluation["reasons"])
        reservation = self.store.get_allowance_reservation(
            "allowance:synthetic-shared-001", "op-recon-1")
        self.assertEqual(reservation["state"], "outstanding")
