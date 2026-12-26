"""P12-MD10 (#214): durable unresolved exposure across labels/recovery.

Exposure is derived from scoped durable events (send_started,
sender_returned, arrival rows, verified release), never from the
mutable state label alone. Historical returned-to-registered rows
(pre-fix rewind products) stay blocked after two reopens and
recovery scans; delayed arrival resolves only the matching
request's delivery uncertainty.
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


class MediationDurableExposureTest(MediationSendStartEvidenceTest):
    def test_returned_to_registered_rewind_row_stays_blocked_after_reopens(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        self._register_alloc(2)
        self._begin(admitted, reservation, "req-md05-1", "cmd-md10-begin-1")
        self._complete("req-md05-1", "cmd-md10-complete-1")
        self.assertEqual(self.store.mediation_unresolved_reason("gen-md03-1"),
                         "unresolved_delivery")

        # Pre-fix rewind product: label reset to registered (historical row).
        self.store._conn.execute(
            "UPDATE mediation_requests SET state = 'registered'"
            " WHERE generation_id = 'gen-md03-1' AND request_id = 'req-md05-1'")

        self._reopen()
        self.assertEqual(self.store.mediation_unresolved_reason("gen-md03-1"),
                         "unresolved_delivery")
        recovered = self._recover("cmd-md10-recover-1")
        self.assertEqual(recovered["recovered"], [])
        self._register("gen-md03-1", "req-md10-3", "cmd-md10-reg-3")
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.allocate_mediation_request(
                self.actor("os:olga"), "cmd-md10-alloc-3",
                {"generation_id": "gen-md03-1", "request_id": "req-md10-3",
                 "product_id": "factorist"}, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "unresolved_delivery")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._begin(admitted, reservation, "req-md05-2", "cmd-md10-begin-2")
        self.assertEqual(ctx.exception.fields["reason"], "unresolved_delivery")

        self._stop("product_pause", "cmd-md10-stop")
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.resume_mediation_generation(
                self.actor("os:olga"), "cmd-md10-resume",
                {"generation_id": "gen-md03-1", "product_id": "factorist",
                 "clears": "product_pause"}, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "unresolved_delivery")
        self.assertEqual(self.store.mediation_active_stops("gen-md03-1"),
                         ["product_pause"])

        self._reopen()
        self.assertEqual(self.store.mediation_unresolved_reason("gen-md03-1"),
                         "unresolved_delivery")
        starts = [e for e in self.store.list_mediation_events("gen-md03-1")
                  if e["event_kind"] == "send_started"]
        self.assertEqual(len(starts), 1, "zero additional starts while blocked")

    def test_delayed_arrival_resolves_only_matching_delivery(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        self._begin(admitted, reservation, "req-md05-1", "cmd-md10-begin-1")
        self._complete("req-md05-1", "cmd-md10-complete-1")

        # Second historical returned request (events inserted directly).
        self._register("gen-md03-1", "req-md10-hist", "cmd-md10-reg-hist")
        conn = self.store._conn
        base_seq = conn.execute(
            "SELECT COALESCE(MAX(seq),0) FROM mediation_events"
            " WHERE generation_id='gen-md03-1'").fetchone()[0]
        for offset, kind in ((1, "send_started"), (2, "sender_returned")):
            conn.execute(
                "INSERT INTO mediation_events (generation_id, request_id, seq, event_kind,"
                " reason_code, payload_digest, actor_id, grant_id, command_id, created_at)"
                " VALUES ('gen-md03-1', 'req-md10-hist', ?, ?, NULL, 'hist',"
                " 'olga', 'grant-olga', 'cmd-hist', ?)",
                (base_seq + offset, kind, NOW),
            )
        conn.execute(
            "UPDATE mediation_requests SET state='returned'"
            " WHERE generation_id='gen-md03-1' AND request_id='req-md10-hist'")

        self.assertEqual(self.store.mediation_unresolved_reason("gen-md03-1"),
                         "unresolved_delivery")
        # Delayed arrival for req1 resolves only req1; hist still blocks.
        self._arrive("req-md05-1", "cmd-md10-arrive-1")
        self.assertEqual(self.store.mediation_unresolved_reason("gen-md03-1"),
                         "unresolved_delivery")
        self._register("gen-md03-1", "req-md10-next", "cmd-md10-reg-next")
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.allocate_mediation_request(
                self.actor("os:olga"), "cmd-md10-alloc-next",
                {"generation_id": "gen-md03-1", "request_id": "req-md10-next",
                 "product_id": "factorist"}, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "unresolved_delivery")

        self._arrive("req-md10-hist", "cmd-md10-arrive-hist")
        self.assertIsNone(self.store.mediation_unresolved_reason("gen-md03-1"))

    def test_billed_without_return_stays_unresolved_exposure(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        self._begin(admitted, reservation, "req-md05-1", "cmd-md10-begin-1")
        self._arrive("req-md05-1", "cmd-md10-arrive-1")
        self._fact("req-md05-1", "bill-md10-1", "cmd-md10-fact-1")
        settled = self._reconcile("req-md05-1", "cmd-md10-reconcile-1")
        self.assertEqual(settled["billing_id"], "bill-md10-1")
        self.assertEqual(self.store.mediation_unresolved_reason("gen-md03-1"),
                         "unresolved_exposure")
        self._register("gen-md03-1", "req-md10-next", "cmd-md10-reg-next")
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.allocate_mediation_request(
                self.actor("os:olga"), "cmd-md10-alloc-next",
                {"generation_id": "gen-md03-1", "request_id": "req-md10-next",
                 "product_id": "factorist"}, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "unresolved_exposure")
        # Sender return (late complete from arrived/billed path is via
        # complete before reconcile in normal flow; here return event
        # cannot be appended post-billing, so exposure persists by design.)

    def test_release_contradicted_by_send_start_refused(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        self._begin(admitted, reservation, "req-md05-1", "cmd-md10-begin-1")
        self._complete("req-md05-1", "cmd-md10-complete-1")
        self._load_no_start_fact("req-md05-1")
        with self.assertRaises(AdmissionDenied) as ctx:
            self.service.release_request(
                self.actor("os:olga"), "cmd-md10-release-1",
                {"generation_id": "gen-md03-1", "request_id": "req-md05-1",
                 "product_id": "factorist", "proof_ref": "nostart-req-md05-1"}, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "contradictory_evidence")
        self.assertEqual(
            self.store.get_mediation_request("gen-md03-1", "req-md05-1")["state"],
            "returned")

    def test_replayed_allocate_while_unresolved_starts_nothing(self):
        admitted, reservation = self._open_gen()
        first = self._register_alloc(1)
        self._begin(admitted, reservation, "req-md05-1", "cmd-md10-begin-1")
        self._complete("req-md05-1", "cmd-md10-complete-1")
        self.assertEqual(self.store.mediation_unresolved_reason("gen-md03-1"),
                         "unresolved_delivery")
        replay = self.store.allocate_mediation_request(
            self.actor("os:olga"), "cmd-md05-alloc-1",
            {"generation_id": "gen-md03-1", "request_id": "req-md05-1",
             "product_id": "factorist"}, NOW)
        self.assertTrue(replay["replayed"])
        starts = [e for e in self.store.list_mediation_events("gen-md03-1")
                  if e["event_kind"] == "send_started"]
        self.assertEqual(len(starts), 1)
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.close_mediation_generation(
                self.actor("os:olga"), "cmd-md10-close",
                {"generation_id": "gen-md03-1", "product_id": "factorist"}, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "unresolved_delivery")

    def test_forged_released_label_does_not_clear_exposure(self):
        # Iceman R2 B1: bare 'released' label without durable
        # nonstart_released event must not clear exposure.
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        self._begin(admitted, reservation, "req-md05-1", "cmd-md10r-begin-1")
        self.store._conn.execute(
            "UPDATE mediation_requests SET state = 'released'"
            " WHERE generation_id = 'gen-md03-1' AND request_id = 'req-md05-1'")
        self.assertEqual(self.store.mediation_unresolved_reason("gen-md03-1"),
                         "unresolved_exposure")
        self._register("gen-md03-1", "req-md10-next", "cmd-md10r-reg-next")
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.allocate_mediation_request(
                self.actor("os:olga"), "cmd-md10r-alloc-next",
                {"generation_id": "gen-md03-1", "request_id": "req-md10-next",
                 "product_id": "factorist"}, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "unresolved_exposure")

    def test_legitimate_verified_release_still_resolves(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        self._load_no_start_fact("req-md05-1")
        released = self.service.release_request(
            self.actor("os:olga"), "cmd-md10r-release-ok",
            {"generation_id": "gen-md03-1", "request_id": "req-md05-1",
             "product_id": "factorist", "proof_ref": "nostart-req-md05-1"}, NOW)
        self.assertEqual(released["state"], "released")
        self.assertIsNone(self.store.mediation_unresolved_reason("gen-md03-1"))
        nxt = self._register_alloc(2)
        self.assertEqual(nxt["state"], "allocated")

    def test_settled_rewind_cannot_reauthorize_send_or_allocation(self):
        # Iceman R2 B2: billed row rewound to allocated/registered
        # must not be re-sent or re-allocated.
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        self._begin(admitted, reservation, "req-md05-1", "cmd-md10s-begin-1")
        self._arrive("req-md05-1", "cmd-md10s-arrive-1")
        self._complete("req-md05-1", "cmd-md10s-complete-1")
        self._fact("req-md05-1", "bill-md10s", "cmd-md10s-fact-1")
        self._reconcile("req-md05-1", "cmd-md10s-reconcile-1")
        self.assertEqual(
            self.store.get_mediation_request("gen-md03-1", "req-md05-1")["state"],
            "billed")

        self.store._conn.execute(
            "UPDATE mediation_requests SET state = 'allocated'"
            " WHERE generation_id = 'gen-md03-1' AND request_id = 'req-md05-1'")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._begin(admitted, reservation, "req-md05-1", "cmd-md10s-begin-2")
        self.assertEqual(ctx.exception.fields["reason"], "already_settled")

        self.store._conn.execute(
            "UPDATE mediation_requests SET state = 'registered'"
            " WHERE generation_id = 'gen-md03-1' AND request_id = 'req-md05-1'")
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.allocate_mediation_request(
                self.actor("os:olga"), "cmd-md10s-alloc-2",
                {"generation_id": "gen-md03-1", "request_id": "req-md05-1",
                 "product_id": "factorist"}, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "already_settled")
        starts = [e for e in self.store.list_mediation_events("gen-md03-1")
                  if e["event_kind"] == "send_started"]
        self.assertEqual(len(starts), 1, "zero extra starts after settled rewind")

    def test_release_contradicted_by_return_evidence_refused(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        self._begin(admitted, reservation, "req-md05-1", "cmd-md10x-begin-1")
        self._complete("req-md05-1", "cmd-md10x-complete-1")
        self._load_no_start_fact("req-md05-1")
        with self.assertRaises(AdmissionDenied) as ctx:
            self.service.release_request(
                self.actor("os:olga"), "cmd-md10x-release",
                {"generation_id": "gen-md03-1", "request_id": "req-md05-1",
                 "product_id": "factorist", "proof_ref": "nostart-req-md05-1"}, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "contradictory_evidence")


if __name__ == "__main__":
    unittest.main()
