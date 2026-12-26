"""P12-MD08b (#212): ledger activity cannot mint a send permit.

Transition-table enforcement at the Store write boundary for the
MD02 bookkeeping primitive set_mediation_request_active. Reproduces
AST-MD-05 (register-only activation -> arrival -> settlement with
zero send-start evidence) and AST-MD-06 (deactivate rewind erasing
unresolved_delivery) on the MD07 baseline; both must now refuse
early with preserved state and no downstream effects.
"""

from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.store import AdmissionDenied, ChangedPayload, RequestStore  # noqa: E402
from test_product_mediation_md06 import MediationRecoveryTest  # noqa: E402
from test_product_verification import NOW  # noqa: E402


class MediationTransitionTableTest(MediationRecoveryTest):
    def _set_active(self, rid, command_id, active=True, store=None, generation_id="gen-md03-1"):
        return (store or self.store).set_mediation_request_active(
            self.actor("os:olga"), command_id,
            {"generation_id": generation_id, "request_id": rid,
             "product_id": "factorist"}, NOW, active=active)

    def test_ast_md05_register_only_cannot_activate_arrive_or_settle(self):
        self._open_gen()
        self.store.register_mediation_request(
            self.actor("os:olga"), "cmd-md08-reg",
            {"generation_id": "gen-md03-1", "request_id": "req-md08",
             "product_id": "factorist"}, NOW)
        with self.assertRaises(AdmissionDenied) as ctx:
            self._set_active("req-md08", "cmd-md08-fake-activate")
        self.assertEqual(ctx.exception.fields["reason"],
                         "mediation_activation_requires_allocation")
        self.assertEqual(
            self.store.get_mediation_request("gen-md03-1", "req-md08")["state"],
            "registered")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._arrive("req-md08", "cmd-md08-arrive")
        self.assertEqual(ctx.exception.fields["reason"], "not_started")
        self._fact("req-md08", "bill-md08", "cmd-md08-fact")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._reconcile("req-md08", "cmd-md08-reconcile")
        self.assertEqual(ctx.exception.fields["reason"], "billing_without_arrival")
        self.assertIsNone(self.store.get_mediation_settlement("gen-md03-1", "req-md08"))
        self.assertIsNone(self.store.get_mediation_arrival("gen-md03-1", "req-md08"))
        kinds = [e["event_kind"] for e in self.store.list_mediation_events("gen-md03-1")]
        self.assertEqual(kinds, ["generation_opened", "request_registered",
                                 "billing_fact_recorded"])

    def test_ast_md06_deactivate_cannot_rewind_returned_unresolved(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        self._register_alloc(2)
        self._begin(admitted, reservation, "req-md05-1", "cmd-md08-begin-1")
        self._complete("req-md05-1", "cmd-md08-complete-1")
        self.assertEqual(self.store.mediation_unresolved_reason("gen-md03-1"),
                         "unresolved_delivery")

        with self.assertRaises(AdmissionDenied) as ctx:
            self._set_active("req-md05-1", "cmd-md08-rewind", active=False)
        self.assertEqual(ctx.exception.fields["reason"], "mediation_rewind_refused")
        self.assertEqual(
            self.store.get_mediation_request("gen-md03-1", "req-md05-1")["state"],
            "returned")
        self.assertEqual(self.store.mediation_unresolved_reason("gen-md03-1"),
                         "unresolved_delivery")

        self._reopen()
        self.assertEqual(self.store.mediation_unresolved_reason("gen-md03-1"),
                         "unresolved_delivery")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._begin(admitted, reservation, "req-md05-2", "cmd-md08-begin-2")
        self.assertEqual(ctx.exception.fields["reason"], "unresolved_delivery")
        starts = [e for e in self.store.list_mediation_events("gen-md03-1")
                  if e["event_kind"] == "send_started"]
        self.assertEqual(len(starts), 1, "zero extra starts after refused rewind")

    def test_control_without_reset_retains_unresolved_delivery(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        self._begin(admitted, reservation, "req-md05-1", "cmd-md08c-begin-1")
        self._complete("req-md05-1", "cmd-md08c-complete-1")
        self.assertEqual(self.store.mediation_unresolved_reason("gen-md03-1"),
                         "unresolved_delivery")
        self._register("gen-md03-1", "req-md08-next", "cmd-md08c-reg-next")
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.allocate_mediation_request(
                self.actor("os:olga"), "cmd-md08c-alloc-next",
                {"generation_id": "gen-md03-1", "request_id": "req-md08-next",
                 "product_id": "factorist"}, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "unresolved_delivery")

    def test_terminal_states_cannot_be_revived_by_bookkeeping(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        self._begin(admitted, reservation, "req-md05-1", "cmd-md08t-begin-1")
        self._arrive("req-md05-1", "cmd-md08t-arrive-1")
        self._complete("req-md05-1", "cmd-md08t-complete-1")
        self._fact("req-md05-1", "bill-md08t", "cmd-md08t-fact-1")
        self._reconcile("req-md05-1", "cmd-md08t-reconcile-1")
        self.assertEqual(
            self.store.get_mediation_request("gen-md03-1", "req-md05-1")["state"],
            "billed")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._set_active("req-md05-1", "cmd-md08t-revive")
        self.assertEqual(ctx.exception.fields["reason"], "mediation_rewind_refused")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._set_active("req-md05-1", "cmd-md08t-rewind", active=False)
        self.assertEqual(ctx.exception.fields["reason"], "mediation_rewind_refused")
        self.assertEqual(
            self.store.get_mediation_request("gen-md03-1", "req-md05-1")["state"],
            "billed")

    def test_allocated_activation_and_recorded_noops(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        # Deactivate on allocated is a recorded no-op (command consumed).
        noop = self._set_active("req-md05-1", "cmd-md08-noop", active=False)
        self.assertFalse(noop["replayed"])
        self.assertEqual(noop["state"], "allocated")
        replay = self._set_active("req-md05-1", "cmd-md08-noop", active=False)
        self.assertTrue(replay["replayed"])
        with self.assertRaises(ChangedPayload):
            self._set_active("req-md05-1", "cmd-md08-noop", active=True)
        # A slot is not permission to send: bookkeeping activation
        # from allocated is refused (no send_started minted).
        with self.assertRaises(AdmissionDenied) as ctx:
            self._set_active("req-md05-1", "cmd-md08-act")
        self.assertEqual(ctx.exception.fields["reason"],
                         "mediation_activation_not_authorized")
        self.assertEqual(
            self.store.get_mediation_request("gen-md03-1", "req-md05-1")["state"],
            "allocated")
        # The legitimate protected path (begin) still starts it.
        began = self._begin(admitted, reservation, "req-md05-1", "cmd-md08-begin")
        self.assertEqual(began["state"], "active")
        started = [e for e in self.store.list_mediation_events("gen-md03-1")
                   if e["event_kind"] == "send_started"]
        self.assertEqual(len(started), 1)
        # Deactivating the started request is a refused rewind.
        with self.assertRaises(AdmissionDenied) as ctx:
            self._set_active("req-md05-1", "cmd-md08-deact", active=False)
        self.assertEqual(ctx.exception.fields["reason"], "mediation_rewind_refused")

    def test_competing_connections_one_activation_and_replay(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        self._register_alloc(2)
        barrier = threading.Barrier(2)
        outcomes = []

        def worker(rid):
            store = RequestStore(self.db)
            try:
                barrier.wait(timeout=10)
                # Bookkeeping activation can no longer mint active;
                # the race is run through the protected begin path.
                result = store.begin_mediation_send(
                    self.actor("os:olga"), f"cmd-md08-race-{rid}",
                    {"generation_id": "gen-md03-1", "request_id": rid,
                     "product_id": "factorist"}, NOW)
                outcomes.append(("ok", rid, result["state"]))
            except AdmissionDenied as exc:
                outcomes.append(("denied", rid, exc.fields.get("reason")))
            finally:
                store.close()

        threads = [threading.Thread(target=worker, args=(r,))
                   for r in ("req-md05-1", "req-md05-2")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertFalse(any(t.is_alive() for t in threads))
        oks = [o for o in outcomes if o[0] == "ok"]
        self.assertEqual(len(oks), 1, outcomes)
        denied = [o for o in outcomes if o[0] == "denied"]
        self.assertEqual(len(denied), 1, outcomes)
        self.assertEqual(denied[0][2], "unresolved_exposure")
        winner = oks[0][1]
        replay = self.store.begin_mediation_send(
            self.actor("os:olga"), f"cmd-md08-race-{winner}",
            {"generation_id": "gen-md03-1", "request_id": winner,
             "product_id": "factorist"}, NOW)
        self.assertTrue(replay["replayed"])
        events = self.store.list_mediation_events("gen-md03-1")
        self.assertEqual([e["seq"] for e in events], list(range(1, len(events) + 1)))

    def test_stale_generation_and_cross_principal_activation_refused(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.set_mediation_request_active(
                self.actor("os:olga"), "cmd-md08-stale",
                {"generation_id": "gen-md03-1", "request_id": "req-md05-1",
                 "product_id": "factorist"}, "2029-01-01T00:00:00Z", active=True)
        self.assertEqual(ctx.exception.fields["reason"], "stale_generation")

        other = RequestStore(self.db)
        self.addCleanup(other.close)
        with self.assertRaises(Exception):
            other.set_mediation_request_active(
                self.actor("os:ivan"), "cmd-md08-cross",
                {"generation_id": "gen-md03-1", "request_id": "req-md05-1",
                 "product_id": "factorist"}, NOW, active=True)
        self.assertEqual(
            self.store.get_mediation_request("gen-md03-1", "req-md05-1")["state"],
            "allocated")


if __name__ == "__main__":
    unittest.main()
