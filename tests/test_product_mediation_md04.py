"""P12-MD04 (#201): atomic mediation slot allocation (offline, synthetic).

One write transaction per allocation: authorization/generation/stop/
policy/expiry revalidation, every reserved window balance, idempotency,
allocation and the single warning event commit together or not at all.
Send-start remains a separate marker. Synthetic policy in these tests:
denominator (cap) 100, warning at slot 80, slot 101 never issued.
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
from test_product_mediation_md02 import EXPIRES, MediationLedgerTest  # noqa: E402
from test_product_verification import NOW  # noqa: E402


class MediationAllocationTest(MediationLedgerTest):
    def _allocate(self, generation_id, request_id, command_id, store=None, now=NOW):
        return (store or self.store).allocate_mediation_request(
            self.actor("os:olga"), command_id,
            {"generation_id": generation_id, "request_id": request_id,
             "product_id": "factorist"},
            now,
        )

    def _register_and_allocate(self, idx, store=None):
        rid = f"req-md04-{idx}"
        self._register("gen-md02-1", rid, f"cmd-md04-reg-{idx}")
        return self._allocate("gen-md02-1", rid, f"cmd-md04-alloc-{idx}", store=store)

    def test_allocate_100_warning_once_slot101_refused(self):
        self._amend_and_approve(self._policy(self._two_windows()))
        admitted, reservation = self._admitted()
        self._open(admitted, reservation)
        warnings = []
        for idx in range(1, 101):
            result = self._register_and_allocate(idx)
            self.assertEqual(result["slot"], idx)
            self.assertEqual(result["state"], "allocated")
            if result["warning_emitted"]:
                warnings.append(idx)
        self.assertEqual(warnings, [80])
        warning_events = [
            e for e in self.store.list_mediation_events("gen-md02-1")
            if e["event_kind"] == "slot_warning_emitted"
        ]
        self.assertEqual(len(warning_events), 1)
        self.assertEqual(warning_events[0]["reason_code"], "warning_threshold")

        self._register("gen-md02-1", "req-md04-101", "cmd-md04-reg-101")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._allocate("gen-md02-1", "req-md04-101", "cmd-md04-alloc-101")
        self.assertEqual(ctx.exception.fields["reason"], "cap_exhausted")
        self.assertEqual(
            self.store.get_mediation_request("gen-md02-1", "req-md04-101")["state"],
            "registered",
        )
        allocated = [
            r for r in self.store.list_mediation_requests("gen-md02-1")
            if r["state"] == "allocated"
        ]
        self.assertEqual(len(allocated), 100)

    def test_allocate_replay_status_only_and_conflict_stops_trial(self):
        self._amend_and_approve(self._policy(self._two_windows()))
        admitted, reservation = self._admitted()
        self._open(admitted, reservation)
        self._register("gen-md02-1", "req-md04-1", "cmd-md04-reg-1")
        first = self._allocate("gen-md02-1", "req-md04-1", "cmd-md04-alloc-1")
        self.assertFalse(first["replayed"])
        events_after_first = len(self.store.list_mediation_events("gen-md02-1"))

        replay = self._allocate("gen-md02-1", "req-md04-1", "cmd-md04-alloc-1")
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["allocated_seq"], first["allocated_seq"])
        self.assertEqual(replay["state"], "allocated")
        self.assertEqual(len(self.store.list_mediation_events("gen-md02-1")), events_after_first)

        self._register("gen-md02-1", "req-md04-2", "cmd-md04-reg-2")
        with self.assertRaises(ChangedPayload):
            self._allocate("gen-md02-1", "req-md04-2", "cmd-md04-alloc-1")
        gen = self.store.get_mediation_generation("gen-md02-1")
        self.assertEqual(gen["state"], "stopped")
        stopped_events = [
            e for e in self.store.list_mediation_events("gen-md02-1")
            if e["event_kind"] == "generation_stopped"
        ]
        self.assertEqual(len(stopped_events), 1)
        with self.assertRaises(AdmissionDenied) as ctx:
            self._allocate("gen-md02-1", "req-md04-2", "cmd-md04-alloc-2")
        self.assertEqual(ctx.exception.fields["reason"], "mediation_generation_stopped")

    def test_race_for_last_slot_two_connections(self):
        self._amend_and_approve(self._policy(self._two_windows()))
        admitted, reservation = self._admitted()
        self._open(admitted, reservation)
        for idx in range(1, 100):
            self._register_and_allocate(idx)
        self._register("gen-md02-1", "req-md04-100a", "cmd-md04-reg-100a")
        self._register("gen-md02-1", "req-md04-100b", "cmd-md04-reg-100b")

        barrier = threading.Barrier(2)
        outcomes = []

        def worker(rid):
            store = RequestStore(self.db)
            try:
                barrier.wait(timeout=10)
                result = self._allocate(
                    "gen-md02-1", rid, f"cmd-md04-race-{rid}", store=store)
                outcomes.append(("ok", rid, result["slot"]))
            except AdmissionDenied as exc:
                outcomes.append(("denied", rid, exc.fields.get("reason")))
            finally:
                store.close()

        threads = [
            threading.Thread(target=worker, args=("req-md04-100a",)),
            threading.Thread(target=worker, args=("req-md04-100b",)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertFalse(any(t.is_alive() for t in threads))
        oks = [o for o in outcomes if o[0] == "ok"]
        denied = [o for o in outcomes if o[0] == "denied"]
        self.assertEqual(len(oks), 1, outcomes)
        self.assertEqual(oks[0][2], 100)
        self.assertEqual(len(denied), 1, outcomes)
        self.assertEqual(denied[0][2], "cap_exhausted")
        allocated = [
            r for r in self.store.list_mediation_requests("gen-md02-1")
            if r["state"] == "allocated"
        ]
        self.assertEqual(len(allocated), 100)

    def test_stale_paused_and_narrower_window_refusals(self):
        self._amend_and_approve(self._policy(self._two_windows()))
        admitted, reservation = self._admitted()
        self._open(admitted, reservation)
        self._register("gen-md02-1", "req-md04-1", "cmd-md04-reg-1")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._allocate("gen-md02-1", "req-md04-1", "cmd-md04-alloc-stale", now=EXPIRES)
        self.assertEqual(ctx.exception.fields["reason"], "stale_generation")
        self.assertEqual(
            self.store.get_mediation_request("gen-md02-1", "req-md04-1")["state"],
            "registered",
        )

        self.store.set_pause(
            self.actor("os:olga"), "cmd-md04-pause",
            {"product_id": "factorist", "paused": True}, NOW, reason="hold",
        )
        with self.assertRaises(AdmissionDenied) as ctx:
            self._allocate("gen-md02-1", "req-md04-1", "cmd-md04-alloc-paused")
        self.assertEqual(ctx.exception.fields["reason"], "paused")
        self.assertEqual(
            self.store.get_mediation_request("gen-md02-1", "req-md04-1")["state"],
            "registered",
        )

    def test_narrower_window_projection_refuses_second_slot(self):
        self._amend_and_approve(self._policy(self._two_windows()))
        admitted = self._admit(
            operation_id="op-md04-narrow", command_id="cmd-md04-admit-narrow",
            max_bound=1, evidence=self._evidence(value=0, other=99),
        )
        self.assertTrue(admitted["admitted"], admitted)
        from test_product_capacity_windows import KEY as CAP_KEY

        reservation = self.store.get_allowance_reservation(CAP_KEY, "op-md04-narrow")
        self._open(admitted, reservation)
        self._register("gen-md02-1", "req-md04-n1", "cmd-md04-reg-n1")
        first = self._allocate("gen-md02-1", "req-md04-n1", "cmd-md04-alloc-n1")
        self.assertEqual(first["slot"], 1)
        self._register("gen-md02-1", "req-md04-n2", "cmd-md04-reg-n2")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._allocate("gen-md02-1", "req-md04-n2", "cmd-md04-alloc-n2")
        self.assertEqual(ctx.exception.fields["reason"], "insufficient_capacity")
        self.assertEqual(
            self.store.get_mediation_request("gen-md02-1", "req-md04-n2")["state"],
            "registered",
        )

    def test_failure_before_commit_rolls_back_and_reopen_is_stable(self):
        self._amend_and_approve(self._policy(self._two_windows()))
        admitted, reservation = self._admitted()
        self._open(admitted, reservation)
        self._register("gen-md02-1", "req-md04-1", "cmd-md04-reg-1")
        events_before = len(self.store.list_mediation_events("gen-md02-1"))

        class Boom(Exception):
            pass

        self.store._fault_hook = (
            lambda point: (_ for _ in ()).throw(Boom("boom")) if point == "before_commit" else None
        )
        with self.assertRaises(Boom):
            self._allocate("gen-md02-1", "req-md04-1", "cmd-md04-alloc-1")
        self.assertEqual(
            self.store.get_mediation_request("gen-md02-1", "req-md04-1")["state"],
            "registered",
        )
        self.assertEqual(len(self.store.list_mediation_events("gen-md02-1")), events_before)

        self.store._fault_hook = lambda point: None
        result = self._allocate("gen-md02-1", "req-md04-1", "cmd-md04-alloc-1")
        self.assertEqual(result["slot"], 1)
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        self.assertEqual(
            reopened.get_mediation_request("gen-md02-1", "req-md04-1")["state"],
            "allocated",
        )
        events = reopened.list_mediation_events("gen-md02-1")
        self.assertEqual([e["seq"] for e in events], list(range(1, len(events) + 1)))
        self.assertEqual(
            sum(1 for e in events if e["event_kind"] == "request_allocated"), 1)

    def test_allocation_is_separate_from_activation(self):
        self._amend_and_approve(self._policy(self._two_windows()))
        admitted, reservation = self._admitted()
        self._open(admitted, reservation)
        self._register("gen-md02-1", "req-md04-1", "cmd-md04-reg-1")
        allocated = self._allocate("gen-md02-1", "req-md04-1", "cmd-md04-alloc-1")
        self.assertEqual(allocated["state"], "allocated")
        self.assertNotEqual(allocated["state"], "active")
        active = self._activate("gen-md02-1", "req-md04-1", "cmd-md04-act-1")
        self.assertEqual(active["state"], "active")
        kinds = [e["event_kind"] for e in self.store.list_mediation_events("gen-md02-1")]
        self.assertEqual(
            kinds,
            ["generation_opened", "request_registered", "request_allocated",
             "request_activated"],
        )


if __name__ == "__main__":
    unittest.main()
