"""P12-MD09 (#213): durable send-start evidence for arrival/settlement.

Consumer-side guards in record_mediation_arrival,
reconcile_mediation_request and generation closure, exercised
against synthetic pre-fix (historical) store fixtures built with
isolated SQL inserts plus legitimate API paths. Historical rows
are preserved for diagnosis; no markers are inferred or edited.
"""

from __future__ import annotations

import hashlib
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.store import AdmissionDenied, RequestStore  # noqa: E402
from test_product_mediation_md06 import MediationRecoveryTest  # noqa: E402
from test_product_verification import NOW  # noqa: E402


def _digest(label):
    return hashlib.sha256(label.encode()).hexdigest()


class MediationSendStartEvidenceTest(MediationRecoveryTest):
    def _insert_arrival_row(self, rid, arrival_id=None):
        self.store._conn.execute(
            "INSERT INTO mediation_arrivals (arrival_id, generation_id, request_id,"
            " endpoint_id, endpoint_digest, observed_at, command_id, created_by,"
            " grant_id, created_at) VALUES (?, 'gen-md03-1', ?, 'endpoint-synthetic-1',"
            " ?, ?, 'cmd-historical', 'olga', 'grant-olga', ?)",
            (arrival_id or f"arr-historical-{rid}", rid,
             _digest(f"endpoint-{rid}"), NOW, NOW),
        )

    def test_arrival_without_send_start_refused_and_preserved(self):
        self._open_gen()
        self._register_alloc(1)
        # Historical inconsistent fixture: arrival row + active flag, no marker.
        self._insert_arrival_row("req-md05-1")
        self.store._conn.execute(
            "UPDATE mediation_requests SET state = 'active'"
            " WHERE generation_id = 'gen-md03-1' AND request_id = 'req-md05-1'")
        self._fact("req-md05-1", "bill-md09-1", "cmd-md09-fact-1")

        self._reopen()
        with self.assertRaises(AdmissionDenied) as ctx:
            self._reconcile("req-md05-1", "cmd-md09-reconcile-1")
        self.assertEqual(ctx.exception.fields["reason"], "send_start_missing")
        # Historical evidence preserved for diagnosis; nothing posted.
        self.assertIsNotNone(self.store.get_mediation_arrival("gen-md03-1", "req-md05-1"))
        self.assertIsNone(self.store.get_mediation_settlement("gen-md03-1", "req-md05-1"))
        self.assertEqual(
            self.store.get_mediation_request("gen-md03-1", "req-md05-1")["state"],
            "active")
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.close_mediation_generation(
                self.actor("os:olga"), "cmd-md09-close-1",
                {"generation_id": "gen-md03-1", "product_id": "factorist"}, NOW)
        self.assertIn(ctx.exception.fields["reason"],
                      ("send_start_missing", "generation_not_closable", "stale_generation"))

    def test_foreign_send_start_does_not_authorize_other_request(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        self._register_alloc(2)
        self._begin(admitted, reservation, "req-md05-1", "cmd-md09-begin-1")
        self._arrive("req-md05-1", "cmd-md09-arrive-1")
        self._complete("req-md05-1", "cmd-md09-complete-1")
        self._fact("req-md05-1", "bill-md09-1", "cmd-md09-fact-1")
        settled = self._reconcile("req-md05-1", "cmd-md09-reconcile-1")
        self.assertEqual(settled["billing_id"], "bill-md09-1")

        # req2 never began; its arrival cannot borrow req1's marker.
        self._insert_arrival_row("req-md05-2")
        self._fact("req-md05-2", "bill-md09-2", "cmd-md09-fact-2")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._reconcile("req-md05-2", "cmd-md09-reconcile-2")
        self.assertEqual(ctx.exception.fields["reason"], "send_start_missing")
        self.assertIsNone(self.store.get_mediation_settlement("gen-md03-1", "req-md05-2"))

    def test_out_of_order_arrival_before_start_refused(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        # Historical out-of-order fixture: arrival (+event) strictly before
        # a later send_started event, inserted directly.
        self._insert_arrival_row("req-md05-1")
        seq = self.store._conn.execute(
            "SELECT COALESCE(MAX(seq),0)+1 FROM mediation_events"
            " WHERE generation_id='gen-md03-1'").fetchone()[0]
        self.store._conn.execute(
            "INSERT INTO mediation_events (generation_id, request_id, seq, event_kind,"
            " reason_code, payload_digest, actor_id, grant_id, command_id, created_at)"
            " VALUES ('gen-md03-1','req-md05-1',?,'arrival_recorded',NULL,?,'olga',"
            "'grant-olga','cmd-historical',?)", (seq, _digest("arr-ev"), NOW))
        self.store._conn.execute(
            "INSERT INTO mediation_events (generation_id, request_id, seq, event_kind,"
            " reason_code, payload_digest, actor_id, grant_id, command_id, created_at)"
            " VALUES ('gen-md03-1','req-md05-1',?,'send_started',NULL,?,'olga',"
            "'grant-olga','cmd-historical',?)", (seq + 1, _digest("start-ev"), NOW))
        self.store._conn.execute(
            "UPDATE mediation_requests SET state='returned'"
            " WHERE generation_id='gen-md03-1' AND request_id='req-md05-1'")
        self._fact("req-md05-1", "bill-md09-oo", "cmd-md09-fact-oo")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._reconcile("req-md05-1", "cmd-md09-reconcile-oo")
        self.assertEqual(ctx.exception.fields["reason"], "send_start_missing")
        self.assertIsNone(self.store.get_mediation_settlement("gen-md03-1", "req-md05-1"))

    def test_historical_billed_without_start_blocks_closure(self):
        self._open_gen()
        self._register_alloc(1)
        self._insert_arrival_row("req-md05-1")
        self.store._conn.execute(
            "INSERT INTO mediation_billing_facts (billing_id, generation_id, request_id,"
            " amount, currency, source_digest, version, effective, consumed, observed_at,"
            " command_id, created_by, grant_id, created_at)"
            " VALUES ('bill-hist','gen-md03-1','req-md05-1',0,'USD',?,1,1,1,?,'cmd-hist',"
            "'olga','grant-olga',?)", (_digest("bill-hist"), NOW, NOW))
        self.store._conn.execute(
            "INSERT INTO mediation_settlements (settlement_id, generation_id, request_id,"
            " billing_id, amount, command_id, created_by, grant_id, created_at)"
            " VALUES ('settle-hist','gen-md03-1','req-md05-1','bill-hist',0,'cmd-hist',"
            "'olga','grant-olga',?)", (NOW,))
        self.store._conn.execute(
            "UPDATE mediation_requests SET state='billed'"
            " WHERE generation_id='gen-md03-1' AND request_id='req-md05-1'")
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.close_mediation_generation(
                self.actor("os:olga"), "cmd-md09-close-hist",
                {"generation_id": "gen-md03-1", "product_id": "factorist"}, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "send_start_missing")
        self.assertEqual(
            self.store.get_mediation_generation("gen-md03-1")["state"], "open")
        self.assertIsNotNone(
            self.store.get_mediation_settlement("gen-md03-1", "req-md05-1"))

    def test_delayed_confirmation_and_crash_after_arrival_settle_once(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        self._begin(admitted, reservation, "req-md05-1", "cmd-md09-begin-1")
        self._arrive("req-md05-1", "cmd-md09-arrive-1")
        self._reopen()
        recovered = self._recover("cmd-md09-recover-1")
        self.assertEqual(recovered["recovered"], ["req-md05-1"])
        self._complete("req-md05-1", "cmd-md09-complete-1")
        self._fact("req-md05-1", "bill-md09-1", "cmd-md09-fact-1")
        self._fact("req-md05-1", "bill-md09-2", "cmd-md09-fact-2")
        settled = self._reconcile("req-md05-1", "cmd-md09-reconcile-1")
        self.assertEqual(settled["billing_id"], "bill-md09-1")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._reconcile("req-md05-1", "cmd-md09-reconcile-2")
        self.assertEqual(ctx.exception.fields["reason"], "duplicate_settlement")
        settlements = self.store._conn.execute(
            "SELECT COUNT(*) FROM mediation_settlements").fetchone()[0]
        self.assertEqual(settlements, 1)

    def test_competing_reconcile_settles_at_most_once(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        self._begin(admitted, reservation, "req-md05-1", "cmd-md09-begin-1")
        self._arrive("req-md05-1", "cmd-md09-arrive-1")
        self._complete("req-md05-1", "cmd-md09-complete-1")
        self._fact("req-md05-1", "bill-md09-1", "cmd-md09-fact-1")

        barrier = threading.Barrier(2)
        outcomes = []

        def worker(idx):
            store = RequestStore(self.db, evidence_resolver=self.evidence_resolver)
            try:
                barrier.wait(timeout=10)
                result = store.reconcile_mediation_request(
                    self.actor("os:olga"), f"cmd-md09-race-reconcile-{idx}",
                    {"generation_id": "gen-md03-1", "request_id": "req-md05-1",
                     "product_id": "factorist"}, NOW)
                outcomes.append(("ok", idx, result["settlement_id"]))
            except AdmissionDenied as exc:
                outcomes.append(("denied", idx, exc.fields.get("reason")))
            finally:
                store.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in (1, 2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertFalse(any(t.is_alive() for t in threads))
        oks = [o for o in outcomes if o[0] == "ok"]
        self.assertEqual(len(oks), 1, outcomes)
        settlements = self.store._conn.execute(
            "SELECT COUNT(*) FROM mediation_settlements").fetchone()[0]
        self.assertEqual(settlements, 1)


if __name__ == "__main__":
    unittest.main()
