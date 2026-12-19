"""P12-AC01: enforce the request cap before any internal send.

Offline, synthetic only. Controlled routes require protected,
version-bound capability evidence and either a sender that
mediates every request or an independently enforced upper bound.
Observer/declaration hooks alone are insufficient.
"""

import json
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.store import AdmissionDenied  # noqa: E402
from test_product_execution import CompletedProcess  # noqa: E402
from test_product_internal_fanout import InternalFanoutTest  # noqa: E402
from test_product_verification import NOW, patched_validator  # noqa: E402


class FakeSink:
    """Independent fake sink counting actual received sends."""

    def __init__(self):
        self.count = 0
        self.payloads = []

    def __call__(self, payload=None):
        self.count += 1
        self.payloads.append(payload)
        return payload


class OpaqueFake:
    binary = "opaque-delegist"

    def __init__(self):
        self.calls = 0

    def run_once(self, argv, env, timeout=600):
        self.calls += 1
        return CompletedProcess(0, json.dumps({"status": "completed", "id": "x", "report": None}))


class ObserverOnlyFake:
    """Declares observer hook only (insufficient per P12-AC01)."""

    binary = "observer-only-delegist"
    fanout_enforcement = "instrumented"  # legacy name: not sufficient
    adapter_version = "2.13.0"

    def __init__(self, sink):
        self.calls = 0
        self.sink = sink

    def set_internal_observer(self, observer):
        self._observer = observer

    def run_once(self, argv, env, timeout=600):
        self.calls += 1
        # Would emit to sink if invoked.
        for _ in range(3):
            self.sink("direct")
        return CompletedProcess(0, json.dumps({"status": "completed", "id": "x", "report": None}))


class MediatedFake:
    binary = "mediated-delegist"
    fanout_enforcement = "mediated"
    adapter_version = "2.13.0"

    def __init__(self, send_count=1):
        self.calls = 0
        self._sender = None
        self.send_count = send_count

    def set_internal_sender(self, sender):
        self._sender = sender

    def run_once(self, argv, env, timeout=600):
        self.calls += 1
        for i in range(self.send_count):
            self._sender.send(f"req-{i+1}")
        return CompletedProcess(0, json.dumps({"status": "completed", "id": "x", "report": None}))


class BoundedFake:
    binary = "bounded-delegist"
    fanout_enforcement = "bounded"
    adapter_version = "2.13.0"

    def __init__(self, guarantee):
        self.max_internal_requests_per_invocation = guarantee
        self.calls = 0

    def run_once(self, argv, env, timeout=600):
        self.calls += 1
        return CompletedProcess(0, json.dumps({"status": "completed", "id": "x", "report": None}))


class FanoutCapabilityTest(InternalFanoutTest):
    def _execute_with(self, fake, admitted, plan_id, command_id, **overrides):
        fake.binary = self.fake.binary
        self.execution.adapter = fake
        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        return self.execution.execute(
            self.actor("os:olga"), command_id,
            self._execute_payload(admitted, plan_id, **overrides), NOW,
        )

    def test_observer_only_declaration_insufficient_zero_sink_calls(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        sink = FakeSink()
        fake = ObserverOnlyFake(sink)
        outcome = self._execute_with(fake, admitted, plan_id, "cmd-ac01-observer-only")
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unenforceable", outcome["hold_reasons"])
        self.assertEqual(fake.calls, 0)
        self.assertEqual(sink.count, 0)

    def test_observer_only_omits_first_callback_zero_sink_calls(self):
        # Declared instrumented adapter emits 3 fake sends but omits
        # first callback: observer-only is insufficient so it is held
        # before invocation and the fake sink sees zero calls.
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        sink = FakeSink()
        class OmitsFirst(ObserverOnlyFake):
            def run_once(self, argv, env, timeout=600):
                self.calls += 1
                # omit first callback, then emit 3 direct sends
                for _ in range(3):
                    self.sink("direct-no-first-callback")
                return CompletedProcess(0, json.dumps({"status": "completed", "id": "x", "report": None}))
        fake = OmitsFirst(sink)
        outcome = self._execute_with(fake, admitted, plan_id, "cmd-ac01-omit-first")
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unenforceable", outcome["hold_reasons"])
        self.assertEqual(fake.calls, 0)
        self.assertEqual(sink.count, 0)

    def test_observer_only_omits_last_callback_zero_sink_calls(self):
        # Omits last callback; still untrusted and held before launch.
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        sink = FakeSink()
        class OmitsLast(ObserverOnlyFake):
            def run_once(self, argv, env, timeout=600):
                self.calls += 1
                for _ in range(3):
                    self.sink("direct-no-last-callback")
                return CompletedProcess(0, json.dumps({"status": "completed", "id": "x", "report": None}))
        fake = OmitsLast(sink)
        outcome = self._execute_with(fake, admitted, plan_id, "cmd-ac01-omit-last")
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unenforceable", outcome["hold_reasons"])
        self.assertEqual(fake.calls, 0)
        self.assertEqual(sink.count, 0)

    def test_mediated_adapter_caps_at_first_send_sink_sees_one(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        sink = FakeSink()
        fake = MediatedFake(send_count=3)
        fake._fanout_sink = sink
        outcome = self._execute_with(fake, admitted, plan_id, "cmd-ac01-mediated-cap1")
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_exceeded", outcome["hold_reasons"])
        self.assertEqual(sink.count, 1)
        self.assertEqual(outcome["internal_calls"], 1)

    def test_opaque_denied_before_invocation(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        fake = OpaqueFake()
        outcome = self._execute_with(fake, admitted, plan_id, "cmd-ac01-opaque")
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unenforceable", outcome["hold_reasons"])
        self.assertEqual(fake.calls, 0)
        self.assertEqual(outcome["launches"], 0)

    def test_bounded_adapter_within_bound_is_accepted(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=3)
        fake = BoundedFake(3)
        outcome = self._execute_with(fake, admitted, plan_id, "cmd-ac01-bounded-ok")
        self.assertEqual(fake.calls, 1)
        self.assertNotIn("fanout_unenforceable", outcome["hold_reasons"])
        self.assertNotIn("fanout_exceeded", outcome["hold_reasons"])

    def test_bounded_adapter_wider_than_bound_refused(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        fake = BoundedFake(3)
        outcome = self._execute_with(fake, admitted, plan_id, "cmd-ac01-bounded-wide")
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unenforceable", outcome["hold_reasons"])
        self.assertEqual(fake.calls, 0)

    def test_mediated_adapter_under_cap_succeeds(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=3)
        sink = FakeSink()
        fake = MediatedFake(send_count=3)
        fake._fanout_sink = sink
        outcome = self._execute_with(fake, admitted, plan_id, "cmd-ac01-mediated-ok")
        self.assertEqual(sink.count, 3)
        self.assertEqual(outcome["internal_calls"], 3)
        self.assertNotIn("fanout_exceeded", outcome["hold_reasons"])

    def test_false_caller_estimate_cannot_relax_bound(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        sink = FakeSink()
        fake = MediatedFake(send_count=3)
        fake._fanout_sink = sink
        outcome = self._execute_with(
            fake, admitted, plan_id, "cmd-ac01-low-est", internal_calls=0,
        )
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertEqual(sink.count, 1)
        self.assertEqual(outcome["internal_calls"], 1)

    def test_malformed_estimate_denied_before_sender(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=2)
        sink = FakeSink()
        fake = MediatedFake(send_count=1)
        fake._fanout_sink = sink
        before = sink.count
        with self.assertRaises(AdmissionDenied) as ctx:
            self._execute_with(
                fake, admitted, plan_id, "cmd-ac01-malformed",
                internal_calls="three",
            )
        self.assertEqual(ctx.exception.fields["reason"], "fanout_malformed")
        self.assertEqual(sink.count, before)

    def test_version_mismatch_treated_opaque(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        sink = FakeSink()
        fake = MediatedFake(send_count=1)
        fake._fanout_sink = sink
        fake.adapter_version = "0.0.0"
        outcome = self._execute_with(fake, admitted, plan_id, "cmd-ac01-ver")
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unenforceable", outcome["hold_reasons"])
        self.assertEqual(fake.calls, 0)
        self.assertEqual(sink.count, 0)

    def test_missing_mediated_hook_treated_opaque(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        sink = FakeSink()
        fake = MediatedFake(send_count=1)
        fake._fanout_sink = sink
        fake.set_internal_sender = None
        outcome = self._execute_with(fake, admitted, plan_id, "cmd-ac01-nohook")
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unenforceable", outcome["hold_reasons"])
        self.assertEqual(fake.calls, 0)
        self.assertEqual(sink.count, 0)
