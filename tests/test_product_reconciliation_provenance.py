"""P12-AC08: independent provenance for every reconciliation record.

Offline, synthetic only. For each of the seven kinds the recorded
evidence must carry the authoritative attesting source, the
protected attempt attribution, and digest/identity/scope/timing
fields that join to independently held internal rows. Varying any
of those fails closed (record-time denial or durable unresolved
hold) before settlement.
"""

import copy
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.freshness import to_epoch
from factorist.store import AdmissionDenied, Forbidden, NotFound, RequestStore
from test_product_verification import NOW
from test_product_reconciliation import REPORTED, STARTED, ENDED, WINDOW, BillingReconciliationTest

EXPECTED_SOURCES = {
    "allocist_decision": "allocist",
    "admission": "factorist_admission",
    "external_launch": "external_launch",
    "receipt_report": "delegist_receipt",
    "artifact_verdict": "independent_verification",
    "contextist_record": "contextist",
    "billing_line": "provider_billing",
}

KINDS = tuple(EXPECTED_SOURCES)


class ReconciliationProvenanceTest(BillingReconciliationTest):
    def _records(self, attempt, admission, billing_amount=3, reported_at=REPORTED, artifact_digest=None):
        admission_row = self.store._conn.execute(
            "SELECT e.decision_digest AS decision_digest FROM admissions a"
            " JOIN evaluations e ON e.evaluation_id = a.evaluation_id"
            " WHERE a.admission_id = ?",
            (admission["admission_id"],),
        ).fetchone()
        link = self.store._conn.execute(
            "SELECT head_revision FROM context_links WHERE request_id = 'R1'"
        ).fetchone()
        return [
            {"kind": "allocist_decision", "record_id": "decision:synthetic-001", "digest": admission_row["decision_digest"], "source": "allocist"},
            {"kind": "admission", "record_id": admission["admission_id"], "source": "factorist_admission"},
            {"kind": "external_launch", "record_id": "launch:synthetic-001", "selector": "demo/m", "account": "acct", "started_at": STARTED, "ended_at": ENDED, "source": "external_launch"},
            {"kind": "receipt_report", "record_id": "receipt:synthetic-001", "digest": attempt["report_digest"], "launch_id": "launch:synthetic-001", "status": "completed", "source": "delegist_receipt"},
            {"kind": "artifact_verdict", "record_id": "verdict:synthetic-001", "artifact_digest": artifact_digest or attempt["tree_digest_after"], "source": "independent_verification"},
            {"kind": "contextist_record", "record_id": "contextist:synthetic-001", "revision": (str(link["head_revision"]) if link and link["head_revision"] else "ctx-syn-7"), "source": "contextist"},
            {"kind": "billing_line", "record_id": "billing:synthetic-001", "account": "acct", "model": "m", "amount": billing_amount, "currency": "USD", "unit": "request", "status": "measured", "usage_scope": "whole_attempt", "window_start": WINDOW["start"], "window_end": WINDOW["end"], "reported_at": reported_at, "source": "provider_billing"},
        ]

    def _record_records(self, attempt, records, suffix, claimed=True):
        actor = self.actor("os:olga")
        for record in records:
            if record["kind"] in ("external_launch", "billing_line"):
                self.preload_external_fact(record, attempt["attempt_id"])
        out = []
        for i, record in enumerate(records):
            payload = {"attempt_id": attempt["attempt_id"]}
            if claimed:
                payload["claimed_attempt_id"] = attempt["attempt_id"]
            payload.update(copy.deepcopy(record))
            out.append(self.store.record_reconciliation_evidence(
                actor, f"cmd-ac08-{suffix}-{i}-{record['kind']}", payload, NOW,
            ))
        return out

    def _reservation(self):
        return self.store.get_allowance_reservation("allowance:synthetic-shared-001", "op-recon-1")

    def _assert_outstanding(self):
        self.assertEqual(self._reservation()["state"], "outstanding")

    def test_authoritative_source_contract_and_valid_join_settles_once(self):
        self.assertEqual(RequestStore._EVIDENCE_SOURCES, EXPECTED_SOURCES)
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_records(attempt, self._records(attempt, admitted), "valid")
        rows = {r["kind"]: r for r in self.store.list_reconciliation_evidence(attempt["attempt_id"])}
        self.assertEqual(set(rows), set(KINDS))
        for kind in KINDS:
            self.assertEqual(rows[kind]["source"], EXPECTED_SOURCES[kind], kind)
            self.assertEqual(rows[kind]["claimed_attempt_id"], attempt["attempt_id"], kind)
            self.assertEqual(rows[kind]["created_by"], "olga", kind)
            self.assertTrue(rows[kind]["record_id"], kind)
        result = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-ac08-recon-valid", attempt["attempt_id"], NOW)
        self.assertEqual(result["status"], "matched", result)
        self.assertEqual(self._reservation()["confirmed_amount"], 3)
        replay = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-ac08-recon-valid-2", attempt["attempt_id"], NOW)
        self.assertEqual(replay["status"], "matched")
        self.assertTrue(replay.get("already_settled"))
        balances = self.store.allowance_balances(
            "allowance:synthetic-shared-001", self._reservation()["window_key"])
        self.assertEqual(balances["confirmed"], 3)
        self.assertEqual(balances["outstanding"], 0)

    def test_missing_source_every_kind_fails_closed(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        records = self._records(attempt, admitted)
        for record in records:
            record.pop("source")
        self._record_records(attempt, records, "nosource")
        evaluation = self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertEqual(evaluation["status"], "unresolved")
        for kind in KINDS:
            self.assertIn(f"missing_source:{kind}", evaluation["reasons"], kind)
        result = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-ac08-recon-nosource", attempt["attempt_id"], NOW)
        self.assertEqual(result["status"], "unresolved")
        self.assertTrue(result["block_work"])
        self._assert_outstanding()

    def test_wrong_source_every_kind_fails_closed(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        records = self._records(attempt, admitted)
        for record in records:
            record["source"] = "caller_synthetic"
        self._record_records(attempt, records, "wrongsorce")
        evaluation = self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertEqual(evaluation["status"], "unresolved")
        for kind in KINDS:
            self.assertIn(f"evidence_source_mismatch:{kind}", evaluation["reasons"], kind)
        result = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-ac08-recon-wrongsource", attempt["attempt_id"], NOW)
        self.assertEqual(result["status"], "unresolved")
        self._assert_outstanding()

    def test_missing_attribution_every_kind_fails_closed(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_records(attempt, self._records(attempt, admitted), "noattr", claimed=False)
        evaluation = self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertEqual(evaluation["status"], "unresolved")
        for kind in KINDS:
            self.assertIn(f"missing_attribution:{kind}", evaluation["reasons"], kind)
        self._assert_outstanding()

    def test_digest_variations_fail_closed(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        records = self._records(attempt, admitted, artifact_digest="sha256:synthetic-wrong")
        for record in records:
            if record["kind"] in ("allocist_decision", "receipt_report"):
                record["digest"] = "sha256:synthetic-wrong"
        self._record_records(attempt, records, "digest")
        evaluation = self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertEqual(evaluation["status"], "unresolved")
        for reason in ("decision_digest_mismatch", "receipt_digest_mismatch", "verdict_artifact_mismatch"):
            self.assertIn(reason, evaluation["reasons"], reason)
        result = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-ac08-recon-digest", attempt["attempt_id"], NOW)
        self.assertEqual(result["status"], "unresolved")
        self._assert_outstanding()

    def test_identity_and_scope_variations_fail_closed(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        records = self._records(attempt, admitted)
        for record in records:
            if record["kind"] == "admission":
                record["record_id"] = "adm-wrong"
            elif record["kind"] == "external_launch":
                record["selector"] = "demo/other"
                record["account"] = "other-acct"
            elif record["kind"] == "receipt_report":
                record["launch_id"] = "launch:synthetic-wrong"
                record["status"] = "failed"
            elif record["kind"] == "contextist_record":
                record["revision"] = "ctx-wrong"
            elif record["kind"] == "billing_line":
                record["account"] = "other-acct"
                record["model"] = "other-model"
                record["usage_scope"] = "partial"
                record["unit"] = "token"
        self._record_records(attempt, records, "identity")
        evaluation = self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertEqual(evaluation["status"], "unresolved")
        for reason in (
            "admission_reference_mismatch",
            "launch_selector_mismatch",
            "launch_account_mismatch",
            "receipt_launch_mismatch",
            "receipt_not_completed",
            "contextist_revision_mismatch",
            "billing_account_mismatch",
            "billing_model_mismatch",
            "counter_scope_incompatible",
            "unit_incompatible",
        ):
            self.assertIn(reason, evaluation["reasons"], reason)
        self._assert_outstanding()

    def test_duplicate_every_kind_unresolved(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_records(attempt, self._records(attempt, admitted), "dup1")
        seconds = self._records(attempt, admitted)
        for record in seconds:
            record["record_id"] = record["record_id"] + "-dup"
        self._record_records(attempt, seconds, "dup2")
        evaluation = self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertEqual(evaluation["status"], "unresolved")
        for kind in KINDS:
            self.assertIn(f"duplicate_record:{kind}", evaluation["reasons"], kind)
        self._assert_outstanding()

    def test_missing_every_kind_without_records(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        evaluation = self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertEqual(evaluation["status"], "unresolved")
        self.assertTrue(evaluation["block_work"])
        for kind in KINDS:
            self.assertIn(f"missing_record:{kind}", evaluation["reasons"], kind)
        self._assert_outstanding()

    def test_cross_attempt_orphan_and_claimed_denied_at_record(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        records = self._record_records(attempt, self._records(attempt, admitted), "crossbase")
        actor = self.actor("os:olga")
        other_attempt_id = self._w1_attempt["attempt_id"]
        # Stored record ids cannot be reused for another attempt.
        for record in records:
            with self.assertRaises(AdmissionDenied) as ctx:
                self.store.record_reconciliation_evidence(
                    actor, f"cmd-ac08-cross-{record['kind']}",
                    {"attempt_id": other_attempt_id, "claimed_attempt_id": other_attempt_id,
                     "kind": record["kind"], "record_id": record["record_id"], "source": EXPECTED_SOURCES[record["kind"]]},
                    NOW,
                )
            self.assertEqual(ctx.exception.fields["reason"], "cross_attempt_reuse", record["kind"])
        # Claimed mismatch denied for fresh records of every kind.
        for kind in KINDS:
            with self.assertRaises(AdmissionDenied) as ctx:
                self.store.record_reconciliation_evidence(
                    actor, f"cmd-ac08-claim-{kind}",
                    {"attempt_id": attempt["attempt_id"], "claimed_attempt_id": "attempt-999",
                     "kind": kind, "record_id": f"orphan:{kind}", "source": EXPECTED_SOURCES[kind]},
                    NOW,
                )
            self.assertEqual(ctx.exception.fields["reason"], "cross_attempt_reuse", kind)
        # Orphan attempt does not exist.
        with self.assertRaises(NotFound):
            self.store.record_reconciliation_evidence(
                actor, "cmd-ac08-orphan",
                {"attempt_id": "attempt-nonexistent-999", "claimed_attempt_id": "attempt-nonexistent-999",
                 "kind": "billing_line", "record_id": "billing:orphan", "source": "provider_billing"},
                NOW,
            )

    def test_actor_scope_and_raw_forbidden_every_kind(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        # Carol lacks record_observation.
        with self.assertRaises(Forbidden):
            self.store.record_reconciliation_evidence(
                self.actor("os:carol"), "cmd-ac08-noscope",
                {"attempt_id": attempt["attempt_id"], "claimed_attempt_id": attempt["attempt_id"],
                 "kind": "billing_line", "record_id": "billing:noscope", "source": "provider_billing"},
                NOW,
            )
        for kind in KINDS:
            with self.assertRaises(AdmissionDenied) as ctx:
                self.store.record_reconciliation_evidence(
                    self.actor("os:olga"), f"cmd-ac08-raw-{kind}",
                    {"attempt_id": attempt["attempt_id"], "claimed_attempt_id": attempt["attempt_id"],
                     "kind": kind, "record_id": f"raw:{kind}", "raw": "secret-body"},
                    NOW,
                )
            self.assertEqual(ctx.exception.fields["reason"], "evidence_raw_forbidden", kind)

    def test_timing_interval_and_window_boundaries(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        records = self._records(attempt, admitted)
        for record in records:
            if record["kind"] == "external_launch":
                record["started_at"], record["ended_at"] = ENDED, STARTED
            elif record["kind"] == "billing_line":
                record["window_start"], record["window_end"] = WINDOW["end"], WINDOW["start"]
                # Also drop reported_at: timing unknown joins the reasons.
                record.pop("reported_at")
        self._record_records(attempt, records, "timing")
        evaluation = self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertEqual(evaluation["status"], "unresolved")
        self.assertIn("launch_interval_invalid", evaluation["reasons"])
        self.assertIn("billing_window_malformed", evaluation["reasons"])
        self.assertIn("billing_timing_unknown", evaluation["reasons"])
        self._assert_outstanding()

    def test_reported_at_evaluated_boundary_matches(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_records(
            attempt, self._records(attempt, admitted, reported_at=int(to_epoch(NOW))), "boundary")
        result = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-ac08-recon-boundary", attempt["attempt_id"], NOW)
        self.assertEqual(result["status"], "matched", result)

    def test_legacy_migration_without_source_fails_closed(self):
        import sqlite3

        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_records(attempt, self._records(attempt, admitted), "legacy")
        self.store.close()
        raw = sqlite3.connect(self.db)
        raw.execute("ALTER TABLE reconciliation_evidence DROP COLUMN source")
        raw.commit()
        raw.close()
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        self.store = reopened
        cols = {row[1] for row in reopened._conn.execute("PRAGMA table_info(reconciliation_evidence)")}
        self.assertIn("source", cols)
        rows = reopened.list_reconciliation_evidence(attempt["attempt_id"])
        self.assertEqual(len(rows), 7)
        self.assertTrue(all(r["source"] is None for r in rows))
        evaluation = reopened.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertEqual(evaluation["status"], "unresolved")
        for kind in KINDS:
            self.assertIn(f"missing_source:{kind}", evaluation["reasons"], kind)
        self._assert_outstanding()

    def test_restart_replay_and_collection_while_unverified(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted, do_verify=False)
        # Collection preserved while unverified/held.
        self._record_records(attempt, self._records(attempt, admitted), "held")
        held = self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertEqual(held["status"], "unresolved")
        self.assertIn("verdict_unbacked", held["reasons"])
        self.assertEqual(len(self.store.list_reconciliation_evidence(attempt["attempt_id"])), 7)
        verification = self.verify(attempt["attempt_id"])
        self.assertEqual(verification["result"], "passed")

        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.evaluate_reconciliation(attempt["attempt_id"], NOW)["status"], "matched")
        self.store = reopened
        result = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-ac08-recon-restart", attempt["attempt_id"], NOW)
        self.assertEqual(result["status"], "matched", result)

        reopened2 = RequestStore(self.db)
        self.addCleanup(reopened2.close)
        self.assertEqual(reopened2.latest_reconciliation_result(attempt["attempt_id"])["status"], "matched")
        self.store = reopened2
        replay = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-ac08-recon-restart-2", attempt["attempt_id"], NOW)
        self.assertEqual(replay["status"], "matched")
        self.assertTrue(replay.get("already_settled"))
        balances = self.store.allowance_balances(
            "allowance:synthetic-shared-001", self._reservation()["window_key"])
        self.assertEqual(balances["confirmed"], 3)


if __name__ == "__main__":
    unittest.main()
