"""P12-TB10 (#177): settlement bound to the verified effective version.

Offline, synthetic only. Durable boundaries in reconcile_billing_evidence:
(B1) evidence selection/disposition (pure read, fingerprinted),
(B2) settle ledger commit (in-transaction fingerprint revalidation),
(B3) result publication. Named faults are injected before/after the
actual commits via execution/store fault points; every case reopens,
retries the same operation, and asserts exact balances/postings.
"""

import sqlite3
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.execution import ExecutionService  # noqa: E402
from factorist.store import RequestStore  # noqa: E402
from test_product_observed_settlement import ObservedSettlementTest  # noqa: E402
from test_product_reconciliation import REPORTED  # noqa: E402
from test_product_reconciliation_corrections import (  # noqa: E402
    PROOF_DIGEST,
    PROOF_SOURCE_ID,
    _original_digest,
)
from test_product_verification import NOW  # noqa: E402

KEY = "allowance:synthetic-shared-001"


class Boom(RuntimeError):
    pass


class _PauseHook:
    def __init__(self, point):
        self.point = point
        self.arrived = threading.Barrier(2)
        self.release = threading.Barrier(2)
        self.fired = False

    def __call__(self, point):
        if point == self.point and not self.fired:
            self.fired = True
            self.arrived.wait(timeout=10)
            self.release.wait(timeout=10)


def _raise_hook(point):
    def hook(p):
        if p == point:
            raise Boom(f"fault at {point}")

    return hook


class TB10SettlementBoundariesTest(ObservedSettlementTest):
    def _service(self, store, fault_hook=None, tag="tb10"):
        return ExecutionService(
            store, self.fake, self.target, self.adapter_path,
            Path(self.tmp.name) / f"workspaces-{tag}",
            max_snapshot_age_seconds=3600, synthetic_clock=True,
            host_adapter_binding=self.host_binding, fault_hook=fault_hook)

    def _reservation(self, store=None):
        return (store or self.store).get_allowance_reservation(KEY, "op-recon-1")

    def _balances(self, store=None):
        return (store or self.store).allowance_balances(
            KEY, self._reservation(store)["window_key"])

    def _results(self, attempt_id, status=None):
        q = "SELECT * FROM reconciliation_results WHERE attempt_id = ?"
        params = [attempt_id]
        if status:
            q += " AND status = ?"
            params.append(status)
        return [dict(r) for r in self.store._conn.execute(q, params).fetchall()]

    def _matched_setup(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _v = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted)
        return admitted, attempt

    def _correct_billing_amount(self, attempt, amount, command_id):
        evidence_id = next(
            r["evidence_id"]
            for r in self.store.list_reconciliation_evidence(attempt["attempt_id"])
            if r["kind"] == "billing_line")
        payload = {
            "attempt_id": attempt["attempt_id"],
            "evidence_id": evidence_id,
            "expected_version": 1,
            "source": "provider_billing",
            "amount": amount,
            "reported_at": REPORTED,
            "registered_source": PROOF_SOURCE_ID,
            "registered_source_revision": 1,
            "registered_source_digest": PROOF_DIGEST,
            "original_digest": _original_digest(self.store, attempt, evidence_id),
        }
        return self.store.record_reconciliation_correction(
            self.actor("os:olga"), command_id, payload, NOW,
            reason="Provider export corrected the amount")

    @staticmethod
    def _run(fn):
        box = {}

        def target():
            try:
                box["value"] = fn()
            except BaseException as exc:
                box["error"] = exc

        thread = threading.Thread(target=target)
        thread.start()
        return thread, box

    def _join(self, thread, box):
        thread.join(timeout=15)
        self.assertFalse(thread.is_alive())
        return box

    def _reopen_service(self, tag="tb10-retry"):
        store = RequestStore(self.db)
        self.addCleanup(store.close)
        return store, self._service(store, tag=tag)

    # --- AC1/AC2: correction racing settlement holds on drift ---

    def test_drift_correction_during_matched_settlement_holds(self):
        admitted, attempt = self._matched_setup()
        before_calls = self.fake.calls
        balances_before = self._balances()
        hook = _PauseHook("after_evidence_selection")

        def do_reconcile():
            store = RequestStore(self.db)
            try:
                svc = self._service(store, fault_hook=hook, tag="tb10-drift")
                return svc.reconcile_billing_evidence(
                    self.actor("os:olga"), "cmd-tb10-drift-recon",
                    attempt["attempt_id"], NOW)
            finally:
                store.close()

        thread, box = self._run(do_reconcile)
        hook.arrived.wait(timeout=10)  # disposition selected+fingerprinted, not yet settled
        self._correct_billing_amount(attempt, 7, "cmd-tb10-drift-corr")
        hook.release.wait(timeout=10)
        self._join(thread, box)
        self.assertNotIn("error", box, box)
        result = box["value"]
        self.assertEqual(result["status"], "unresolved", result)
        self.assertIn("effective_version_drift", result["reasons"], result)
        self.assertIn("external_source_mismatch:billing_line", result["reasons"], result)
        self.assertEqual(self._reservation()["state"], "outstanding")
        self.assertEqual(self._balances(), balances_before)
        self.assertEqual(self.fake.calls, before_calls)
        # retry same command after reopen: stable unresolved, still no posting
        _store2, svc2 = self._reopen_service()
        retry = svc2.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-tb10-drift-recon", attempt["attempt_id"], NOW)
        self.assertEqual(retry["status"], "unresolved", retry)
        self.assertEqual(self._reservation()["state"], "outstanding")
        self.assertEqual(self._balances(), balances_before)
        self.assertEqual(self.fake.calls, before_calls)

    def test_drift_correction_during_observed_settlement_holds(self):
        admitted = self._admit_w2_with_reservation()
        attempt = self._execute_failed_w2(admitted)
        self._record_failed_bundle(attempt, admitted)
        balances_before = self._balances()
        hook = _PauseHook("after_evidence_selection")

        def do_reconcile():
            store = RequestStore(self.db)
            try:
                svc = self._service(store, fault_hook=hook, tag="tb10-drift-obs")
                return svc.reconcile_billing_evidence(
                    self.actor("os:olga"), "cmd-tb10-drift-obs",
                    attempt["attempt_id"], NOW, settle_observed=True)
            finally:
                store.close()

        thread, box = self._run(do_reconcile)
        hook.arrived.wait(timeout=10)
        self._correct_billing_amount(attempt, 7, "cmd-tb10-drift-obs-corr")
        hook.release.wait(timeout=10)
        self._join(thread, box)
        self.assertNotIn("error", box, box)
        result = box["value"]
        self.assertEqual(result["status"], "unresolved", result)
        self.assertIn("effective_version_drift", result["reasons"], result)
        self.assertEqual(self._reservation()["state"], "outstanding")
        self.assertEqual(self._balances(), balances_before)

    def test_drift_correction_between_capture_and_evaluation_holds(self):
        # B1 window: fingerprint captured, correction commits before
        # the disposition evaluation reads evidence. The stale
        # matched disposition must never settle the corrected amount.
        _admitted, attempt = self._matched_setup()
        balances_before = self._balances()
        hook = _PauseHook("after_fingerprint_capture")

        def do_reconcile():
            store = RequestStore(self.db)
            try:
                svc = self._service(store, fault_hook=hook, tag="tb10-drift-b1")
                return svc.reconcile_billing_evidence(
                    self.actor("os:olga"), "cmd-tb10-drift-b1",
                    attempt["attempt_id"], NOW)
            finally:
                store.close()

        thread, box = self._run(do_reconcile)
        hook.arrived.wait(timeout=10)
        self._correct_billing_amount(attempt, 7, "cmd-tb10-drift-b1-corr")
        hook.release.wait(timeout=10)
        self._join(thread, box)
        self.assertNotIn("error", box, box)
        result = box["value"]
        self.assertEqual(result["status"], "unresolved", result)
        self.assertIn("external_source_mismatch:billing_line", result["reasons"], result)
        self.assertEqual(self._reservation()["state"], "outstanding")
        self.assertEqual(self._balances(), balances_before)

    # --- AC2: named faults at each reachable boundary (matched path) ---

    def test_fault_after_evidence_selection_no_settle_then_retry(self):
        _admitted, attempt = self._matched_setup()
        before_calls = self.fake.calls
        svc = self._service(self.store, fault_hook=_raise_hook("after_evidence_selection"),
                            tag="tb10-f-select")
        with self.assertRaises(Boom):
            svc.reconcile_billing_evidence(
                self.actor("os:olga"), "cmd-tb10-f-select", attempt["attempt_id"], NOW)
        self.assertEqual(self._reservation()["state"], "outstanding")
        self.assertEqual(self._results(attempt["attempt_id"]), [])
        _s, svc2 = self._reopen_service("tb10-f-select-retry")
        settled = svc2.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-tb10-f-select", attempt["attempt_id"], NOW)
        self.assertEqual(settled["status"], "matched", settled)
        self.assertEqual(self._reservation()["confirmed_amount"], 3)
        self.assertEqual(len(self._results(attempt["attempt_id"], "matched")), 1)
        self.assertEqual(self.fake.calls, before_calls)

    def test_fault_after_settle_commit_recovers_result_once(self):
        _admitted, attempt = self._matched_setup()
        before_calls = self.fake.calls
        svc = self._service(self.store, fault_hook=_raise_hook("after_settle_commit"),
                            tag="tb10-f-settle")
        with self.assertRaises(Boom):
            svc.reconcile_billing_evidence(
                self.actor("os:olga"), "cmd-tb10-f-settle", attempt["attempt_id"], NOW)
        self.assertEqual(self._reservation()["state"], "settled")
        self.assertEqual(self._reservation()["confirmed_amount"], 3)
        self.assertEqual(self._results(attempt["attempt_id"]), [])
        _s, svc2 = self._reopen_service("tb10-f-settle-retry")
        recovered = svc2.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-tb10-f-settle", attempt["attempt_id"], NOW)
        self.assertEqual(recovered["status"], "matched", recovered)
        self.assertTrue(recovered.get("already_settled"), recovered)
        self.assertEqual(len(self._results(attempt["attempt_id"], "matched")), 1)
        self.assertEqual(self._reservation()["confirmed_amount"], 3)
        self.assertEqual(self.fake.calls, before_calls)

    def test_fault_after_result_publication_replay_stable(self):
        _admitted, attempt = self._matched_setup()
        before_calls = self.fake.calls
        svc = self._service(self.store, fault_hook=_raise_hook("after_result_publication"),
                            tag="tb10-f-result")
        with self.assertRaises(Boom):
            svc.reconcile_billing_evidence(
                self.actor("os:olga"), "cmd-tb10-f-result", attempt["attempt_id"], NOW)
        self.assertEqual(self._reservation()["state"], "settled")
        self.assertEqual(len(self._results(attempt["attempt_id"], "matched")), 1)
        _s, svc2 = self._reopen_service("tb10-f-result-retry")
        replay = svc2.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-tb10-f-result", attempt["attempt_id"], NOW)
        self.assertEqual(replay["status"], "matched", replay)
        self.assertTrue(replay.get("replayed"), replay)
        self.assertEqual(len(self._results(attempt["attempt_id"], "matched")), 1)
        self.assertEqual(self._reservation()["confirmed_amount"], 3)
        self.assertEqual(self.fake.calls, before_calls)

    def test_observed_fault_after_settle_commit_recovers_once(self):
        admitted = self._admit_w2_with_reservation()
        attempt = self._execute_failed_w2(admitted)
        self._record_failed_bundle(attempt, admitted)
        before_calls = self.fake.calls
        svc = self._service(self.store, fault_hook=_raise_hook("after_settle_commit"),
                            tag="tb10-f-obs")
        with self.assertRaises(Boom):
            svc.reconcile_billing_evidence(
                self.actor("os:olga"), "cmd-tb10-f-obs", attempt["attempt_id"], NOW,
                settle_observed=True)
        self.assertEqual(self._reservation()["state"], "settled")
        self.assertEqual(self._reservation()["confirmed_amount"], 4)
        self.assertEqual(self._results(attempt["attempt_id"]), [])
        _s, svc2 = self._reopen_service("tb10-f-obs-retry")
        recovered = svc2.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-tb10-f-obs", attempt["attempt_id"], NOW,
            settle_observed=True)
        self.assertEqual(recovered["status"], "observed_settled", recovered)
        self.assertTrue(recovered.get("block_work"), recovered)
        self.assertEqual(len(self._results(attempt["attempt_id"], "observed_settled")), 1)
        self.assertEqual(self._reservation()["confirmed_amount"], 4)
        self.assertEqual(self.fake.calls, before_calls)

    def test_unresolved_crash_at_result_publication_then_retry(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _v = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted, skip_kinds=("billing_line",))
        balances_before = self._balances()
        state = {"calls": 0}

        def store_hook(point):
            if point == "before_commit":
                state["calls"] += 1
                if state["calls"] >= 1:
                    raise Boom("crash at result publication")

        hooked = RequestStore(self.db, fault_hook=store_hook)
        self.addCleanup(hooked.close)
        svc = self._service(hooked, tag="tb10-f-unres")
        with self.assertRaises(Boom):
            svc.reconcile_billing_evidence(
                self.actor("os:olga"), "cmd-tb10-f-unres", attempt["attempt_id"], NOW)
        self.assertEqual(self._results(attempt["attempt_id"]), [])
        self.assertEqual(self._reservation()["state"], "outstanding")
        _s, svc2 = self._reopen_service("tb10-f-unres-retry")
        result = svc2.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-tb10-f-unres", attempt["attempt_id"], NOW)
        self.assertEqual(result["status"], "unresolved", result)
        self.assertIn("missing_record:billing_line", result["reasons"])
        self.assertEqual(len(self._results(attempt["attempt_id"], "unresolved")), 1)
        self.assertEqual(self._balances(), balances_before)
        self.assertEqual(self._reservation()["state"], "outstanding")


if __name__ == "__main__":
    unittest.main()
