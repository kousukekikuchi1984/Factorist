"""P12-MD01 (#198): offline mediation contract oracle + product probes.

Docs-and-harness only (no product changes in this step). The oracle
model encodes TARGET behavior from docs/mediation-contract.md and
tests/fixtures/mediation-vectors.json. Product probes below exercise
existing ExecutionService/allowance surfaces and are labeled OBSERVED
behavior; where target and observed differ, the probe doc/comments
say so explicitly rather than claiming the target contract exists.

Synthetic principals/clocks/endpoints only. No product behavior
changes, no live traffic. #39 remains OPEN/BLOCKED/NO-GO.
"""

from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.store import AdmissionDenied, RequestStore  # noqa: E402
from test_product_allowance_policy_binding import AllowancePolicyBindingTest  # noqa: E402
from test_product_capacity_windows import CapacityWindowsTest  # noqa: E402
from test_product_execution import CompletedProcess  # noqa: E402
from test_product_fanout_capability import (  # noqa: E402
    BoundedFake,
    FakeSink,
    MediatedFake,
    OpaqueFake,
    _bounded_binding,
)
from test_product_internal_fanout import InternalFanoutTest  # noqa: E402
from test_product_resume_dispatch import KEY as RESUME_KEY  # noqa: E402
from test_product_resume_dispatch import WINDOW_KEY as RESUME_WINDOW_KEY  # noqa: E402
from test_product_resume_dispatch import ResumeDispatchTest  # noqa: E402
from test_product_verification import NOW  # noqa: E402

VECTORS = ROOT / "tests" / "fixtures" / "mediation-vectors.json"
CONTRACT = ROOT / "docs" / "mediation-contract.md"


class SyntheticClock:
    def __init__(self, start=1000):
        self._t = start

    def now(self):
        return self._t

    def advance_to(self, t):
        self._t = t


class IndependentEndpoint:
    """Host/harness-owned fake endpoint. The adapter under test has no
    write access except by invoking the host sender capability, which
    is the only path that calls receive(). Claimed arrivals recorded
    anywhere else never appear here."""

    def __init__(self, clock):
        self.clock = clock
        self.entries = []

    def receive(self, request_id):
        self.entries.append({"request_id": request_id, "at": self.clock.now()})

    @property
    def count(self):
        return len(self.entries)


class MediationOracle:
    """Target-contract reference model (harness only, not product code)."""

    def __init__(self):
        self.clock = SyntheticClock()
        self.endpoint = IndependentEndpoint(self.clock)
        self.generation = None
        self.requests = {}
        self.counts = {
            "submitted": 0, "allocated": 0, "started": 0, "sink_returned": 0,
            "arrived": 0, "billed": 0, "refused": 0, "warnings": 0,
        }
        self.refusals = []
        self.in_flight = None
        self.stopped = False
        self.current_policy_digest = None

    def _refuse(self, reason):
        self.counts["refused"] += 1
        self.refusals.append(reason)

    def _expired(self):
        return self.clock.now() > self.generation["expires_at"]

    def apply(self, ev):
        op = ev["op"]
        if op == "open":
            if self.generation is not None:
                self._refuse("already_open")
                return
            self.generation = {
                "cap": ev["cap"], "warning_threshold": ev["warning_threshold"],
                "policy_digest": ev["policy_digest"], "expires_at": ev["expires_at"],
            }
            self.current_policy_digest = ev["policy_digest"]
        elif op == "submit_many":
            for i in range(1, ev["count"] + 1):
                self.apply({"op": "submit", "id": f"{ev['prefix']}{i}"})
        elif op == "submit":
            rid = ev["id"]
            if self.generation is None:
                self._refuse("not_open")
            elif rid in self.requests:
                self._refuse("duplicate")
            elif self.stopped:
                self._refuse("stop_active")
            elif self._expired():
                self._refuse("expired")
            elif self.counts["allocated"] >= self.generation["cap"]:
                self._refuse("cap_exhausted")
            else:
                self.requests[rid] = {
                    "state": "allocated", "slot": self.counts["allocated"] + 1,
                    "permit_consumed": False,
                }
                self.counts["submitted"] += 1
                self.counts["allocated"] += 1
                if self.counts["allocated"] == self.generation["warning_threshold"]:
                    self.counts["warnings"] += 1
        elif op == "begin_send":
            rid = ev["id"]
            req = self.requests.get(rid)
            if req is None:
                self._refuse("unknown_request")
            elif self.in_flight == rid:
                self._refuse("in_flight_active")
            elif req["permit_consumed"]:
                self._refuse("permit_consumed")
            elif self.in_flight is not None:
                self._refuse("in_flight_active")
            elif self.stopped:
                self._refuse("stop_active")
            elif self._expired():
                self._refuse("expired")
            elif self.current_policy_digest != self.generation["policy_digest"]:
                self._refuse("authority_drift")
            else:
                req["permit_consumed"] = True
                req["state"] = "sending"
                self.counts["started"] += 1
                self.in_flight = rid
        elif op == "sender_return":
            rid = ev["id"]
            if self.in_flight != rid:
                raise AssertionError(f"sender_return without in-flight: {rid}")
            self.counts["sink_returned"] += 1
            if ev.get("arrived"):
                self.endpoint.receive(rid)
                self.counts["arrived"] = self.endpoint.count
                self.requests[rid]["state"] = "arrived"
            else:
                self.requests[rid]["state"] = "returned_no_arrival"
            self.in_flight = None
        elif op == "adapter_claim":
            # Claims are recorded nowhere in counts/endpoint by design.
            pass
        elif op == "crash":
            rid = ev["id"]
            if self.in_flight == rid:
                self.requests[rid]["state"] = "ambiguous"
                self.in_flight = None
        elif op == "stop":
            self.stopped = True
        elif op == "resume":
            if ev["policy_digest"] != self.current_policy_digest:
                self._refuse("authority_drift")
            else:
                self.stopped = False
        elif op == "drift":
            self.current_policy_digest = ev["policy_digest"]
        elif op == "advance_clock":
            self.clock.advance_to(ev["to"])
        elif op == "reconcile":
            for req in self.requests.values():
                if req["state"] == "arrived":
                    req["state"] = "billed"
            self.counts["billed"] = self.endpoint.count
        else:
            raise AssertionError(f"unknown oracle op {op}")

    def snapshot(self, expected_states):
        counts = dict(self.counts)
        counts["unknown_exposure"] = counts["started"] - counts["sink_returned"]
        counts["remaining_cap"] = self.generation["cap"] - counts["allocated"]
        states = {rid: self.requests[rid]["state"] for rid in expected_states}
        return {"counts": counts, "states": states, "refusals": list(self.refusals)}


class MediationOracleVectorTest(unittest.TestCase):
    def test_vectors_match_target_contract(self):
        data = json.loads(VECTORS.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(data["vectors"]), 8)
        for vector in data["vectors"]:
            with self.subTest(vector=vector["id"]):
                oracle = MediationOracle()
                for ev in vector["events"]:
                    oracle.apply(ev)
                expected = vector["expected"]
                actual = oracle.snapshot(expected["states"])
                self.assertEqual(actual["counts"], expected["counts"], vector["id"])
                self.assertEqual(actual["states"], expected["states"], vector["id"])
                self.assertEqual(actual["refusals"], expected["refusals"], vector["id"])
                self.assertEqual(oracle.endpoint.count, expected["counts"]["arrived"])

    def test_contract_doc_covers_operations_and_count_distinctions(self):
        text = " ".join(CONTRACT.read_text(encoding="utf-8").split())
        for token in [
            "open", "submit", "stop", "reconcile", "send-start", "sink return",
            "independently recorded arrival", "billing", "slot 100", "slot 101",
            "No reusable send permit", "at most one in-flight", "TARGET BEHAVIOR",
            "OBSERVED PRODUCT BEHAVIOR",
        ]:
            self.assertIn(token, text)


class ObserverOnlySinkFake:
    binary = "observer-only-delegist"

    def __init__(self, sink):
        self.calls = 0
        self.sink = sink

    def run_once(self, argv, env, timeout=600):
        self.calls += 1
        for _ in range(3):
            self.sink("direct")
        return CompletedProcess(0, json.dumps({"status": "completed", "id": "x", "report": None}))


class SilentClaimFake(MediatedFake):
    """Declares mediated, claims success in its return, sends nothing."""

    def run_once(self, argv, env, timeout=600):
        self.calls += 1
        return CompletedProcess(0, json.dumps({"status": "completed", "id": "x", "report": {"internal_calls": 99}}))


class ThreeAttemptFake(MediatedFake):
    def __init__(self, sink_entries):
        super().__init__(send_count=3)
        self.attempted = 0
        self.refused = 0
        self._entries = sink_entries

    def set_internal_sender(self, sender):
        def counted(payload=None):
            self._entries.append(payload)
            return sender(payload)

        super().set_internal_sender(counted)

    def run_once(self, argv, env, timeout=600):
        self.calls += 1
        last = None
        for i in range(self.send_count):
            self.attempted += 1
            try:
                self._sender(f"req-{i+1}")
            except Exception as exc:  # cap refusal at sender boundary
                self.refused += 1
                last = exc
        if last is not None:
            raise last
        return CompletedProcess(0, json.dumps({"status": "completed", "id": "x", "report": None}))


class MediationFanoutProbeTest(InternalFanoutTest):
    """OBSERVED product behavior probes (existing ExecutionService)."""

    def _md_execute_with(self, fake, admitted, plan_id, command_id, *, internal_sink=None, binding="mediated", **overrides):
        if binding == "mediated":
            binding = self.host_binding
        self.execution.host_adapter_binding = binding
        fake.binary = self.fake.binary
        self.execution.adapter = fake
        from test_product_verification import patched_validator

        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        return self.execution.execute(
            self.actor("os:olga"), command_id,
            self._execute_payload(admitted, plan_id, **overrides), NOW,
            internal_sink=internal_sink,
        )

    def test_probe_mediated_cap_three_attempts_one_arrival(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        sink = FakeSink()
        entries = []
        fake = ThreeAttemptFake(entries)
        outcome = self._md_execute_with(fake, admitted, plan_id, "cmd-md01-cap", internal_sink=sink)
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_exceeded", outcome["hold_reasons"])
        self.assertEqual(fake.attempted, 3)
        self.assertEqual(entries, ["req-1", "req-2", "req-3"])
        self.assertEqual(sink.count, 1)
        self.assertEqual(fake.refused, 2)
        self.assertEqual(outcome["internal_calls"], 1)

    def test_probe_claimed_success_cannot_manufacture_arrival(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        sink = FakeSink()
        fake = SilentClaimFake(send_count=0)
        outcome = self._md_execute_with(fake, admitted, plan_id, "cmd-md01-claim", internal_sink=sink)
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unverified", outcome["hold_reasons"])
        self.assertEqual(fake.calls, 1)
        self.assertEqual(sink.count, 0)

    def test_probe_opaque_route_denied_zero_invocations(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        sink = FakeSink()
        fake = OpaqueFake()
        outcome = self._md_execute_with(fake, admitted, plan_id, "cmd-md01-opaque", internal_sink=sink)
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unenforceable", outcome["hold_reasons"])
        self.assertEqual(fake.calls, 0)
        self.assertEqual(outcome["launches"], 0)
        self.assertEqual(sink.count, 0)

    def test_probe_observer_only_cannot_reach_sink(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        sink = FakeSink()
        fake = ObserverOnlySinkFake(sink)
        outcome = self._md_execute_with(fake, admitted, plan_id, "cmd-md01-observer")
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unenforceable", outcome["hold_reasons"])
        self.assertEqual(fake.calls, 0)
        self.assertEqual(sink.count, 0)


class MediationAllowanceProbeTest(CapacityWindowsTest):
    """OBSERVED allowance behavior: slot 100 eligible, slot 101 denied; duplicate replay."""

    def test_probe_slot100_eligible_slot101_denied(self):
        self._amend_and_approve(self._policy(self._two_windows()))
        admitted = self._admit(
            command_id="cmd-md01-slot100", operation_id="op-md01-slot100",
            max_bound=1, evidence=self._evidence(value=0, other=99),
        )
        self.assertTrue(admitted["admitted"], admitted)
        rows_before = self.store._conn.execute(
            "SELECT COUNT(*) FROM allowance_reservations"
        ).fetchone()[0]
        self.assertEqual(rows_before, 1)
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit(
                command_id="cmd-md01-slot101", operation_id="op-md01-slot101",
                max_bound=1, evidence=self._evidence(value=0, other=100),
            )
        self.assertEqual(ctx.exception.fields["reason"], "insufficient_capacity")
        rows_after = self.store._conn.execute(
            "SELECT COUNT(*) FROM allowance_reservations"
        ).fetchone()[0]
        self.assertEqual(rows_after, 1)
        self.assertEqual(self.fake.calls, 1)

    def test_probe_duplicate_admission_replay_and_conflict(self):
        self._amend_and_approve(self._policy(self._two_windows()))
        first = self._admit(
            command_id="cmd-md01-dup", operation_id="op-md01-dup",
            max_bound=10, evidence=self._evidence(value=0, other=0),
        )
        self.assertTrue(first["admitted"], first)
        replay = self._admit(
            command_id="cmd-md01-dup", operation_id="op-md01-dup",
            max_bound=10, evidence=self._evidence(value=0, other=0),
        )
        self.assertTrue(replay.get("replayed"), replay)
        rows = self.store._conn.execute(
            "SELECT COUNT(*) FROM allowance_reservations WHERE operation_id='op-md01-dup'"
        ).fetchone()[0]
        self.assertEqual(rows, 1)
        with self.assertRaises(Exception):
            self._admit(
                command_id="cmd-md01-dup", operation_id="op-md01-dup",
                max_bound=11, evidence=self._evidence(value=0, other=0),
            )


class MediationDriftProbeTest(AllowancePolicyBindingTest):
    """OBSERVED drift behavior: edited policy under same budget digest denied."""

    def test_probe_authority_drift_policy_mismatch_denied(self):
        self._amend_and_approve(denominator=5)
        edited = self._policy(20)
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit_w2(command_id="cmd-md01-drift", policy=edited)
        self.assertEqual(ctx.exception.fields["reason"], "policy_revision_mismatch")
        self.assertEqual(self._reservation_count(), 0)


class MediationResumeProbeTest(ResumeDispatchTest):
    """OBSERVED warning/stop/ambiguous-crash behavior on existing surfaces."""

    def test_probe_warning_only_admits_without_latch(self):
        self._amend_and_approve(self._policy(pause=False, warning=80))
        outcome = self._admit(max_bound=80)
        self.assertTrue(outcome["admitted"], outcome)
        self.assertTrue(outcome.get("allowance_warning"))
        self.assertEqual(self.store.latched_windows(RESUME_KEY), set())

    def test_probe_stop_before_dispatch_zero_launches(self):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        admitted = self._admit(max_bound=70)
        self.assertTrue(admitted["admitted"], admitted)
        self.store.set_pause(
            self.actor("os:olga"), "cmd-md01-stop",
            {"product_id": "factorist", "paused": True}, NOW, reason="stop",
        )
        before = self.fake.calls
        service = self._service_with_effect(None)
        with self.assertRaises(AdmissionDenied):
            self._execute_w2(service, admitted, "cmd-md01-stop-dispatch")
        self.assertEqual(self.fake.calls, before)

    def test_probe_ambiguous_crash_preserves_exposure_no_send(self):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        admitted = self._admit(max_bound=70)
        self.assertTrue(admitted["admitted"], admitted)
        before = self.fake.calls
        before_bal = self.store.allowance_balances(RESUME_KEY, RESUME_WINDOW_KEY)

        class Boom(Exception):
            pass

        self.store._fault_hook = (
            lambda point: (_ for _ in ()).throw(Boom("boom")) if point == "before_commit" else None
        )
        service = self._service_with_effect(None)
        with self.assertRaises(Boom):
            self._execute_w2(service, admitted, "cmd-md01-crash-dispatch")
        self.store.close()
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        self.store = reopened
        self.assertEqual(self.fake.calls, before)
        after_bal = reopened.allowance_balances(RESUME_KEY, RESUME_WINDOW_KEY)
        self.assertEqual(after_bal["outstanding"], before_bal["outstanding"])
        self.assertEqual(after_bal["confirmed"], before_bal["confirmed"])
        reservation = reopened.get_allowance_reservation(RESUME_KEY, "op-rm05-1")
        self.assertEqual(reservation["state"], "outstanding")


if __name__ == "__main__":
    unittest.main()
