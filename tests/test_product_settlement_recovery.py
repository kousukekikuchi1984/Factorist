"""P12-AC10: settlement recovery at every write boundary + #66 mapping.

Offline, synthetic only. Write boundaries in reconcile_billing_evidence:
(1) settle_allowance_reservation transaction (ledger update),
(2) record_reconciliation_result transaction (result publication).
Evidence join/evaluation is a pure read. Interruptions before and
after each boundary are injected via fault hooks; reopen + retry
must settle at most once, with exact per-window balances, stable
outcome, and zero new sends.
"""

import importlib
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.execution import ExecutionService
from factorist.store import RequestStore
from test_product_observed_settlement import ObservedSettlementTest
from test_product_verification import NOW


def _counting_hook(fail_on_call):
    state = {"calls": 0}

    def hook(point):
        if point == "before_commit":
            state["calls"] += 1
            if state["calls"] >= fail_on_call:
                raise RuntimeError("simulated crash")

    return hook, state


class SettlementRecoveryTest(ObservedSettlementTest):
    def _hooked_service(self, hook):
        hooked = RequestStore(self.db, fault_hook=hook)
        self.addCleanup(hooked.close)
        return ExecutionService(
            hooked, self.fake, self.target, self.adapter_path,
            Path(self.tmp.name) / "workspaces-ac10",
            max_snapshot_age_seconds=3600, synthetic_clock=True,
        ), hooked

    def _reservation(self, store=None):
        return (store or self.store).get_allowance_reservation(
            "allowance:synthetic-shared-001", "op-recon-1")

    def _balances(self, store=None):
        reservation = self._reservation(store)
        return (store or self.store).allowance_balances(
            "allowance:synthetic-shared-001", reservation["window_key"])

    def _result_rows(self, attempt_id, status=None, store=None):
        query = "SELECT * FROM reconciliation_results WHERE attempt_id = ?"
        params = [attempt_id]
        if status:
            query += " AND status = ?"
            params.append(status)
        return (store or self.store)._conn.execute(query, params).fetchall()

    def _matched_setup(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted)
        return admitted, attempt

    def test_interrupt_before_settle_commit_matched_recovers_once(self):
        _admitted, attempt = self._matched_setup()
        before_calls = self.fake.calls
        hook, _state = _counting_hook(1)
        crashing, _hooked = self._hooked_service(hook)
        with self.assertRaises(RuntimeError):
            crashing.reconcile_billing_evidence(
                self.actor("os:olga"), "cmd-ac10-crash-before-settle", attempt["attempt_id"], NOW)
        # Nothing committed: reservation outstanding, no result row.
        self.assertEqual(self._reservation()["state"], "outstanding")
        self.assertEqual(self._result_rows(attempt["attempt_id"]), [])
        balances = self._balances()
        self.assertEqual(balances["outstanding"], 10)
        self.assertEqual(balances["confirmed"], 0)
        # Reopen + retry settles exactly once.
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        self.store = reopened
        self.execution = ExecutionService(
            reopened, self.fake, self.target, self.adapter_path,
            Path(self.tmp.name) / "workspaces-ac10-retry",
            max_snapshot_age_seconds=3600, synthetic_clock=True)
        settled = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-ac10-retry-before-settle", attempt["attempt_id"], NOW)
        self.assertEqual(settled["status"], "matched", settled)
        self.assertEqual(self._reservation(reopened)["confirmed_amount"], 3)
        balances = self._balances(reopened)
        self.assertEqual(balances["confirmed"], 3)
        self.assertEqual(balances["outstanding"], 0)
        self.assertEqual(len(self._result_rows(attempt["attempt_id"], "matched", reopened)), 1)
        self.assertEqual(self.fake.calls, before_calls)

    def test_interrupt_at_result_publication_matched_recovers_once(self):
        _admitted, attempt = self._matched_setup()
        before_calls = self.fake.calls
        # 1st before_commit = settle tx (passes); 2nd = result tx (crash).
        hook, _state = _counting_hook(2)
        crashing, _hooked = self._hooked_service(hook)
        with self.assertRaises(RuntimeError):
            crashing.reconcile_billing_evidence(
                self.actor("os:olga"), "cmd-ac10-crash-at-result", attempt["attempt_id"], NOW)
        # Settle committed, result publication rolled back.
        self.assertEqual(self._reservation()["state"], "settled")
        self.assertEqual(self._reservation()["confirmed_amount"], 3)
        self.assertEqual(self._result_rows(attempt["attempt_id"]), [])
        balances = self._balances()
        self.assertEqual(balances["confirmed"], 3)
        self.assertEqual(balances["outstanding"], 0)
        # Retry recovers the missing result exactly once, no second settle.
        recovered = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-ac10-retry-at-result", attempt["attempt_id"], NOW)
        self.assertEqual(recovered["status"], "matched", recovered)
        self.assertTrue(recovered.get("already_settled"), recovered)
        self.assertEqual(len(self._result_rows(attempt["attempt_id"], "matched")), 1)
        balances = self._balances()
        self.assertEqual(balances["confirmed"], 3)
        self.assertEqual(balances["outstanding"], 0)
        self.assertEqual(self.fake.calls, before_calls)

    def test_interrupt_after_result_publication_replay_stable(self):
        _admitted, attempt = self._matched_setup()
        settled = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-ac10-settle-clean", attempt["attempt_id"], NOW)
        self.assertEqual(settled["status"], "matched", settled)
        before_calls = self.fake.calls
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        replay_service = ExecutionService(
            reopened, self.fake, self.target, self.adapter_path,
            Path(self.tmp.name) / "workspaces-ac10-replay",
            max_snapshot_age_seconds=3600, synthetic_clock=True)
        replayed = replay_service.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-ac10-replay-after-result", attempt["attempt_id"], NOW)
        self.assertEqual(replayed["status"], "matched")
        self.assertTrue(replayed.get("already_settled"), replayed)
        self.assertEqual(len(self._result_rows(attempt["attempt_id"], "matched", reopened)), 1)
        balances = self._balances(reopened)
        self.assertEqual(balances["confirmed"], 3)
        self.assertEqual(balances["outstanding"], 0)
        self.assertEqual(self.fake.calls, before_calls)

    def _failed_setup(self):
        admitted = self._admit_w2_with_reservation()
        attempt = self._execute_failed_w2(admitted)
        self.assertEqual(attempt["state"], "failed", attempt)
        self._record_failed_bundle(attempt, admitted)
        return admitted, attempt

    def test_interrupt_before_settle_commit_observed_recovers_once(self):
        _admitted, attempt = self._failed_setup()
        before_calls = self.fake.calls
        hook, _state = _counting_hook(1)
        crashing, _hooked = self._hooked_service(hook)
        with self.assertRaises(RuntimeError):
            crashing.reconcile_billing_evidence(
                self.actor("os:olga"), "cmd-ac10-crash-obs-before", attempt["attempt_id"], NOW,
                settle_observed=True)
        self.assertEqual(self._reservation()["state"], "outstanding")
        self.assertEqual(self._result_rows(attempt["attempt_id"]), [])
        balances = self._balances()
        self.assertEqual(balances["outstanding"], 10)
        self.assertEqual(balances["confirmed"], 0)
        settled = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-ac10-retry-obs-before", attempt["attempt_id"], NOW,
            settle_observed=True)
        self.assertEqual(settled["status"], "observed_settled", settled)
        self.assertTrue(settled["block_work"])
        balances = self._balances()
        self.assertEqual(balances["confirmed"], 4)
        self.assertEqual(balances["outstanding"], 0)
        self.assertEqual(len(self._result_rows(attempt["attempt_id"], "observed_settled")), 1)
        self.assertEqual(self.fake.calls, before_calls)

    def test_interrupt_at_result_publication_observed_recovers_once(self):
        _admitted, attempt = self._failed_setup()
        before_calls = self.fake.calls
        hook, _state = _counting_hook(2)
        crashing, _hooked = self._hooked_service(hook)
        with self.assertRaises(RuntimeError):
            crashing.reconcile_billing_evidence(
                self.actor("os:olga"), "cmd-ac10-crash-obs-result", attempt["attempt_id"], NOW,
                settle_observed=True)
        self.assertEqual(self._reservation()["state"], "settled")
        self.assertEqual(self._reservation()["confirmed_amount"], 4)
        self.assertEqual(self._result_rows(attempt["attempt_id"]), [])
        recovered = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-ac10-retry-obs-result", attempt["attempt_id"], NOW,
            settle_observed=True)
        self.assertEqual(recovered["status"], "observed_settled", recovered)
        self.assertTrue(recovered.get("already_settled"), recovered)
        self.assertTrue(recovered["block_work"])
        self.assertEqual(len(self._result_rows(attempt["attempt_id"], "observed_settled")), 1)
        balances = self._balances()
        self.assertEqual(balances["confirmed"], 4)
        self.assertEqual(balances["outstanding"], 0)
        stored = self.store.get_attempt(self.actor("os:olga"), attempt["attempt_id"], NOW)
        self.assertEqual(stored["state"], "failed")
        self.assertEqual(self.fake.calls, before_calls)

    def test_interrupt_at_unresolved_result_publication_preserves_exposure(self):
        _admitted, attempt = self._failed_setup()
        before_calls = self.fake.calls
        hook, _state = _counting_hook(1)
        crashing, _hooked = self._hooked_service(hook)
        # Unresolved path writes only the result row (no settle):
        # interruption there must roll back and preserve exposure.
        with self.assertRaises(RuntimeError):
            crashing.reconcile_billing_evidence(
                self.actor("os:olga"), "cmd-ac10-crash-unresolved", attempt["attempt_id"], NOW)
        self.assertEqual(self._result_rows(attempt["attempt_id"]), [])
        self.assertEqual(self._reservation()["state"], "outstanding")
        balances = self._balances()
        self.assertEqual(balances["outstanding"], 10)
        self.assertEqual(balances["confirmed"], 0)
        unresolved = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-ac10-retry-unresolved", attempt["attempt_id"], NOW)
        self.assertEqual(unresolved["status"], "unresolved")
        self.assertTrue(unresolved["block_work"])
        self.assertEqual(len(self._result_rows(attempt["attempt_id"], "unresolved")), 1)
        self.assertEqual(self._reservation()["state"], "outstanding")
        # Authorized disposition still available afterwards, exactly once.
        settled = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-ac10-retry-observed-after", attempt["attempt_id"], NOW,
            settle_observed=True)
        self.assertEqual(settled["status"], "observed_settled", settled)
        self.assertEqual(self._balances()["confirmed"], 4)
        self.assertEqual(self.fake.calls, before_calls)

    def test_observed_settlement_separates_acceptance_and_unproven_correction(self):
        _admitted, attempt = self._failed_setup()
        before_calls = self.fake.calls
        # Unproven (legacy-style, no registered proof) correction on
        # billing keeps exposure unresolved even with disposition.
        billing = next(
            r for r in self.store.list_reconciliation_evidence(attempt["attempt_id"])
            if r["kind"] == "billing_line")
        raw = sqlite3.connect(self.db)
        row = dict(billing)
        row.update({
            "correction_id": "cr-910", "version": 2, "source": "provider_billing",
            "registered_source": None, "registered_source_revision": None,
            "registered_source_digest": None, "evidence_source": None,
            "original_digest": None, "command_id": "cmd-ac10-legacy-corr",
            "reason": "legacy", "amount": 9, "created_by": "olga",
            "grant_id": "grant-olga", "created_at": NOW,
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
        raw.execute(
            f"INSERT INTO reconciliation_corrections ({', '.join(columns)}) "
            f"VALUES ({', '.join('?' for _ in columns)})",
            tuple(row[c] for c in columns),
        )
        raw.commit()
        raw.close()
        blocked = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-ac10-obs-unproven", attempt["attempt_id"], NOW,
            settle_observed=True)
        self.assertEqual(blocked["status"], "unresolved", blocked)
        self.assertIn("correction_proof_invalid:billing_line", blocked["reasons"])
        self.assertEqual(self._reservation()["state"], "outstanding")
        self.assertEqual(self.fake.calls, before_calls)


# AC10.3: every #66 reference case maps to a named CI-discovered test.
CASES_66 = {
    "fully_matched": ("test_product_reconciliation", "BillingReconciliationTest", "test_matched_reconciliation_settles_exactly_once"),
    "measured_zero": ("test_product_reconciliation", "BillingReconciliationTest", "test_measured_zero_billing_matches_and_settles_zero"),
    "missing_records": ("test_product_reconciliation", "BillingReconciliationTest", "test_missing_billing_preserves_reservation"),
    "duplicate_records": ("test_product_reconciliation_ordering", "ReconciliationOrderingTest", "test_duplicate_billing_record_unresolved"),
    "orphan_charges": ("test_product_reconciliation_provenance", "ReconciliationProvenanceTest", "test_cross_attempt_orphan_and_claimed_denied_at_record"),
    "cross_attempt_reuse": ("test_product_reconciliation", "BillingReconciliationTest", "test_cross_attempt_record_reuse_denied_at_record_time"),
    "time_window_conflicts": ("test_product_reconciliation_ordering", "ReconciliationOrderingTest", "test_window_conflict_unresolved"),
    "account_model_mismatches": ("test_product_reconciliation_provenance", "ReconciliationProvenanceTest", "test_identity_and_scope_variations_fail_closed"),
    "incompatible_counter_scopes": ("test_product_reconciliation_provenance", "ReconciliationProvenanceTest", "test_identity_and_scope_variations_fail_closed"),
    "delayed_billing": ("test_product_reconciliation", "BillingReconciliationTest", "test_delayed_billing_unresolved_then_matched"),
    "failed_work_observed": ("test_product_observed_settlement", "ObservedSettlementTest", "test_failed_attempt_observed_consumption_settles_without_acceptance"),
    "wrong_artifact": ("test_product_reconciliation", "BillingReconciliationTest", "test_mismatched_artifact_blocks_settlement"),
    "identity_conflicts": ("test_product_reconciliation_provenance", "ReconciliationProvenanceTest", "test_identity_and_scope_variations_fail_closed"),
    "timing_conflicts": ("test_product_reconciliation_ordering", "ReconciliationOrderingTest", "test_reported_before_launch_start_unresolved"),
    "timing_boundary": ("test_product_reconciliation_ordering", "ReconciliationOrderingTest", "test_reported_at_launch_start_boundary_matches"),
    "stale_replay": ("test_product_settlement_recovery", "SettlementRecoveryTest", "test_interrupt_after_result_publication_replay_stable"),
    "competing_disposition": ("test_product_correction_proof", "CorrectionProofTest", "test_competing_corrections_same_version_single_winner"),
    "corrections": ("test_product_correction_proof", "CorrectionProofTest", "test_registered_proof_binds_correction_and_settles_once"),
    "interruption_before_settle": ("test_product_observed_settlement", "ObservedSettlementTest", "test_interruption_before_settle_commit_retry_succeeds_once"),
    "interruption_after_settle": ("test_product_observed_settlement", "ObservedSettlementTest", "test_crash_after_settle_recovers_observed_result"),
    "interruption_at_result_matched": ("test_product_settlement_recovery", "SettlementRecoveryTest", "test_interrupt_at_result_publication_matched_recovers_once"),
    "interruption_at_result_observed": ("test_product_settlement_recovery", "SettlementRecoveryTest", "test_interrupt_at_result_publication_observed_recovers_once"),
    "interruption_unresolved_result": ("test_product_settlement_recovery", "SettlementRecoveryTest", "test_interrupt_at_unresolved_result_publication_preserves_exposure"),
}


EXPECTED_CASES_66 = {
    "fully_matched", "measured_zero", "missing_records", "duplicate_records",
    "orphan_charges", "cross_attempt_reuse", "time_window_conflicts",
    "account_model_mismatches", "incompatible_counter_scopes", "delayed_billing",
    "failed_work_observed", "wrong_artifact", "identity_conflicts",
    "timing_conflicts", "timing_boundary", "stale_replay",
    "competing_disposition", "corrections", "interruption_before_settle",
    "interruption_after_settle", "interruption_at_result_matched",
    "interruption_at_result_observed", "interruption_unresolved_result",
}


class Case66MappingTest(ObservedSettlementTest):
    def test_every_66_case_maps_to_discovered_product_test(self):
        # Completeness pin: deleting/renaming a case fails here.
        self.assertEqual(set(CASES_66), EXPECTED_CASES_66)
        for case, (module_name, class_name, method_name) in CASES_66.items():
            with self.subTest(case=case):
                module = importlib.import_module(module_name)
                cls = getattr(module, class_name)
                self.assertTrue(hasattr(cls, method_name), f"{case}: {module_name}.{class_name}.{method_name}")
                self.assertTrue(callable(getattr(cls, method_name)))
