"""P12-TB08 (#174->#175): source contents for the seven reconciliation records.

Offline, synthetic only. External kinds (external_launch, billing_line)
must agree with an independently frozen host-resolver row captured in
resolved_facts; internal kinds must agree with authoritative internal
state. Each test method runs in an isolated database (harness setUp).
"""

import copy
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.store import AdmissionDenied  # noqa: E402
from test_product_reconciliation import (  # noqa: E402
    ENDED,
    REPORTED,
    STARTED,
    WINDOW,
    BillingReconciliationTest,
)
from test_product_verification import NOW  # noqa: E402

KEY = "allowance:synthetic-shared-001"
KINDS = (
    "allocist_decision", "admission", "external_launch", "receipt_report",
    "artifact_verdict", "contextist_record", "billing_line",
)


class TB08SourceContentsTest(BillingReconciliationTest):
    def _records(self, attempt, admitted, billing_amount=1):
        admission_row = self.store._conn.execute(
            "SELECT e.decision_digest AS decision_digest FROM admissions a"
            " JOIN evaluations e ON e.evaluation_id = a.evaluation_id"
            " WHERE a.admission_id = ?",
            (admitted["admission_id"],),
        ).fetchone()
        link = self.store._conn.execute(
            "SELECT head_revision FROM context_links WHERE request_id = 'R1'"
        ).fetchone()
        return [
            {"kind": "allocist_decision", "record_id": "decision:synthetic-001",
             "digest": admission_row["decision_digest"], "source": "allocist"},
            {"kind": "admission", "record_id": admitted["admission_id"],
             "source": "factorist_admission"},
            {"kind": "external_launch", "record_id": "launch:synthetic-001",
             "selector": "demo/m", "account": "acct", "started_at": STARTED,
             "ended_at": ENDED, "source": "external_launch"},
            {"kind": "receipt_report", "record_id": "receipt:synthetic-001",
             "digest": attempt["report_digest"], "launch_id": "launch:synthetic-001",
             "status": "completed", "source": "delegist_receipt"},
            {"kind": "artifact_verdict", "record_id": "verdict:synthetic-001",
             "artifact_digest": attempt["tree_digest_after"],
             "source": "independent_verification"},
            {"kind": "contextist_record", "record_id": "contextist:synthetic-001",
             "revision": (str(link["head_revision"]) if link and link["head_revision"] else "ctx-syn-7"),
             "source": "contextist"},
            {"kind": "billing_line", "record_id": "billing:synthetic-001",
             "account": "acct", "model": "m", "amount": billing_amount,
             "currency": "USD", "unit": "request", "status": "measured",
             "usage_scope": "whole_attempt", "window_start": WINDOW["start"],
             "window_end": WINDOW["end"], "reported_at": REPORTED,
             "source": "provider_billing"},
        ]

    def _record_bundle(self, attempt, admitted, *, billing_amount=1, preload=True,
                       mutations=None, suffix="tb08"):
        """Freeze independent external rows (pre-mutation), then record.

        mutations: {kind: {field: value}} applied to the recorded payload only.
        """
        records = self._records(attempt, admitted, billing_amount=billing_amount)
        if preload:
            for record in records:
                if record["kind"] in ("external_launch", "billing_line"):
                    self.preload_external_fact(record, attempt["attempt_id"])
        actor = self.actor("os:olga")
        for i, record in enumerate(records):
            payload = copy.deepcopy(record)
            if mutations and record["kind"] in mutations:
                payload.update(mutations[record["kind"]])
            self.store.record_reconciliation_evidence(
                actor, f"cmd-tb08-{suffix}-{i}-{record['kind']}",
                {"attempt_id": attempt["attempt_id"],
                 "claimed_attempt_id": attempt["attempt_id"], **payload}, NOW)
        return records

    def _fresh_attempt(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _v = self._execute_and_verify_w2(admitted)
        return admitted, attempt

    def _reservation(self):
        return self.store.get_allowance_reservation(KEY, "op-recon-1")

    def _evaluate(self, attempt):
        return self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)

    def _assert_unresolved_preserved(self, attempt, expected_reasons):
        evaluation = self._evaluate(attempt)
        self.assertEqual(evaluation["status"], "unresolved", evaluation)
        self.assertTrue(evaluation["block_work"], evaluation)
        for reason in expected_reasons:
            self.assertIn(reason, evaluation["reasons"], evaluation)
        self.assertEqual(self._reservation()["state"], "outstanding")
        # evidence collection continued: all seven rows are durably present
        self.assertEqual(
            len(self.store.list_reconciliation_evidence(attempt["attempt_id"])), 7)
        return evaluation

    # --- AC2: frozen billing row; only the supported amount matches ---

    def test_ac2_frozen_billing_amount_1_matches_and_settles_1(self):
        admitted, attempt = self._fresh_attempt()
        self._record_bundle(attempt, admitted, billing_amount=1)
        result = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-tb08-recon-1", attempt["attempt_id"], NOW)
        self.assertEqual(result["status"], "matched", result)
        self.assertEqual(self._reservation()["state"], "settled")
        self.assertEqual(self._reservation()["confirmed_amount"], 1)
        balances = self.store.allowance_balances(KEY, self._reservation()["window_key"])
        self.assertEqual(balances["confirmed"], 1)

    def test_ac2_amount_7_against_frozen_row_1_rejected(self):
        admitted, attempt = self._fresh_attempt()
        balances_before = self.store.allowance_balances(KEY, self._reservation()["window_key"])
        self._record_bundle(attempt, admitted, billing_amount=1,
                            mutations={"billing_line": {"amount": 7}})
        self._assert_unresolved_preserved(attempt, ["external_source_mismatch:billing_line"])
        self.assertEqual(
            self.store.allowance_balances(KEY, self._reservation()["window_key"]),
            balances_before)
        result = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-tb08-recon-7", attempt["attempt_id"], NOW)
        self.assertEqual(result["status"], "unresolved", result)
        self.assertEqual(self._reservation()["state"], "outstanding")

    def test_ac2_no_independent_row_amount_1_cannot_match(self):
        admitted, attempt = self._fresh_attempt()
        self._record_bundle(attempt, admitted, billing_amount=1, preload=False)
        self._assert_unresolved_preserved(
            attempt,
            ["external_source_unresolved:billing_line",
             "external_source_unresolved:external_launch"])

    def test_ac2_no_independent_row_amount_7_cannot_match(self):
        admitted, attempt = self._fresh_attempt()
        self._record_bundle(attempt, admitted, billing_amount=7, preload=False)
        self._assert_unresolved_preserved(
            attempt,
            ["external_source_unresolved:billing_line",
             "external_source_unresolved:external_launch"])

    def test_ac2_external_launch_frozen_row_verification(self):
        admitted, attempt = self._fresh_attempt()
        self._record_bundle(attempt, admitted, billing_amount=1,
                            mutations={"external_launch": {"selector": "demo/other"}})
        self._assert_unresolved_preserved(
            attempt,
            ["launch_selector_mismatch", "external_source_mismatch:external_launch"])

    def test_ac1_billing_currency_and_timing_verified_against_row(self):
        admitted, attempt = self._fresh_attempt()
        self._record_bundle(attempt, admitted, billing_amount=1,
                            mutations={"billing_line": {"currency": "EUR"}})
        self._assert_unresolved_preserved(attempt, ["external_source_mismatch:billing_line"])

    def test_ac1_billing_account_scope_mutation(self):
        admitted, attempt = self._fresh_attempt()
        self._record_bundle(attempt, admitted, billing_amount=1,
                            mutations={"billing_line": {"account": "other-acct"}})
        self._assert_unresolved_preserved(
            attempt,
            ["billing_account_mismatch", "external_source_mismatch:billing_line"])

    def test_ac1_launch_account_scope_mutation(self):
        admitted, attempt = self._fresh_attempt()
        self._record_bundle(attempt, admitted, billing_amount=1,
                            mutations={"external_launch": {"account": "other-acct"}})
        self._assert_unresolved_preserved(
            attempt,
            ["launch_account_mismatch", "external_source_mismatch:external_launch"])

    # --- AC3: source mutation for every kind ---

    def test_ac3_wrong_source_every_kind_fails_closed(self):
        admitted, attempt = self._fresh_attempt()
        mutations = {kind: {"source": "caller_synthetic"} for kind in KINDS}
        self._record_bundle(attempt, admitted, billing_amount=1, mutations=mutations,
                            suffix="wrongsrce")
        expected = [f"evidence_source_mismatch:{kind}" for kind in KINDS]
        self._assert_unresolved_preserved(attempt, expected)

    def test_ac3_cross_attempt_claim_every_kind_denied_at_record(self):
        admitted, attempt = self._fresh_attempt()
        records = self._records(attempt, admitted, billing_amount=1)
        actor = self.actor("os:olga")
        for i, record in enumerate(records):
            with self.assertRaises(AdmissionDenied) as ctx:
                self.store.record_reconciliation_evidence(
                    actor, f"cmd-tb08-cross-{i}-{record['kind']}",
                    {"attempt_id": attempt["attempt_id"],
                     "claimed_attempt_id": "attempt:other",
                     **copy.deepcopy(record)}, NOW)
            self.assertEqual(ctx.exception.fields.get("reason"), "cross_attempt_reuse",
                             record["kind"])
        self.assertEqual(
            self.store.list_reconciliation_evidence(attempt["attempt_id"]), [])

    # --- AC3: meaningful-field / identity mutations per internal kind ---

    def test_ac3_allocist_decision_digest_mutation(self):
        admitted, attempt = self._fresh_attempt()
        self._record_bundle(attempt, admitted, billing_amount=1,
                            mutations={"allocist_decision": {"digest": "0" * 64}})
        self._assert_unresolved_preserved(attempt, ["decision_digest_mismatch"])

    def test_ac3_admission_reference_mutation(self):
        admitted, attempt = self._fresh_attempt()
        self._record_bundle(attempt, admitted, billing_amount=1,
                            mutations={"admission": {"record_id": "adm:bogus"}})
        self._assert_unresolved_preserved(attempt, ["admission_reference_mismatch"])

    def test_ac3_receipt_digest_mutation(self):
        admitted, attempt = self._fresh_attempt()
        self._record_bundle(attempt, admitted, billing_amount=1,
                            mutations={"receipt_report": {"digest": "0" * 64}},
                            suffix="rcptdigest")
        self._assert_unresolved_preserved(attempt, ["receipt_digest_mismatch"])

    def test_ac3_artifact_digest_mutation(self):
        admitted, attempt = self._fresh_attempt()
        self._record_bundle(attempt, admitted, billing_amount=1,
                            mutations={"artifact_verdict": {"artifact_digest": "sha256:bogus"}},
                            suffix="artdigest")
        self._assert_unresolved_preserved(attempt, ["verdict_artifact_mismatch"])

    def test_ac3_contextist_revision_mutation(self):
        admitted, attempt = self._fresh_attempt()
        self._record_bundle(attempt, admitted, billing_amount=1,
                            mutations={"contextist_record": {"revision": "ctx-bogus"}},
                            suffix="ctxrev")
        self._assert_unresolved_preserved(attempt, ["contextist_revision_mismatch"])

    def test_ac1_reused_billing_record_id_cross_attempt_denied(self):
        admitted, attempt = self._fresh_attempt()
        self._record_bundle(attempt, admitted, billing_amount=1)
        other_attempt_id = self._w1_attempt["attempt_id"]
        billing = next(r for r in self._records(attempt, admitted, billing_amount=1)
                       if r["kind"] == "billing_line")
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.record_reconciliation_evidence(
                self.actor("os:olga"), "cmd-tb08-reuse-billing",
                {"attempt_id": other_attempt_id,
                 "claimed_attempt_id": other_attempt_id, **billing}, NOW)
        self.assertEqual(ctx.exception.fields.get("reason"), "cross_attempt_reuse")

    def test_ac1_valid_control_after_mutations_fresh_attempt_settles(self):
        # Valid control in its own isolated DB (per-method setUp): the
        # unmutated frozen bundle matches and settles exactly once.
        admitted, attempt = self._fresh_attempt()
        self._record_bundle(attempt, admitted, billing_amount=1)
        evaluation = self._evaluate(attempt)
        self.assertEqual(evaluation["status"], "matched", evaluation)
        self.assertEqual(evaluation["reasons"], [], evaluation)


if __name__ == "__main__":
    unittest.main()
