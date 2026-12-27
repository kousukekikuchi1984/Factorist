"""P12-MD17 (#239): deterministic stop/send ordering evidence.

AST-MD-10: the free-running barrier race in MD05-AC1 legitimately
passes under both schedules, but the clean audit map cited only
stop-first observations, so a begin-first traced execution failed
validation. These tests force each legal ordering with explicit
threading.Event synchronization across separate store
connections (no sleeps, no fabricated outcomes), and the audit
map cites observations reached under each ordering plus an
unconditional observation for the free-running race method.
Synthetic only.
"""

from __future__ import annotations

import copy
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.mediation import MediationService  # noqa: E402
from factorist.store import AdmissionDenied, RequestStore  # noqa: E402
from tb_audit import traced_test_id_texts, validate_assertion_refs  # noqa: E402
from test_product_mediation_md05 import FakeSink, MediationDeliveryTest  # noqa: E402
from test_product_verification import NOW  # noqa: E402


class MediationDeterministicOrderingTest(MediationDeliveryTest):
    def _forced_order(self, first, admitted, reservation, sink):
        """Run stop/begin threads with the `first` operation committed
        (and signalled) strictly before the other is attempted."""
        # Built on the main thread: _begin_payload reads via the main
        # store connection, which workers must not touch.
        begin_payload = self._begin_payload(admitted, reservation, "req-md05-1")
        first_done = threading.Event()
        outcomes = {}
        errors = []

        def do_stop():
            store = RequestStore(self.db)
            try:
                if first == "begin":
                    first_done.wait(timeout=10)
                store.raise_mediation_stop(
                    self.actor("os:olga"), "cmd-md17-stop",
                    {"generation_id": "gen-md03-1", "product_id": "factorist",
                     "reason": "product_pause"}, NOW)
                outcomes["stop"] = "ok"
            except Exception as exc:  # recorded, never silent evidence
                import traceback as _tb; errors.append(("stop", _tb.format_exc()))
            finally:
                store.close()
                if first == "stop":
                    first_done.set()

        def do_begin():
            store = RequestStore(self.db)
            svc = MediationService(store, self.host_binding,
                                   resolver=self.evidence_resolver)
            try:
                if first == "stop":
                    first_done.wait(timeout=10)
                svc.begin_send(
                    self.actor("os:olga"), "cmd-md17-begin",
                    begin_payload, NOW)
                sink("req-md05-1")
                outcomes["begin"] = "ok"
            except AdmissionDenied as exc:
                outcomes["begin"] = exc.fields.get("reason")
            except Exception as exc:
                import traceback as _tb; errors.append(("begin", _tb.format_exc()))
            finally:
                store.close()
                if first == "begin":
                    first_done.set()

        threads = [threading.Thread(target=do_stop),
                   threading.Thread(target=do_begin)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(errors, [])
        return outcomes

    def _event_kinds(self):
        events = self.store.list_mediation_events("gen-md03-1")
        started = [e for e in events if e["event_kind"] == "send_started"]
        stops = [e for e in events if e["event_kind"] == "generation_stop_raised"]
        return started, stops

    def test_stop_first_forced_ordering_evidence(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        self._register_alloc(2)
        sink = FakeSink()
        outcomes = self._forced_order("stop", admitted, reservation, sink)
        self.assertEqual(outcomes["stop"], "ok")
        self.assertEqual(outcomes["begin"], "stop_active")
        started, stops = self._event_kinds()
        self.assertEqual(len(stops), 1)
        self.assertEqual(started, [])
        self.assertEqual(sink.count, 0)
        self.assertEqual(
            self.store.get_mediation_request("gen-md03-1", "req-md05-1")["state"],
            "allocated")

    def test_begin_first_forced_ordering_evidence(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        self._register_alloc(2)
        sink = FakeSink()
        outcomes = self._forced_order("begin", admitted, reservation, sink)
        self.assertEqual(outcomes["stop"], "ok")
        self.assertEqual(outcomes["begin"], "ok")
        started, stops = self._event_kinds()
        self.assertEqual(len(started), 1)
        self.assertEqual(len(stops), 1)
        self.assertLess(started[0]["seq"], stops[0]["seq"])
        self.assertEqual(sink.count, 1)
        # Subsequent unauthorized attempt denied; no duplicate crossing.
        with self.assertRaises(AdmissionDenied) as ctx:
            self._begin(admitted, reservation, "req-md05-2", "cmd-md17-begin-2")
        self.assertEqual(ctx.exception.fields["reason"], "stop_active")
        self.assertEqual(sink.count, 1)

    def test_removing_one_ordering_observation_rejected(self):
        # AC: corrupted evidence missing one ordering's observation
        # fails per-method binding for that ordering's method.
        stop_tid = ("tests.test_product_mediation_md17."
                    "MediationDeterministicOrderingTest."
                    "test_stop_first_forced_ordering_evidence")
        texts = {stop_tid: traced_test_id_texts(stop_tid)}
        entry = {
            "id": "MD05-AC1",
            "test_ids": [stop_tid],
            "assertion_refs": [
                'self.assertEqual(ctx.exception.fields["reason"], "stop_active")'],
        }
        problems = validate_assertion_refs([entry], texts)
        self.assertTrue(any(stop_tid in pr for pr in problems), problems)


if __name__ == "__main__":
    unittest.main()
