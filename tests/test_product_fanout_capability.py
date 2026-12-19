"""P12-RM06-F1: enforceable per-request bounds below the adapter boundary.

Offline, synthetic only. Controlled routes (allowance reservation)
require instrumented or bounded adapter evidence: opaque adapters
refuse before launch, instrumented adapters are stopped before the
excess internal send reaches the sender, and bounded guarantees
wider than the proven bound refuse. Launches, invocations, and
internal sends are reported distinctly.
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.store import AdmissionDenied  # noqa: E402
from test_product_execution import CompletedProcess  # noqa: E402
from test_product_internal_fanout import InternalFanoutTest  # noqa: E402
from test_product_verification import NOW, patched_validator  # noqa: E402


class OpaqueFake:
    binary = "opaque-delegist"

    def __init__(self):
        self.calls = 0

    def run_once(self, argv, env, timeout=600):
        self.calls += 1
        return CompletedProcess(0, json.dumps({"status": "completed", "id": "x", "report": None}))


class InstrumentedTripleFake:
    binary = "instrumented-delegist"
    fanout_enforcement = "instrumented"
    adapter_version = "2.13.0"

    def __init__(self):
        self.calls = 0
        self.sends = 0
        self._observer = None

    def set_internal_observer(self, observer):
        self._observer = observer

    def run_once(self, argv, env, timeout=600):
        self.calls += 1
        for _ in range(3):
            if self._observer is not None:
                self._observer()
            self.sends += 1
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

    def test_opaque_adapter_refused_before_launch_on_controlled_route(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        fake = OpaqueFake()
        outcome = self._execute_with(fake, admitted, plan_id, "cmd-exec-rm06f1-opaque")
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unenforceable", outcome["hold_reasons"])
        self.assertEqual(outcome["launches"], 0)
        self.assertEqual(outcome["internal_calls"], 0)
        self.assertEqual(fake.calls, 0)

    def test_instrumented_adapter_stopped_before_excess_send(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        fake = InstrumentedTripleFake()
        outcome = self._execute_with(fake, admitted, plan_id, "cmd-exec-rm06f1-inst")
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_exceeded", outcome["hold_reasons"])
        # Only the first internal send reached the sender.
        self.assertEqual(fake.sends, 1)
        self.assertEqual(outcome["internal_calls"], 1)

    def test_bounded_adapter_within_bound_completes(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=3)
        fake = BoundedFake(3)
        fake.binary = self.fake.binary
        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        self.execution.adapter = fake
        # Bounded fake does not write files; use the harness fake's
        # report/modifies path by delegating completion semantics:
        # it returns a completed receipt with no report, which the
        # identity evaluator holds as insufficient — assert the
        # dispatch itself was not fanout-refused.
        outcome = self.execution.execute(
            self.actor("os:olga"), "cmd-exec-rm06f1-bounded",
            self._execute_payload(admitted, plan_id), NOW,
        )
        self.assertEqual(fake.calls, 1)
        self.assertNotIn("fanout_unenforceable", outcome["hold_reasons"])
        self.assertNotIn("fanout_exceeded", outcome["hold_reasons"])
        # Invocations are reported, not a fabricated internal count.
        self.assertEqual(outcome["internal_calls"], 1)

    def test_bounded_adapter_wider_than_bound_refused(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        fake = BoundedFake(3)
        outcome = self._execute_with(fake, admitted, plan_id, "cmd-exec-rm06f1-wide")
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unenforceable", outcome["hold_reasons"])
        self.assertEqual(fake.calls, 0)

    def test_version_contradicting_declaration_treated_opaque(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        fake = InstrumentedTripleFake()
        fake.adapter_version = "0.0.0"
        outcome = self._execute_with(fake, admitted, plan_id, "cmd-exec-rm06f1-ver")
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unenforceable", outcome["hold_reasons"])
        self.assertEqual(fake.calls, 0)

    def test_missing_version_declaration_treated_opaque(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        fake = InstrumentedTripleFake()
        fake.adapter_version = None
        outcome = self._execute_with(fake, admitted, plan_id, "cmd-exec-rm06f1-nover")
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unenforceable", outcome["hold_reasons"])
        self.assertEqual(fake.calls, 0)

    def test_instrumented_without_observer_hook_treated_opaque(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        fake = InstrumentedTripleFake()
        fake.set_internal_observer = None  # declaration without the hook
        outcome = self._execute_with(fake, admitted, plan_id, "cmd-exec-rm06f1-nosetter")
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unenforceable", outcome["hold_reasons"])
        self.assertEqual(fake.calls, 0)

    def test_instrumented_three_sends_under_bound_three(self):
        # Internal sends exceed invocations: observed count is sends.
        admitted, plan_id = self._admit_w2(cap=3, request_bound=3)
        fake = InstrumentedTripleFake()
        outcome = self._execute_with(fake, admitted, plan_id, "cmd-exec-rm06f1-three")
        self.assertEqual(fake.sends, 3)
        self.assertEqual(outcome["internal_calls"], 3)

    def test_silent_instrumented_adapter_fails_closed(self):
        # Declares instrumented + version + hook, but never reports
        # a send while performing three internally: fail closed.
        class SilentFake:
            binary = "silent-delegist"
            fanout_enforcement = "instrumented"
            adapter_version = "2.13.0"

            def __init__(self):
                self.calls = 0
                self.sends = 0

            def set_internal_observer(self, observer):
                self._observer = observer  # stored, never called

            def run_once(self, argv, env, timeout=600):
                self.calls += 1
                self.sends += 3
                return CompletedProcess(
                    0, json.dumps({"status": "completed", "id": "x", "report": None})
                )

        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        fake = SilentFake()
        outcome = self._execute_with(fake, admitted, plan_id, "cmd-exec-rm06f1-silent")
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unverified", outcome["hold_reasons"])
        self.assertEqual(outcome["internal_calls"], 0)

    def test_malformed_estimate_denied_consistently(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=2)
        before = self.fake.calls
        with self.assertRaises(AdmissionDenied) as ctx:
            self._execute_with(
                self.fake, admitted, plan_id, "cmd-exec-rm06f1-malformed",
                internal_calls="three",
            )
        self.assertEqual(ctx.exception.fields["reason"], "fanout_malformed")
        self.assertEqual(self.fake.calls, before)

    def test_low_estimate_cannot_relax_instrumented_cap(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        fake = InstrumentedTripleFake()
        outcome = self._execute_with(
            fake, admitted, plan_id, "cmd-exec-rm06f1-low", internal_calls=0,
        )
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertEqual(fake.sends, 1)
