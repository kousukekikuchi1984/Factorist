"""P12-MD13 (#232): verified arrival evidence resolves uncertainty.

AST-MD-07: the exposure reader (_mediation_unresolved_reason)
accepted a historical arrival *row* that the send-start consumer
(_mediation_send_start_ok) rejects, clearing unresolved_delivery
and allowing another start after reopens. Exposure resolution now
shares the arrival-validity rules: matching committed start,
correctly ordered arrival_recorded evidence, and independently
verified provenance (arrival_ref resolved at point of use).
Synthetic only.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.store import AdmissionDenied  # noqa: E402
from test_product_mediation_md09 import MediationSendStartEvidenceTest  # noqa: E402
from test_product_verification import NOW  # noqa: E402


class MediationArrivalEvidenceConsistencyTest(MediationSendStartEvidenceTest):
    def _started_returned_first(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        self._register_alloc(2)
        self._begin(admitted, reservation, "req-md05-1", "cmd-md13-begin-1")
        self._complete("req-md05-1", "cmd-md13-complete-1")
        return admitted, reservation

    def _starts_count(self):
        return self.store._conn.execute(
            "SELECT COUNT(*) FROM mediation_events WHERE event_kind = 'send_started'"
        ).fetchone()[0]

    def test_row_only_historical_arrival_keeps_delivery_unresolved(self):
        admitted, reservation = self._started_returned_first()
        bal_before = self.store.allowance_balances(
            reservation["allowance_key"], reservation["window_key"])
        self.assertEqual(self.store.mediation_unresolved_reason("gen-md03-1"),
                         "unresolved_delivery")
        starts_before = self._starts_count()

        # Historical row-only fixture: arrival row, no arrival_recorded
        # event, no verified provenance reference.
        self._insert_arrival_row("req-md05-1")
        self._reopen()
        self._reopen()

        # Historical row retained for diagnosis, but exposure remains.
        self.assertIsNotNone(
            self.store.get_mediation_arrival("gen-md03-1", "req-md05-1"))
        self.assertEqual(self.store.mediation_unresolved_reason("gen-md03-1"),
                         "unresolved_delivery")

        # Consumers stay blocked with the exact reason; no new start.
        recovered = self._recover("cmd-md13-recover-1")
        self.assertEqual(self.store.mediation_unresolved_reason("gen-md03-1"),
                         "unresolved_delivery")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._begin(admitted, reservation, "req-md05-2", "cmd-md13-begin-2")
        self.assertEqual(ctx.exception.fields["reason"], "unresolved_delivery")
        self.assertEqual(self._starts_count(), starts_before)

        self._register("gen-md03-1", "req-md13-3", "cmd-md13-reg-3")
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.allocate_mediation_request(
                self.actor("os:olga"), "cmd-md13-alloc-3",
                {"generation_id": "gen-md03-1", "request_id": "req-md13-3",
                 "product_id": "factorist"}, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "unresolved_delivery")

        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.close_mediation_generation(
                self.actor("os:olga"), "cmd-md13-close",
                {"generation_id": "gen-md03-1", "product_id": "factorist"}, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "unresolved_delivery")

        # No debit/settlement/slot side effects from the blocked attempts.
        self.assertEqual(self.store._conn.execute(
            "SELECT COUNT(*) FROM mediation_settlements").fetchone()[0], 0)
        self.assertEqual(self.store.allowance_balances(
            reservation["allowance_key"], reservation["window_key"]), bal_before)
        self.assertEqual(
            self.store.get_mediation_request("gen-md03-1", "req-md05-2")["state"],
            "allocated")
        self.assertEqual(recovered["recovered"], [])

    def test_ordered_event_without_provenance_reference_keeps_unresolved(self):
        admitted, reservation = self._started_returned_first()
        self._insert_arrival_row("req-md05-1")
        # Ordered arrival_recorded event, still no verified reference.
        conn = self.store._conn
        seq = conn.execute(
            "SELECT COALESCE(MAX(seq),0)+1 FROM mediation_events"
            " WHERE generation_id='gen-md03-1'").fetchone()[0]
        conn.execute(
            "INSERT INTO mediation_events (generation_id, request_id, seq, event_kind,"
            " reason_code, payload_digest, actor_id, grant_id, command_id, created_at)"
            " VALUES ('gen-md03-1','req-md05-1',?,'arrival_recorded',NULL,'hist',"
            "'olga','grant-olga','cmd-md13-hist',?)", (seq, NOW))
        conn.commit()
        self._reopen()
        self.assertEqual(self.store.mediation_unresolved_reason("gen-md03-1"),
                         "unresolved_delivery")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._begin(admitted, reservation, "req-md05-2", "cmd-md13-begin-2")
        self.assertEqual(ctx.exception.fields["reason"], "unresolved_delivery")

    def test_verified_delayed_arrival_resolves_only_matching_delivery(self):
        admitted, reservation = self._started_returned_first()
        self.assertEqual(self.store.mediation_unresolved_reason("gen-md03-1"),
                         "unresolved_delivery")
        self._arrive("req-md05-1", "cmd-md13-arrive-1")
        self.assertIsNone(self.store.mediation_unresolved_reason("gen-md03-1"))
        started = self._begin(admitted, reservation, "req-md05-2", "cmd-md13-begin-2")
        self.assertEqual(started["state"], "active")

    def test_provenance_loss_reblocks_delivery_resolution(self):
        admitted, reservation = self._started_returned_first()
        self._arrive("req-md05-1", "cmd-md13-arrive-1")
        self.assertIsNone(self.store.mediation_unresolved_reason("gen-md03-1"))
        # Point-of-use: resolver can no longer verify the arrival fact
        # (route/billing facts intentionally retained).
        self.evidence_resolver._facts[:] = [
            f for f in self.evidence_resolver._facts
            if not (f.get("kind") == "mediation_arrival"
                    and f.get("source_id") == "arrival-req-md05-1")]
        if hasattr(self.evidence_resolver, "_md11_loaded"):
            self.evidence_resolver._md11_loaded.clear()
        self.assertEqual(self.store.mediation_unresolved_reason("gen-md03-1"),
                         "unresolved_delivery")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._begin(admitted, reservation, "req-md05-2", "cmd-md13-begin-2")
        self.assertEqual(ctx.exception.fields["reason"], "unresolved_delivery")

    def test_confirmed_arrival_without_return_keeps_crash_exposure(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        self._begin(admitted, reservation, "req-md05-1", "cmd-md13-begin-1")
        self._arrive("req-md05-1", "cmd-md13-arrive-1")
        self.assertEqual(self.store.mediation_unresolved_reason("gen-md03-1"),
                         "unresolved_exposure")

    def test_resume_blocked_while_row_only_arrival_unresolved(self):
        admitted, reservation = self._started_returned_first()
        self._insert_arrival_row("req-md05-1")
        self._stop("product_pause", "cmd-md13-stop")
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.resume_mediation_generation(
                self.actor("os:olga"), "cmd-md13-resume",
                {"generation_id": "gen-md03-1", "product_id": "factorist",
                 "clears": "product_pause"}, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "unresolved_delivery")
        self.assertEqual(self.store.mediation_active_stops("gen-md03-1"),
                         ["product_pause"])

    def test_future_observed_arrival_evidence_keeps_unresolved(self):
        # Iceman R1 blocker: resolver cutoff must apply at consumers --
        # a matching fact observed after command now is stale evidence.
        import hashlib as _hl

        def _d(label):
            return _hl.sha256(label.encode()).hexdigest()

        admitted, reservation = self._started_returned_first()
        future = "2099-01-01T00:00:00Z"
        conn = self.store._conn
        conn.execute(
            "INSERT INTO mediation_arrivals (arrival_id, generation_id, request_id,"
            " endpoint_id, endpoint_digest, observed_at, arrival_ref, command_id,"
            " created_by, grant_id, created_at)"
            " VALUES ('arr-future-md13', 'gen-md03-1', 'req-md05-1',"
            " 'endpoint-synthetic-1', ?, '2099-01-01T00:00:00.000000Z',"
            " 'arrival-future-md13', 'cmd-historical', 'olga', 'grant-olga', ?)",
            (_d("endpoint-req-md05-1"), NOW))
        seq = conn.execute(
            "SELECT COALESCE(MAX(seq),0)+1 FROM mediation_events"
            " WHERE generation_id='gen-md03-1'").fetchone()[0]
        conn.execute(
            "INSERT INTO mediation_events (generation_id, request_id, seq, event_kind,"
            " reason_code, payload_digest, actor_id, grant_id, command_id, created_at)"
            " VALUES ('gen-md03-1','req-md05-1',?,'arrival_recorded',NULL,'hist',"
            "'olga','grant-olga','cmd-md13-hist-future',?)", (seq, NOW))
        conn.commit()
        self.evidence_resolver.load({
            "kind": "mediation_arrival",
            "scope": {"product_id": "factorist", "plan_id": self.plan_id},
            "subject": {}, "source_authority": "synthetic_endpoint",
            "source_id": "arrival-future-md13", "source_revision": "1",
            "source_content_digest": _d("arrival-future-md13"),
            "row_locator": "synthetic:arrival:future-md13",
            "normalized_row_digest": _d("arrival-future-md13-norm"),
            "observed_at": future,
            "fields": {"generation_id": "gen-md03-1", "request_id": "req-md05-1",
                       "endpoint_id": "endpoint-synthetic-1",
                       "endpoint_digest": _d("endpoint-req-md05-1")},
        })
        # Consumer (begin) applies the cutoff: still blocked.
        with self.assertRaises(AdmissionDenied) as ctx:
            self._begin(admitted, reservation, "req-md05-2", "cmd-md13-begin-2")
        self.assertEqual(ctx.exception.fields["reason"], "unresolved_delivery")
        self.assertEqual(self._starts_count(), 1)


if __name__ == "__main__":
    unittest.main()
