"""P12-RM06: trusted internal fan-out enforcement at the sender.

Offline tests over synthetic principals with a counting fake
sender. The host CountingSender wraps the adapter and refuses
the first call beyond the proven reservation bound before it
reaches the sender; caller-supplied estimates cannot relax the
bound; observed internal calls are persisted separately from
Delegist launches; interruption/replay retains uncertain
exposure without resending.
"""

import copy
import hashlib
import json
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.approvals import compute_plan_digests  # noqa: E402
from factorist.execution import (  # noqa: E402
    CountingSender,
    ExecutionService,
    FanoutExceeded,
    HostAdapterBinding,
)
from factorist.store import AdmissionDenied, RequestStore  # noqa: E402
from test_product_execution import CompletedProcess  # noqa: E402
from test_product_verification import VerificationTestCase  # noqa: E402
from test_product_verification import FIXTURE, NOW, patched_validator  # noqa: E402

KEY = "allowance:synthetic-shared-001"


class CountingFake:
    """Adapter stand-in counting actual sender invocations."""

    binary = "fake-delegist"

    # P12-AC01: mediated sender is required (observer-only is insufficient).
    fanout_enforcement = "mediated"
    adapter_version = "2.13.0"

    def __init__(self, internal_calls=0):
        self.internal_calls = internal_calls
        self.calls = 0
        self._sender = None

    def set_internal_sender(self, sender):
        self._sender = sender

    def run_once(self, argv, env, timeout=600):
        self.calls += 1
        if self._sender is not None:
            self._sender("req")
        return CompletedProcess(0, json.dumps({"status": "completed", "id": "x", "report": None}))


class InternalFanoutTest(VerificationTestCase):
    def setUp(self):
        super().setUp()
        self._rev_counter = 0
        first = self.execute({"scripts/validate_manifest.py": patched_validator()})
        self.assertEqual(first["state"], "completed", first)
        self.execution.reconcile(
            self.actor("os:olga"), "cmd-reconcile-w1-prelude-rm06",
            first["attempt_id"], "accept_outcome", NOW,
        )

    def _policy_with_fanout(self, cap):
        plain = {
            "request_id": "R1",
            "product_id": "factorist",
            "mode": "supervised",
            "requirements": ["Compact display"],
            "specification_refs": [
                {
                    "source_id": "manifest-rule",
                    "revision": 1,
                    "digest": hashlib.sha256(b"rule").hexdigest(),
                }
            ],
            "criteria": ["summary stable"],
            "target": {
                "repo": "factorist",
                "base_commit": self.base_commit,
                "allowed_paths": ["scripts/validate_manifest.py"],
            },
            "budget": {"cap": "25", "currency": "USD"},
            "work_items": [
                {"work_id": "W1", "title": "Implement", "depends_on": []},
                {"work_id": "W2", "title": "Follow-up", "depends_on": ["W1"]},
            ],
        }
        budget_digest = compute_plan_digests(plain)["budget_digest"]
        return {
            "mode": "windowed",
            "allowance_key": KEY,
            "sharing": "shared",
            "scope_id": "scope:factorist",
            "unit": "request",
            "denominator": 1000,
            "currency": "USD",
            "window": {
                "kind": "fixed",
                "start": "2025-01-01T00:00:00Z",
                "end": "2030-01-01T00:00:00Z",
            },
            "enforcement": "provider_enforced",
            "evidence_source": "provider_entitlement",
            "fallback_unbounded": False,
            "warning_threshold": 900,
            "hard_limit": 990,
            "max_requests_per_operation": cap,
            "budget_revision_digest": budget_digest,
        }, plain

    def _admit_w2(self, cap, request_bound):
        policy, plain = self._policy_with_fanout(cap)
        semantic = {**plain, "allowance_policy": policy}
        self._rev_counter += 1
        n = self._rev_counter
        amended = self.approvals.amend_plan(
            self.actor("os:carol"), f"cmd-amend-rm06-{n}",
            {"plan_id": self.plan_id, **semantic}, NOW,
        )
        plan_id = amended["plan_id"]
        self.plan_id = plan_id
        self.approvals.approve_requirement(
            self.actor("os:paula"), f"cmd-req-rm06-{n}", plan_id, NOW
        )
        self.approvals.approve_plan(
            self.actor("os:leo"), f"cmd-planok-rm06-{n}", plan_id, NOW
        )
        self.approvals.approve_run(
            self.actor("os:olga"), f"cmd-run-w1-rm06-{n}", plan_id, "W1", NOW
        )
        self.approvals.record_work_pass(
            self.actor("os:olga"), f"cmd-pass-w1-rm06-{n}", plan_id, "W1", NOW
        )
        self.approvals.approve_run(
            self.actor("os:olga"), f"cmd-run-w2-rm06-{n}", plan_id, "W2", NOW
        )
        evidence = {
            "status": "measured",
            "value": 0,
            "unit": "request",
            "coverage": "whole_attempt",
            "source_kind": "provider_entitlement",
            "observed_at": "2025-12-31T00:00:00Z",
            "expires_at": "2027-01-01T00:00:00Z",
            "other_consumption": 0,
        }
        admitted = self.admission.admit(
            self.actor("os:olga"), f"cmd-admit-rm06-{n}",
            {
                "request_id": "R1",
                "plan_id": plan_id,
                "work_id": "W2",
                "product_id": "factorist",
                "required_account": "acct",
                "allocist_input": copy.deepcopy(FIXTURE),
                "allowance_evidence": evidence,
                "allowance_operation": {
                    "operation_id": f"op-rm06-{n}",
                    "max_bound": 10,
                    "request_bound": request_bound,
                },
            },
            NOW,
        )
        self.assertTrue(admitted["admitted"], admitted)
        return admitted, plan_id

    def _execute_payload(self, admitted, plan_id, **overrides):
        payload = {
            "admission_id": admitted["admission_id"],
            "plan_id": plan_id,
            "work_id": "W2",
            "product_id": "factorist",
            "selector": "demo/m",
            "expected_base_commit": self.base_commit,
            "target": {
                "repo": "factorist",
                "base_commit": self.base_commit,
                "allowed_paths": ["scripts/validate_manifest.py"],
            },
            "allowed_paths": ["scripts/validate_manifest.py"],
            "freshness_evidence": {
                "evaluated_at": FIXTURE["evaluated_at"],
                "availability": FIXTURE["state"]["resources"]["A"]["availability"],
                "discovery": FIXTURE["state"]["resources"]["A"]["discovery"],
            },
        }
        payload.update(overrides)
        return payload

    def test_multi_call_attempt_stops_first_excess_via_sender(self):
        # A multi-call adapter stand-in: the service sends once
        # per attempt through CountingSender; simulate the
        # sender-boundary refusal at unit level with the same
        # wrapper the service uses, asserting the reservation
        # bound reaches the sender (mutation-resistant).
        fake = CountingFake()
        seen_counts = []
        # TB03: explicit host binding (authorized positive fixture).
        binding = HostAdapterBinding(
            launcher_agent="codex", adapter_executable="codex-acp",
            adapter_version="2.13.0", fanout_enforcement="mediated")
        sender = CountingSender(fake, bound=2, on_invoke=seen_counts.append, host_binding=binding, admission={"launcher_agent": "codex", "adapter_executable": "codex-acp", "adapter_version": "2.13.0"})
        sender.run_once([], {})
        sender.run_once([], {})
        with self.assertRaises(FanoutExceeded):
            sender.run_once([], {})
        self.assertEqual(fake.calls, 2)
        # Instrumented mode: only actual internal-send markers.
        self.assertEqual(seen_counts, [1, 2])
        self.assertEqual(sender.observed_internal_calls, 2)

    def test_counting_sender_refuses_first_excess(self):
        fake = CountingFake()
        binding = HostAdapterBinding(
            launcher_agent="codex", adapter_executable="codex-acp",
            adapter_version="2.13.0", fanout_enforcement="mediated")
        sender = CountingSender(fake, bound=2, host_binding=binding, admission={"launcher_agent": "codex", "adapter_executable": "codex-acp", "adapter_version": "2.13.0"})
        sender.run_once([], {})
        sender.run_once([], {})
        with self.assertRaises(FanoutExceeded):
            sender.run_once([], {})
        self.assertEqual(fake.calls, 2)
        self.assertEqual(sender.count, 2)
        self.assertTrue(sender.enforceable)

    def test_false_low_estimate_cannot_relax_bound(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=2)
        # Execute through the real service with a counting fake
        # whose adapter would happily serve more calls; the
        # caller claims internal_calls=0 (false low).
        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        outcome = self.execution.execute(
            self.actor("os:olga"), "cmd-exec-rm06-falselow",
            self._execute_payload(admitted, plan_id, internal_calls=0),
            NOW,
        )
        # One Delegist launch, observed internal calls == 1 (the
        # single run_once), within bound 2.
        self.assertEqual(outcome["launches"], 1)
        self.assertEqual(outcome["internal_calls"], 1)
        attempt = self.store.get_attempt(
            self.actor("os:olga"), outcome["attempt_id"], NOW
        )
        self.assertEqual(attempt["internal_calls"], 1)

    def test_bound_zero_refuses_before_sender(self):
        # request_bound=0 is unknown/unbounded-for-dispatch and is
        # rejected at admission (and would be denied at gate) so it
        # cannot strand a reserved slot/reservation.
        before = self.fake.calls
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit_w2(cap=0, request_bound=0)
        self.assertEqual(ctx.exception.fields["reason"], "fanout_unbounded")
        self.assertEqual(self.fake.calls, before)
        rows = self.store._conn.execute("SELECT COUNT(*) FROM allowance_reservations").fetchone()[0]
        self.assertEqual(rows, 0)

    def test_sender_marker_persisted_before_adapter_call(self):
        # B1: the pre-send marker is durably written before the
        # adapter is invoked. A crash after send/classify gap is
        # still uncertain, but the marker proves send was attempted.
        admitted, plan_id = self._admit_w2(cap=3, request_bound=2)
        seen = {}
        class MarkerProbe:
            fanout_enforcement = "mediated"
            adapter_version = "2.13.0"

            def __init__(self, store, fake, binary):
                self.store = store
                self.fake = fake
                self.binary = binary
                self._sender = None

            def set_internal_sender(self, sender):
                # Wrap the mediated capability to observe durable state at send time.
                real = sender
                def wrapped_send(payload=None):
                    result = real(payload)
                    row = self.store._conn.execute(
                        "SELECT internal_calls, state FROM attempts WHERE plan_id=? AND work_id=?",
                        (plan_id, "W2"),
                    ).fetchone()
                    seen["during_send_internal_calls"] = row["internal_calls"]
                    seen["during_send_state"] = row["state"]
                    return result
                self.fake.set_internal_sender(wrapped_send)

            def run_once(self, argv, env, timeout=600):
                return self.fake.run_once(argv, env, timeout=timeout)
        probe = MarkerProbe(self.store, self.fake, self.fake.binary)
        self.execution.adapter = probe
        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        outcome = self.execution.execute(
            self.actor("os:olga"), "cmd-exec-rm06-marker",
            self._execute_payload(admitted, plan_id),
            NOW,
        )
        self.assertEqual(seen["during_send_internal_calls"], 1)
        self.assertEqual(seen["during_send_state"], "prepared")
        self.assertEqual(outcome["internal_calls"], 1)

    def test_replay_and_restart_preserve_counts(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=2)
        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        outcome = self.execution.execute(
            self.actor("os:olga"), "cmd-exec-rm06-replay",
            self._execute_payload(admitted, plan_id),
            NOW,
        )
        self.assertEqual(outcome["internal_calls"], 1)
        replayed = self.execution.execute(
            self.actor("os:olga"), "cmd-exec-rm06-replay",
            self._execute_payload(admitted, plan_id),
            NOW,
        )
        self.assertTrue(replayed.get("replayed"), replayed)
        self.assertEqual(replayed["internal_calls"], 1)
        # Restart: counts durable, no resend on replay.
        self.store.close()
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        attempt = reopened.get_attempt(
            self.actor("os:olga"), outcome["attempt_id"], NOW
        )
        self.assertEqual(attempt["internal_calls"], 1)

    def test_concurrent_dispatch_claims_serialize(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=2)
        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        outcomes = []
        barrier = threading.Barrier(2)

        def run(command_id):
            store = RequestStore(self.db)
            try:
                from factorist.store import load_mapping, resolve_principal

                actor = resolve_principal(load_mapping(self.mapping_path), "os:olga")
                service = ExecutionService(
                    store, self.fake, self.target, self.adapter_path,
                    Path(self.tmp.name) / f"ws-{command_id}",
                    max_snapshot_age_seconds=3600,
                 synthetic_clock=True,
                 host_adapter_binding=self.host_binding)
                barrier.wait(timeout=10)
                result = service.execute(
                    actor, command_id,
                    self._execute_payload(admitted, plan_id),
                    NOW,
                )
                outcomes.append(("ok", result.get("state"), result.get("internal_calls")))
            except Exception as exc:  # noqa: BLE001 - asserted via outcomes
                outcomes.append(("raised", type(exc).__name__))
            finally:
                store.close()

        threads = [
            threading.Thread(target=run, args=("cmd-race-rm06-a",)),
            threading.Thread(target=run, args=("cmd-race-rm06-b",)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertFalse(any(t.is_alive() for t in threads))
        ok = [o for o in outcomes if o[0] == "ok"]
        self.assertEqual(len(ok), 1, outcomes)
        self.assertEqual(ok[0][2], 1, outcomes)


if __name__ == "__main__":
    unittest.main()
