"""P12-MD05 (#202): serialized mediated delivery (offline, synthetic).

Deterministic stop-first/send-first schedules and barrier races on
separate connections; send-start marker serialized with stop;
101 sequential submissions yield 100 independent arrivals and one
warning; authorized latch-only resume launches nothing and clears
no independent stop. Host-owned synthetic sink only.
"""

from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.mediation import MediationService  # noqa: E402
from factorist.store import AdmissionDenied, RequestStore  # noqa: E402
from test_product_fanout_capability import FakeSink  # noqa: E402
from test_product_mediation_md02 import EXPIRES  # noqa: E402
from test_product_mediation_md03 import MediationOpenTest  # noqa: E402
from test_product_verification import NOW  # noqa: E402


class MediationDeliveryTest(MediationOpenTest):
    def _preload_arrival_fact(self, rid, endpoint_digest=None):
        import hashlib as _hl

        loaded = getattr(self.evidence_resolver, "_md11_loaded", None)
        if loaded is None:
            loaded = set()
            self.evidence_resolver._md11_loaded = loaded
        key = (f"arrival-{rid}", endpoint_digest or _hl.sha256(f"endpoint-{rid}".encode()).hexdigest())
        if key in loaded:
            return
        loaded.add(key)
        self.evidence_resolver.load({
            "kind": "mediation_arrival",
            "scope": {"product_id": "factorist", "plan_id": self.plan_id},
            "subject": {},
            "source_authority": "synthetic_endpoint",
            "source_id": f"arrival-{rid}",
            "source_revision": "1",
            "source_content_digest": _hl.sha256(f"arrival-{rid}".encode()).hexdigest(),
            "row_locator": f"synthetic:arrival:{rid}",
            "normalized_row_digest": _hl.sha256(f"arrival-norm-{rid}".encode()).hexdigest(),
            "observed_at": NOW,
            "fields": {"generation_id": "gen-md03-1", "request_id": rid,
                       "endpoint_id": "endpoint-synthetic-1",
                       "endpoint_digest": endpoint_digest or _hl.sha256(f"endpoint-{rid}".encode()).hexdigest()},
        })

    def _open_gen(self):
        admitted, reservation = self._setup_admitted()
        self._load_fact()
        result = self.service.open_generation(
            self.actor("os:olga"), "cmd-md05-open",
            self._payload(admitted, reservation), NOW)
        self.assertEqual(result["state"], "open")
        return admitted, reservation

    def _begin_payload(self, admitted, reservation, request_id):
        base = self._payload(admitted, reservation)
        return {
            "generation_id": "gen-md03-1",
            "request_id": request_id,
            "product_id": "factorist",
            "destination_id": base["destination_id"],
            "destination_digest": base["destination_digest"],
            "model_id": base["model_id"],
            "model_variant": base["model_variant"],
            "account_ref": base["account_ref"],
            "binding_ref": base["binding_ref"],
        }

    def _register_alloc(self, idx, store=None):
        rid = f"req-md05-{idx}"
        store = store or self.store
        store.register_mediation_request(
            self.actor("os:olga"), f"cmd-md05-reg-{idx}",
            {"generation_id": "gen-md03-1", "request_id": rid,
             "product_id": "factorist"}, NOW)
        return store.allocate_mediation_request(
            self.actor("os:olga"), f"cmd-md05-alloc-{idx}",
            {"generation_id": "gen-md03-1", "request_id": rid,
             "product_id": "factorist"}, NOW)

    def _begin(self, admitted, reservation, rid, command_id, service=None, now=NOW, store=None):
        svc = service or self.service
        return svc.begin_send(
            self.actor("os:olga"), command_id,
            self._begin_payload(admitted, reservation, rid), now)

    def _complete(self, rid, command_id, store=None):
        return (store or self.store).complete_mediation_send(
            self.actor("os:olga"), command_id,
            {"generation_id": "gen-md03-1", "request_id": rid,
             "product_id": "factorist"}, NOW)

    def _stop(self, reason, command_id, store=None):
        return (store or self.store).raise_mediation_stop(
            self.actor("os:olga"), command_id,
            {"generation_id": "gen-md03-1", "product_id": "factorist",
             "reason": reason}, NOW)

    def test_stop_first_zero_arrivals(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        sink = FakeSink()
        other = RequestStore(self.db)
        self.addCleanup(other.close)
        self._stop("product_pause", "cmd-md05-stop", store=other)
        other_service = MediationService(other, self.host_binding, resolver=self.evidence_resolver)
        with self.assertRaises(AdmissionDenied) as ctx:
            self._begin(admitted, reservation, "req-md05-1", "cmd-md05-begin-1",
                        service=other_service)
        self.assertEqual(ctx.exception.fields["reason"], "stop_active")
        self.assertEqual(sink.count, 0)
        self.assertEqual(
            self.store.get_mediation_request("gen-md03-1", "req-md05-1")["state"],
            "allocated")

    def test_send_first_only_started_request_crosses(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        self._register_alloc(2)
        sink = FakeSink()
        began = self._begin(admitted, reservation, "req-md05-1", "cmd-md05-begin-1")
        self.assertEqual(began["state"], "active")
        self._stop("product_pause", "cmd-md05-stop")
        sink("req-md05-1")
        self._complete("req-md05-1", "cmd-md05-complete-1")
        self.assertEqual(sink.count, 1)
        with self.assertRaises(AdmissionDenied) as ctx:
            self._begin(admitted, reservation, "req-md05-2", "cmd-md05-begin-2")
        self.assertEqual(ctx.exception.fields["reason"], "stop_active")
        self.assertEqual(sink.count, 1)

    def test_stop_vs_begin_barrier_race_invariant(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        sink = FakeSink()
        barrier = threading.Barrier(2)
        outcomes = {}

        def do_stop():
            store = RequestStore(self.db)
            try:
                barrier.wait(timeout=10)
                store.raise_mediation_stop(
                    self.actor("os:olga"), "cmd-md05-race-stop",
                    {"generation_id": "gen-md03-1", "product_id": "factorist",
                     "reason": "product_pause"}, NOW)
                outcomes["stop"] = "ok"
            finally:
                store.close()

        begin_payload = self._begin_payload(admitted, reservation, "req-md05-1")

        def do_begin():
            store = RequestStore(self.db)
            svc = MediationService(store, self.host_binding, resolver=self.evidence_resolver)
            try:
                barrier.wait(timeout=10)
                svc.begin_send(
                    self.actor("os:olga"), "cmd-md05-race-begin",
                    begin_payload, NOW)
                outcomes["begin"] = "ok"
                sink("req-md05-1")
            except AdmissionDenied as exc:
                outcomes["begin"] = exc.fields.get("reason")
            finally:
                store.close()

        threads = [threading.Thread(target=do_stop), threading.Thread(target=do_begin)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertFalse(any(t.is_alive() for t in threads))
        events = self.store.list_mediation_events("gen-md03-1")
        started = [e for e in events if e["event_kind"] == "send_started"]
        stops = [e for e in events if e["event_kind"] == "generation_stop_raised"]
        self.assertEqual(len(stops), 1)
        if outcomes.get("begin") == "ok":
            self.assertEqual(len(started), 1)
            self.assertLess(started[0]["seq"], stops[0]["seq"])
            self.assertEqual(sink.count, 1)
        else:
            self.assertEqual(outcomes.get("begin"), "stop_active")
            self.assertEqual(started, [])
            self.assertEqual(sink.count, 0)

    def test_101_sequential_100_arrivals_one_warning(self):
        admitted, reservation = self._open_gen()
        sink = FakeSink()
        for idx in range(1, 101):
            self._register_alloc(idx)
            rid = f"req-md05-{idx}"
            began = self._begin(admitted, reservation, rid, f"cmd-md05-begin-{idx}")
            self.assertEqual(began["state"], "active")
            sink(rid)
            import hashlib as _hl

            self._preload_arrival_fact(rid, endpoint_digest=_hl.sha256(rid.encode()).hexdigest())
            self.store.record_mediation_arrival(
                self.actor("os:olga"), f"cmd-md05-arrive-{idx}",
                {"generation_id": "gen-md03-1", "request_id": rid,
                 "product_id": "factorist", "endpoint_id": "endpoint-synthetic-1",
                 "arrival_ref": f"arrival-{rid}",
                 "endpoint_digest": _hl.sha256(rid.encode()).hexdigest()}, NOW)
            done = self._complete(rid, f"cmd-md05-complete-{idx}")
            self.assertEqual(done["state"], "returned")
        self.assertEqual(sink.count, 100)
        warnings = [
            e for e in self.store.list_mediation_events("gen-md03-1")
            if e["event_kind"] == "slot_warning_emitted"
        ]
        self.assertEqual(len(warnings), 1)
        self.store.register_mediation_request(
            self.actor("os:olga"), "cmd-md05-reg-101",
            {"generation_id": "gen-md03-1", "request_id": "req-md05-101",
             "product_id": "factorist"}, NOW)
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.allocate_mediation_request(
                self.actor("os:olga"), "cmd-md05-alloc-101",
                {"generation_id": "gen-md03-1", "request_id": "req-md05-101",
                 "product_id": "factorist"}, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "cap_exhausted")
        self.assertEqual(sink.count, 100)

    def test_from_99_concurrent_begin_at_most_one_more_arrival(self):
        admitted, reservation = self._open_gen()
        sink = FakeSink()
        for idx in range(1, 100):
            self._register_alloc(idx)
        self._register_alloc(100)
        barrier = threading.Barrier(2)
        outcomes = []

        begin_payload = self._begin_payload(admitted, reservation, "req-md05-100")

        def worker(slot):
            store = RequestStore(self.db)
            svc = MediationService(store, self.host_binding, resolver=self.evidence_resolver)
            try:
                barrier.wait(timeout=10)
                svc.begin_send(
                    self.actor("os:olga"), f"cmd-md05-race100-{slot}",
                    begin_payload, NOW)
                outcomes.append(("ok", slot))
            except AdmissionDenied as exc:
                outcomes.append(("denied", slot, exc.fields.get("reason")))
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
        sink("req-md05-100")
        done = self._complete("req-md05-100", "cmd-md05-complete-100")
        self.assertEqual(done["state"], "returned")
        self.assertEqual(sink.count, 1)

    def test_resume_latch_only_distinct_stops_no_launch(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        sink = FakeSink()
        before_calls = self.fake.calls
        self._stop("pause_a", "cmd-md05-stop-a")
        self._stop("pause_b", "cmd-md05-stop-b")
        self.assertEqual(self.store.mediation_active_stops("gen-md03-1"),
                         ["pause_a", "pause_b"])

        with self.assertRaises(AdmissionDenied) as ctx:
            self._begin(admitted, reservation, "req-md05-1", "cmd-md05-begin-x")
        self.assertEqual(ctx.exception.fields["reason"], "stop_active")

        resumed_a = self.store.resume_mediation_generation(
            self.actor("os:olga"), "cmd-md05-resume-a",
            {"generation_id": "gen-md03-1", "product_id": "factorist",
             "clears": "pause_a"}, NOW)
        self.assertEqual(resumed_a["state"], "stopped")
        self.assertEqual(self.store.mediation_active_stops("gen-md03-1"), ["pause_b"])
        self.assertEqual(
            self.store.get_mediation_request("gen-md03-1", "req-md05-1")["state"],
            "allocated")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._begin(admitted, reservation, "req-md05-1", "cmd-md05-begin-y")
        self.assertEqual(ctx.exception.fields["reason"], "stop_active")

        resumed_b = self.store.resume_mediation_generation(
            self.actor("os:olga"), "cmd-md05-resume-b",
            {"generation_id": "gen-md03-1", "product_id": "factorist",
             "clears": "pause_b"}, NOW)
        self.assertEqual(resumed_b["state"], "open")
        self.assertEqual(self.fake.calls, before_calls)
        self.assertEqual(sink.count, 0)
        began = self._begin(admitted, reservation, "req-md05-1", "cmd-md05-begin-z")
        self.assertEqual(began["state"], "active")

    def test_expired_duplicate_and_bypass_refused(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        # Expired at the store boundary (exclusive expiry).
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.begin_mediation_send(
                self.actor("os:olga"), "cmd-md05-begin-expired",
                {"generation_id": "gen-md03-1", "request_id": "req-md05-1",
                 "product_id": "factorist"}, EXPIRES)
        self.assertEqual(ctx.exception.fields["reason"], "expired")
        # Duplicate begin after a successful start: permit consumed.
        self._begin(admitted, reservation, "req-md05-1", "cmd-md05-begin-1")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._begin(admitted, reservation, "req-md05-1", "cmd-md05-begin-2")
        self.assertEqual(ctx.exception.fields["reason"], "permit_consumed")
        # Bypass trust flag rejected at freeze, before any marker.
        evil = self._begin_payload(admitted, reservation, "req-md05-1")
        evil["override_trust"] = True
        with self.assertRaises(AdmissionDenied) as ctx:
            self.service.begin_send(self.actor("os:olga"), "cmd-md05-begin-evil", evil, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "caller_trust_flag_rejected")


if __name__ == "__main__":
    unittest.main()
