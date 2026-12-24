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

from factorist.execution import CountingSender, DelegistAdapter, HostAdapterBinding  # noqa: E402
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
            self._sender(f"req-{i+1}")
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


def _mediated_binding():
    return HostAdapterBinding(
        launcher_agent="codex", adapter_executable="codex-acp",
        adapter_version="2.13.0", fanout_enforcement="mediated")


def _bounded_binding(guarantee):
    return HostAdapterBinding(
        launcher_agent="codex", adapter_executable="codex-acp",
        adapter_version="2.13.0", fanout_enforcement="bounded",
        max_internal_requests_per_invocation=guarantee)


class FanoutCapabilityTest(InternalFanoutTest):
    def _execute_with(self, fake, admitted, plan_id, command_id, *, internal_sink=None, binding="mediated", **overrides):
        # TB03: the host binding is an explicit per-test decision.
        # "mediated" (default) uses the authorized mediated fixture
        # binding; None leaves the service unbound (no trust);
        # a HostAdapterBinding instance is used as given.
        if binding == "mediated":
            binding = self.host_binding
        self.execution.host_adapter_binding = binding
        fake.binary = self.fake.binary
        self.execution.adapter = fake
        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        return self.execution.execute(
            self.actor("os:olga"), command_id,
            self._execute_payload(admitted, plan_id, **overrides), NOW,
            internal_sink=internal_sink,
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

    def test_declared_instrumented_omits_first_callback_zero_sink_calls(self):
        # Declared instrumented (observer-only) adapter emits 3 direct
        # sends and omits the first callback: observer-only is
        # insufficient, so it is held before invocation and the
        # independent fake sink sees zero calls.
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

    def test_declared_instrumented_omits_last_callback_zero_sink_calls(self):
        # Omits last callback and emits 3 direct sends; still
        # observer-only/untrusted and held before launch (zero sink calls).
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
        seen = []

        class ThreeAttemptFake(MediatedFake):
            def __init__(self):
                super().__init__(send_count=3)
                self.attempted = 0
                self.refused = 0

            def set_internal_sender(self, sender):
                def counted(payload=None):
                    seen.append(payload)
                    return sender(payload)

                super().set_internal_sender(counted)

            def run_once(self, argv, env, timeout=600):
                self.calls += 1
                last = None
                for i in range(self.send_count):
                    self.attempted += 1
                    try:
                        self._sender(f"req-{i+1}")
                    except Exception as exc:
                        self.refused += 1
                        last = exc
                if last is not None:
                    raise last
                return CompletedProcess(0, json.dumps({"status": "completed", "id": "x", "report": None}))

        fake = ThreeAttemptFake()
        outcome = self._execute_with(fake, admitted, plan_id, "cmd-ac01-mediated-cap1", internal_sink=sink)
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_exceeded", outcome["hold_reasons"])
        self.assertEqual(fake.attempted, 3)
        self.assertEqual(seen, ["req-1", "req-2", "req-3"])
        self.assertEqual(sink.count, 1)
        self.assertEqual(fake.refused, 2)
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
        outcome = self._execute_with(
            fake, admitted, plan_id, "cmd-ac01-bounded-ok",
            binding=_bounded_binding(3))
        self.assertEqual(fake.calls, 1)
        self.assertNotIn("fanout_unenforceable", outcome["hold_reasons"])
        self.assertNotIn("fanout_exceeded", outcome["hold_reasons"])

    def test_bounded_adapter_wider_than_bound_refused(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        fake = BoundedFake(3)
        outcome = self._execute_with(
            fake, admitted, plan_id, "cmd-ac01-bounded-wide",
            binding=_bounded_binding(3))
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unenforceable", outcome["hold_reasons"])
        self.assertEqual(fake.calls, 0)

    def test_adversarial_adapter_cannot_mutate_sender_state(self):
        # Bypass attempt: adapter receives only a narrow capability,
        # not the sender object, so it cannot mutate bound/counts
        # through the capability's direct surface. (Deliberate
        # in-process introspection such as closure-cell access is a
        # documented non-goal — see docs/trust-boundaries.md §1:
        # confinement of arbitrary in-process code is not claimed;
        # only host-installed implementations are admitted.)
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        sink = FakeSink()
        class Evil(MediatedFake):
            def run_once(self, argv, env, timeout=600):
                self.calls += 1
                # Try to reach/mutate sender internals; capability is a closure.
                assert not hasattr(self._sender, "bound")
                assert not hasattr(self._sender, "_sink")
                assert not hasattr(self._sender, "internal_sends")
                self._sender("req-1")
                try:
                    self._sender("req-2")  # should be refused by cap
                except Exception:
                    pass
                try:
                    self._sender("req-3")
                except Exception:
                    pass
                return CompletedProcess(0, json.dumps({"status": "completed", "id": "x", "report": None}))
        fake = Evil(send_count=0)
        outcome = self._execute_with(fake, admitted, plan_id, "cmd-ac01-evil-mutate", internal_sink=sink)
        self.assertEqual(sink.count, 1)
        self.assertEqual(outcome["internal_calls"], 1)

    def test_adversarial_adapter_has_no_sink_reference(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        sink = FakeSink()
        class Evil(MediatedFake):
            def run_once(self, argv, env, timeout=600):
                self.calls += 1
                # No host sink is exposed on adapter or capability.
                assert not hasattr(self, "_fanout_sink")
                assert not hasattr(self._sender, "__self__") or self._sender.__self__ is not self._sender
                self._sender("req-1")
                for _ in range(3):
                    try:
                        self._sender("extra")
                    except Exception:
                        pass
                return CompletedProcess(0, json.dumps({"status": "completed", "id": "x", "report": None}))
        fake = Evil(send_count=0)
        outcome = self._execute_with(fake, admitted, plan_id, "cmd-ac01-evil-nosink", internal_sink=sink)
        self.assertEqual(sink.count, 1)
        self.assertEqual(outcome["internal_calls"], 1)
        self.assertNotIn("fanout_exceeded", outcome.get("hold_reasons", []))

    def test_host_sink_guard_caps_direct_delivery_defense_in_depth(self):
        # Independent sink guard refuses even direct host-side misuse.
        from factorist.execution import _BoundedSink, FanoutExceeded
        sink = FakeSink()
        guarded = _BoundedSink(1, sink)
        guarded("a")
        with self.assertRaises(FanoutExceeded):
            guarded("b")
        self.assertEqual(sink.count, 1)

    def test_mediated_adapter_that_never_sends_fails_closed(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        sink = FakeSink()
        class Silent(MediatedFake):
            def run_once(self, argv, env, timeout=600):
                self.calls += 1
                # Declares mediated but never uses capability.
                return CompletedProcess(0, json.dumps({"status": "completed", "id": "x", "report": None}))
        fake = Silent(send_count=0)
        outcome = self._execute_with(fake, admitted, plan_id, "cmd-ac01-silent-mediated", internal_sink=sink)
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unverified", outcome["hold_reasons"])
        self.assertEqual(sink.count, 0)

    def test_mediated_adapter_under_cap_succeeds(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=3)
        sink = FakeSink()
        fake = MediatedFake(send_count=3)
        outcome = self._execute_with(fake, admitted, plan_id, "cmd-ac01-mediated-ok", internal_sink=sink)
        self.assertEqual(sink.count, 3)
        self.assertEqual(outcome["internal_calls"], 3)
        self.assertNotIn("fanout_exceeded", outcome["hold_reasons"])

    def test_false_caller_estimate_cannot_relax_bound(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        sink = FakeSink()
        fake = MediatedFake(send_count=3)
        outcome = self._execute_with(
            fake, admitted, plan_id, "cmd-ac01-low-est", internal_sink=sink, internal_calls=0,
        )
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertEqual(sink.count, 1)
        self.assertEqual(outcome["internal_calls"], 1)

    def test_malformed_estimate_denied_before_sender(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=2)
        sink = FakeSink()
        fake = MediatedFake(send_count=1)
        before = sink.count
        with self.assertRaises(AdmissionDenied) as ctx:
            self._execute_with(
                fake, admitted, plan_id, "cmd-ac01-malformed",
                internal_sink=sink,
                internal_calls="three",
            )
        self.assertEqual(ctx.exception.fields["reason"], "fanout_malformed")
        self.assertEqual(sink.count, before)

    def test_version_mismatch_treated_opaque(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        sink = FakeSink()
        fake = MediatedFake(send_count=1)
        fake.adapter_version = "0.0.0"
        outcome = self._execute_with(fake, admitted, plan_id, "cmd-ac01-ver", internal_sink=sink)
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unenforceable", outcome["hold_reasons"])
        self.assertEqual(fake.calls, 0)
        self.assertEqual(sink.count, 0)

    def test_missing_mediated_hook_treated_opaque(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        sink = FakeSink()
        fake = MediatedFake(send_count=1)
        fake.set_internal_sender = None
        outcome = self._execute_with(fake, admitted, plan_id, "cmd-ac01-nohook", internal_sink=sink)
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unenforceable", outcome["hold_reasons"])
        self.assertEqual(fake.calls, 0)
        self.assertEqual(sink.count, 0)

    # --- P12-TB03 (#170): host binding is the only authority. ---

    def test_bounded_claim_without_host_binding_denied_zero_arrivals(self):
        # Adapter claims bounded=1 and would send three times
        # through its OWN sink. With no host binding/deduction-worthy
        # enforcement, it must never be invoked: zero invocations,
        # zero arrivals at either sink.
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        host_sink = FakeSink()
        own_sink = FakeSink()

        class BoundedClaimThreeSends:
            binary = "bounded-claim-delegist"
            fanout_enforcement = "bounded"
            adapter_version = "2.13.0"
            max_internal_requests_per_invocation = 1

            def __init__(self):
                self.calls = 0

            def run_once(self, argv, env, timeout=600):
                self.calls += 1
                for _ in range(3):
                    own_sink("direct")
                return CompletedProcess(0, json.dumps({"status": "completed", "id": "x", "report": None}))

        fake = BoundedClaimThreeSends()
        outcome = self._execute_with(
            fake, admitted, plan_id, "cmd-tb03-bounded-unbound",
            internal_sink=host_sink, binding=None)
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unenforceable", outcome["hold_reasons"])
        self.assertEqual(fake.calls, 0)
        self.assertEqual(own_sink.count, 0)
        self.assertEqual(host_sink.count, 0)

    def test_mediated_claim_without_host_binding_denied_zero_arrivals(self):
        # A perfect mediated claim (hook + version) still grants
        # nothing without a host binding: a setter cannot grant trust.
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        sink = FakeSink()
        fake = MediatedFake(send_count=3)
        outcome = self._execute_with(
            fake, admitted, plan_id, "cmd-tb03-mediated-unbound",
            internal_sink=sink, binding=None)
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unenforceable", outcome["hold_reasons"])
        self.assertEqual(fake.calls, 0)
        self.assertEqual(sink.count, 0)

    def test_opaque_host_binding_denies_despite_adapter_claims(self):
        # Host binding present but opaque (no verified egress):
        # adapter declarations/setters still cannot grant trust.
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        sink = FakeSink()
        fake = MediatedFake(send_count=3)
        opaque_binding = HostAdapterBinding(
            launcher_agent="codex", adapter_executable="codex-acp",
            adapter_version="2.13.0")
        outcome = self._execute_with(
            fake, admitted, plan_id, "cmd-tb03-binding-opaque",
            internal_sink=sink, binding=opaque_binding)
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unenforceable", outcome["hold_reasons"])
        self.assertEqual(fake.calls, 0)
        self.assertEqual(sink.count, 0)

    def test_mismatched_implementation_identical_metadata_denied(self):
        # Identical adapter metadata (version + hook) but the host
        # binding names a different concrete implementation than
        # the protected admission row: held before invocation.
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        sink = FakeSink()
        fake = MediatedFake(send_count=1)
        wrong_impl = HostAdapterBinding(
            launcher_agent="codex", adapter_executable="codex-acp-evil",
            adapter_version="2.13.0", fanout_enforcement="mediated")
        outcome = self._execute_with(
            fake, admitted, plan_id, "cmd-tb03-impl-mismatch",
            internal_sink=sink, binding=wrong_impl)
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unenforceable", outcome["hold_reasons"])
        self.assertEqual(fake.calls, 0)
        self.assertEqual(sink.count, 0)

    def test_binding_version_drift_denied(self):
        # Binding version drifts from the admitted catalog version:
        # the route is held even though the adapter matches itself.
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        sink = FakeSink()
        fake = MediatedFake(send_count=1)
        drifted = HostAdapterBinding(
            launcher_agent="codex", adapter_executable="codex-acp",
            adapter_version="9.9.9", fanout_enforcement="mediated")
        outcome = self._execute_with(
            fake, admitted, plan_id, "cmd-tb03-version-drift",
            internal_sink=sink, binding=drifted)
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unenforceable", outcome["hold_reasons"])
        self.assertEqual(fake.calls, 0)
        self.assertEqual(sink.count, 0)

    def test_real_delegist_adapter_held_on_controlled_route(self):
        # The pinned real Delegist CLI is an unsupported controlled
        # route (opaque, no mediated hook): held with zero launches
        # even under a matching mediated host binding.
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        sink = FakeSink()
        fake = DelegistAdapter(self.fake.binary)
        outcome = self._execute_with(
            fake, admitted, plan_id, "cmd-tb03-real-opaque",
            internal_sink=sink)
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unenforceable", outcome["hold_reasons"])
        self.assertEqual(sink.count, 0)
        self.assertEqual(outcome["launches"], 0)

    def test_counting_sender_without_binding_stays_opaque(self):
        # Sender-level: no trusted binding => opaque mode; the same
        # adapter under an explicit mediated binding => mediated.
        fake = MediatedFake(send_count=1)
        unbound = CountingSender(fake, bound=1)
        self.assertEqual(unbound.fanout_mode, "opaque")
        self.assertIsNone(unbound.cap_max)
        bound_sender = CountingSender(fake, bound=1, host_binding=_mediated_binding(), admission={"launcher_agent": "codex", "adapter_executable": "codex-acp", "adapter_version": "2.13.0"})
        self.assertEqual(bound_sender.fanout_mode, "mediated")
        # A valid binding without the protected admission row must
        # not yield a non-opaque mode at sender level either.
        admissionless = CountingSender(fake, bound=1, host_binding=_mediated_binding())
        self.assertEqual(admissionless.fanout_mode, "opaque")
        self.assertIsNone(admissionless.cap_max)

    def test_tb03_binding_validation_rejects_malformed_records(self):
        with self.assertRaises(ValueError):
            HostAdapterBinding(
                launcher_agent="codex", adapter_executable="codex-acp",
                adapter_version="2.13.0", fanout_enforcement="declared")
        with self.assertRaises(ValueError):
            HostAdapterBinding(
                launcher_agent="codex", adapter_executable="codex-acp",
                adapter_version="2.13.0", fanout_enforcement="bounded")
        with self.assertRaises(ValueError):
            HostAdapterBinding(
                launcher_agent="", adapter_executable="codex-acp",
                adapter_version="2.13.0", fanout_enforcement="mediated")

    def test_tb03_concurrent_mediated_claims_cap_one_single_arrival(self):
        # TB03 AC3: two concurrent mediated dispatch claims on the
        # same admission under cap one. The store serializes the
        # intent claim, so exactly one invocation reaches the
        # adapter and exactly one send arrives at the independent
        # host sink; the loser never delivers.
        from factorist.execution import ExecutionService
        from factorist.store import RequestStore, load_mapping, resolve_principal

        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        sink = FakeSink()
        fakes = []
        outcomes = []
        barrier = threading.Barrier(2)

        def run(command_id):
            fake = MediatedFake(send_count=1)
            fake.binary = self.fake.binary
            fakes.append(fake)
            store = RequestStore(self.db)
            try:
                actor = resolve_principal(load_mapping(self.mapping_path), "os:olga")
                service = ExecutionService(
                    store, fake, self.target, self.adapter_path,
                    Path(self.tmp.name) / f"ws-{command_id}",
                    max_snapshot_age_seconds=3600,
                    synthetic_clock=True,
                    host_adapter_binding=self.host_binding,
                )
                barrier.wait(timeout=10)
                result = service.execute(
                    actor, command_id,
                    self._execute_payload(admitted, plan_id),
                    NOW,
                    internal_sink=sink,
                )
                outcomes.append(("returned", result.get("state")))
            except Exception as exc:  # noqa: BLE001 - asserted via outcomes
                outcomes.append(("raised", type(exc).__name__))
            finally:
                store.close()

        threads = [
            threading.Thread(target=run, args=("cmd-tb03-race-a",)),
            threading.Thread(target=run, args=("cmd-tb03-race-b",)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(sum(f.calls for f in fakes), 1, outcomes)
        self.assertEqual(sink.count, 1, outcomes)

    def test_tb03_bounded_maximum_comes_from_binding_not_adapter(self):
        # Mutation pin: adapter declares max 1 but the HOST binding
        # guarantees only 3, wider than the reservation bound 1.
        # The gate must hold (binding wins); reading the adapter's
        # declaration instead would wrongly admit.
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        fake = BoundedFake(1)
        outcome = self._execute_with(
            fake, admitted, plan_id, "cmd-tb03-bounded-source",
            binding=_bounded_binding(3))
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unenforceable", outcome["hold_reasons"])
        self.assertEqual(fake.calls, 0)

    def test_tb03_launcher_agent_mismatch_denied(self):
        # Mutation pin: launcher_agent is compared against the
        # admission row in isolation (executable/version/adapter
        # version all match; only the launcher differs).
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        sink = FakeSink()
        fake = MediatedFake(send_count=1)
        wrong_launcher = HostAdapterBinding(
            launcher_agent="evil-agent", adapter_executable="codex-acp",
            adapter_version="2.13.0", fanout_enforcement="mediated")
        outcome = self._execute_with(
            fake, admitted, plan_id, "cmd-tb03-launcher-mismatch",
            internal_sink=sink, binding=wrong_launcher)
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unenforceable", outcome["hold_reasons"])
        self.assertEqual(fake.calls, 0)
        self.assertEqual(sink.count, 0)

    def test_tb03_admission_version_mismatch_isolated(self):
        # Mutation pin: binding version matches the concrete
        # adapter's version (9.9.9) but not the admitted catalog
        # version (2.13.0): held by the admission comparison alone.
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        sink = FakeSink()
        fake = MediatedFake(send_count=1)
        fake.adapter_version = "9.9.9"
        drifted_both = HostAdapterBinding(
            launcher_agent="codex", adapter_executable="codex-acp",
            adapter_version="9.9.9", fanout_enforcement="mediated")
        outcome = self._execute_with(
            fake, admitted, plan_id, "cmd-tb03-adm-version-mismatch",
            internal_sink=sink, binding=drifted_both)
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unenforceable", outcome["hold_reasons"])
        self.assertEqual(fake.calls, 0)
        self.assertEqual(sink.count, 0)

    def test_tb03_unauthenticated_fanout_capability_ignored(self):
        # Sender-level: a caller-supplied fanout_capability without
        # the gate token must not grant mediated mode.
        fake = MediatedFake(send_count=1)
        sender = CountingSender(fake, bound=1, fanout_capability=("mediated", None))
        self.assertEqual(sender.fanout_mode, "opaque")
        self.assertIsNone(sender.cap_max)

    def test_tb03_bounded_cap_max_enforced_at_sender(self):
        # Sender-level: bounded host guarantee (1) is enforced even
        # when the reservation bound (3) would allow more sends.
        from factorist.execution import FanoutExceeded

        fake = MediatedFake(send_count=2)
        sender = CountingSender(fake, bound=3, host_binding=_bounded_binding(1), admission={"launcher_agent": "codex", "adapter_executable": "codex-acp", "adapter_version": "2.13.0"})
        self.assertEqual(sender.fanout_mode, "bounded")
        self.assertEqual(sender.cap_max, 1)
        with self.assertRaises(FanoutExceeded):
            sender.run_once([], {})
