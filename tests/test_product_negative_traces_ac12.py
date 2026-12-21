"""P12-AC12: seven isolated negative traces with reopen-after-trace.

Offline, synthetic only. Each trace runs isolated, then the
database is closed and reopened BEFORE durable outcomes are
checked. Launches (log lines), adapter invocations, attempted
sends (capability entries) and delivered requests (independent
endpoint arrivals reached only after enforcement) are counted
separately and never inferred from product counters, with
setup phases separated by baseline snapshots. P12-TB04: the
delivered count comes from the endpoint sink below, replacing
the former pre-forward count that mislabeled attempts as sends.
"""

import copy
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.acceptance import AcceptanceService
from factorist.admission import AdmissionService
from factorist.execution import ExecutionService, HostAdapterBinding
from factorist.freshness import to_epoch
from factorist.handoff import HandoffService
from factorist.store import AdmissionDenied, Forbidden, PrerequisiteMissing, RequestStore
from test_product_rehearsal_p12w import ALLOWANCE_KEY, P12WRehearsalTest
from test_product_verification import CATALOG, FIXTURE, NOW, patched_validator

FIXED_WINDOW_KEY = f"{int(to_epoch('2025-01-01T00:00:00Z'))}:{int(to_epoch('2030-01-01T00:00:00Z'))}"


class _EndpointSink:
    """Independent endpoint oracle (TB04).

    Reached only after the sender limit check and host sink
    guard admit a send. Counts actual arrivals here; never
    derived from product counters or journals.
    """

    def __init__(self):
        self.count = 0
        self.payloads = []

    def __call__(self, payload=None):
        self.count += 1
        self.payloads.append(payload)
        return payload


class NegativeTracesAC12Test(P12WRehearsalTest):
    def setUp(self):
        super().setUp()
        # TB04: attempted sends are counted at capability entry
        # (honestly labeled attempts, including any later refusal);
        # delivered requests are counted ONLY at the independent
        # endpoint sink passed as internal_sink, reached after
        # enforcement. The endpoint object outlives store reopens.
        self._attempted_sends = {"n": 0}
        self._endpoint = _EndpointSink()
        original_setter = self.fake.set_internal_sender

        def counting_setter(sender):
            def wrapped(*args, **kwargs):
                self._attempted_sends["n"] += 1
                return sender(*args, **kwargs)
            return original_setter(wrapped)

        self.fake.set_internal_sender = counting_setter

    def execute(self, modifies, command_id="cmd-exec-1", allowed=None):
        # Every dispatch in these traces delivers to the independent
        # endpoint oracle (TB04), including after _reopen replaces
        # the execution service.
        return super().execute(
            modifies, command_id=command_id, allowed=allowed,
            internal_sink=self._endpoint,
        )

    def _counters(self):
        """(invocations, launches, attempted sends, delivered arrivals)."""
        launches = 0
        try:
            launches = len(self.fake.log_path.read_text(encoding="utf-8").splitlines())
        except FileNotFoundError:
            launches = 0
        return (self.fake.calls, launches, self._attempted_sends["n"], self._endpoint.count)

    def _assert_delta(self, before, expected):
        after = self._counters()
        delta = tuple(a - b for a, b in zip(after, before))
        self.assertEqual(delta, expected, f"counters {before} -> {after}")

    def _reopen(self):
        self.store.close()
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        self.store = reopened
        self.handoff = HandoffService(reopened)
        self.execution = ExecutionService(
            reopened, self.fake, self.target, self.adapter_path,
            Path(self.tmp.name) / "workspaces-ac12",
            max_snapshot_age_seconds=3600, synthetic_clock=True,
            host_adapter_binding=HostAdapterBinding(
                launcher_agent="codex", adapter_executable="codex-acp",
                adapter_version="2.13.0", fanout_enforcement="mediated"),
        )
        self.acceptance = AcceptanceService(reopened, self.sync_adapter)
        return reopened

    def _slot_admission(self):
        row = self.store._conn.execute(
            "SELECT admission_id FROM slot_state WHERE id = 1").fetchone()
        return row[0] if row else None

    def _execute_w1(self):
        outcome = self.execute({"scripts/validate_manifest.py": patched_validator()})
        self.assertEqual(outcome["state"], "completed", outcome)
        return outcome

    # 1. missing authority -------------------------------------------------
    def test_trace_missing_authority_reopen(self):
        self.assertEqual(self._counters(), (0, 0, 0, 0))
        self._execute_w1()
        self.assertEqual(self._counters(), (1, 1, 1, 1))  # setup launch separated
        baseline = self._counters()
        attempt = self.store.find_attempt_by_work(self.plan_id, "W1")
        snapshot = self.handoff.build_snapshot(
            self.actor("os:olga"), {"request_id": "R1", "work_id": "W1"}, NOW)
        captured_digest = snapshot["digest"]
        with self.assertRaises(Forbidden):
            self.handoff.preview_snapshot(self.actor("os:reader"), snapshot["snapshot_id"], NOW)
        with self.assertRaises(AdmissionDenied) as ctx:
            self.handoff.decide_snapshot(
                self.actor("os:olga"), "cmd-ac12-self-approve",
                {"snapshot_id": snapshot["snapshot_id"], "digest": captured_digest,
                 "recipient_principal_id": "reader", "expected_version": 0, "decision": "approved"},
                NOW, "self approval attempt")
        self.assertEqual(ctx.exception.fields["reason"], "self_approval")
        response = self._mcp_read(self._mcp_adapter(), snapshot["snapshot_id"])
        self.assertEqual(response["error"]["data"]["reason"], "handoff_access_denied")
        self._assert_delta(baseline, (0, 0, 0, 0))

        reopened = self._reopen()
        with self.assertRaises(Forbidden):
            self.handoff.preview_snapshot(self.actor("os:reader"), snapshot["snapshot_id"], NOW)
        # Replay of the denied command after restart denies again.
        with self.assertRaises(AdmissionDenied) as ctx:
            self.handoff.decide_snapshot(
                self.actor("os:olga"), "cmd-ac12-self-approve",
                {"snapshot_id": snapshot["snapshot_id"], "digest": captured_digest,
                 "recipient_principal_id": "reader", "expected_version": 0, "decision": "approved"},
                NOW, "self approval attempt")
        self.assertEqual(ctx.exception.fields["reason"], "self_approval")
        approvals = reopened._conn.execute(
            "SELECT COUNT(*) FROM handoff_approvals WHERE snapshot_id = ?",
            (snapshot["snapshot_id"],)).fetchone()[0]
        self.assertEqual(approvals, 0)
        row = reopened._conn.execute(
            "SELECT digest FROM handoff_snapshots WHERE snapshot_id = ?",
            (snapshot["snapshot_id"],)).fetchone()
        self.assertEqual(row[0], captured_digest)
        response = self._mcp_read(self._mcp_adapter(store=reopened), snapshot["snapshot_id"])
        self.assertEqual(response["error"]["data"]["reason"], "handoff_access_denied")
        self._assert_delta(baseline, (0, 0, 0, 0))
        stored = reopened.get_attempt(self.actor("os:olga"), attempt["attempt_id"], NOW)
        self.assertEqual(stored["state"], "completed")

    # 2. stale evidence ------------------------------------------------------
    def test_trace_stale_evidence_reopen(self):
        self.assertEqual(self._counters(), (0, 0, 0, 0))
        baseline = self._counters()
        slot_before = self._slot_admission()
        service = AdmissionService(
            self.store, self.admission.allocist, CATALOG, max_snapshot_age_seconds=10)
        outcome = service.admit(
            self.actor("os:olga"), "cmd-ac12-stale",
            {
                "request_id": "R1", "plan_id": self.plan_id, "work_id": "W2",
                "product_id": "factorist", "allocist_input": copy.deepcopy(FIXTURE),
                "required_account": "acct",
            },
            NOW,
        )
        self.assertFalse(outcome["admitted"], outcome)
        self.assertEqual(outcome["reason"], "stale_snapshot")
        self._assert_delta(baseline, (0, 0, 0, 0))

        reopened = self._reopen()
        self.assertIsNone(reopened.find_admission_by_work(self.plan_id, "W2"))
        reservations = reopened._conn.execute(
            "SELECT COUNT(*) FROM allowance_reservations").fetchone()[0]
        self.assertEqual(reservations, 0)
        self.assertEqual(self._slot_admission(), slot_before)
        balances = reopened.allowance_balances(ALLOWANCE_KEY, FIXED_WINDOW_KEY)
        self.assertEqual((balances["confirmed"], balances["outstanding"]), (0, 0))
        self._assert_delta(baseline, (0, 0, 0, 0))

    # 3. quota exhaustion ----------------------------------------------------
    def test_trace_quota_exhaustion_reopen(self):
        self.assertEqual(self._counters(), (0, 0, 0, 0))
        baseline = self._counters()
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit_w2_with_reservation(max_bound=200)
        self.assertEqual(ctx.exception.fields["reason"], "insufficient_capacity")
        # Exactly the helper's prelude W1 launch (asserted completed
        # inside the helper): 1 invocation, 1 launch, 1 send. The
        # denied W2 admission contributed zero of each.
        self._assert_delta(baseline, (1, 1, 1, 1))

        reopened = self._reopen()
        rows = reopened._conn.execute(
            "SELECT COUNT(*) FROM allowance_reservations WHERE operation_id = 'op-rehearsal-1'"
        ).fetchone()[0]
        self.assertEqual(rows, 0)
        w2_admissions = reopened._conn.execute(
            "SELECT COUNT(*) FROM admissions WHERE work_id = 'W2'").fetchone()[0]
        self.assertEqual(w2_admissions, 0)
        balances = reopened.allowance_balances(ALLOWANCE_KEY, FIXED_WINDOW_KEY)
        self.assertEqual((balances["confirmed"], balances["outstanding"]), (0, 0))
        self.assertIsNone(self._slot_admission())
        self._assert_delta(baseline, (1, 1, 1, 1))

    # 4. model substitution --------------------------------------------------
    def test_trace_model_substitution_reopen_replay(self):
        self.assertEqual(self._counters(), (0, 0, 0, 0))
        baseline = self._counters()
        self.fake.report = {
            "model_selection": {
                "requested": "demo/m",
                "selected_after": "demo/other",
                "compliance": "unverified",
            },
            "exit_code": 0,
        }
        outcome = self.execute({"scripts/validate_manifest.py": patched_validator()})
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("model_substitution", outcome["hold_reasons"])
        self._assert_delta(baseline, (1, 1, 1, 1))
        attempt_id = outcome["attempt_id"]

        reopened = self._reopen()
        stored = reopened.find_attempt_by_work(self.plan_id, "W1")
        self.assertEqual(stored["attempt_id"], attempt_id)
        self.assertEqual(stored["state"], "held")
        self.assertEqual(stored["receipt_status"], "completed")
        self.assertEqual(stored["identity_evidence"], "present")
        self.assertIn("model_substitution", json.loads(stored["hold_reasons_json"]))
        self._assert_delta(baseline, (1, 1, 1, 1))
        # Replay of the same execute command after restart: no resend.
        replayed = self.execute({"scripts/validate_manifest.py": patched_validator()})
        self.assertTrue(replayed.get("replayed"), replayed)
        self._assert_delta(baseline, (1, 1, 1, 1))

    # 5. unmatched charges ---------------------------------------------------
    def test_trace_unmatched_charges_reopen(self):
        admitted = self._admit_w2_with_reservation()
        attempt, verification = self._execute_and_verify_w2(admitted)
        # Setup separated: prelude W1 + W2 = 2 of each counter.
        self.assertEqual(self._counters(), (2, 2, 2, 2))
        baseline = self._counters()
        self._record_all(attempt, admitted, skip_kinds=("billing_line",))
        result = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-ac12-unmatched", attempt["attempt_id"], NOW)
        self.assertEqual(result["status"], "unresolved")
        self.assertIn("missing_record:billing_line", result["reasons"])
        self._assert_delta(baseline, (0, 0, 0, 0))

        reopened = self._reopen()
        reservation = reopened.get_allowance_reservation(ALLOWANCE_KEY, "op-rehearsal-1")
        self.assertEqual(reservation["state"], "outstanding")
        balances = reopened.allowance_balances(ALLOWANCE_KEY, reservation["window_key"])
        self.assertEqual((balances["confirmed"], balances["outstanding"]), (0, 10))
        self.assertEqual(self._slot_admission(), admitted["admission_id"])
        latest = reopened.latest_reconciliation_result(attempt["attempt_id"])
        self.assertEqual(latest["status"], "unresolved")
        self.assertIn("missing_record:billing_line", latest["reasons"])
        with self.assertRaises(PrerequisiteMissing):
            self.acceptance.accept(
                self.actor("os:rhea"), "cmd-ac12-accept-unmatched",
                attempt["attempt_id"], verification["verification_id"], NOW)
        # Replayed reconciliation after restart: same unresolved hold.
        replayed = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-ac12-unmatched-replay", attempt["attempt_id"], NOW)
        self.assertEqual(replayed["status"], "unresolved")
        self.assertIn("missing_record:billing_line", replayed["reasons"])
        self.assertEqual(self._reservation_state(reopened), "outstanding")
        self._assert_delta(baseline, (0, 0, 0, 0))

    def _reservation_state(self, store):
        return store.get_allowance_reservation(ALLOWANCE_KEY, "op-rehearsal-1")["state"]

    # 6. changed snapshot ------------------------------------------------------
    def test_trace_changed_snapshot_reopen(self):
        self.assertEqual(self._counters(), (0, 0, 0, 0))
        self._execute_w1()
        self.assertEqual(self._counters(), (1, 1, 1, 1))
        baseline = self._counters()
        snapshot = self.handoff.build_snapshot(
            self.actor("os:olga"), {"request_id": "R1", "work_id": "W1"}, NOW)
        captured_digest = snapshot["digest"]
        captured_title = snapshot["content"]["work"]["title"]
        tampered = json.loads(json.dumps(snapshot["content"]))
        tampered["work"]["title"] = "Tampered title"
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.create_handoff_snapshot(
                self.actor("os:olga"), tampered, snapshot["digest"], NOW)
        self.assertEqual(ctx.exception.fields["reason"], "snapshot_digest_mismatch")
        with self.assertRaises(AdmissionDenied) as ctx:
            self.handoff.decide_snapshot(
                self.actor("os:owner"), "cmd-ac12-tamper-approve",
                {"snapshot_id": snapshot["snapshot_id"], "digest": "0" * 64,
                 "recipient_principal_id": "reader", "expected_version": 0, "decision": "approved"},
                NOW, "tampered digest approval attempt")
        self.assertEqual(ctx.exception.fields["reason"], "handoff_digest_mismatch")
        self._assert_delta(baseline, (0, 0, 0, 0))

        reopened = self._reopen()
        # Replay both denied operations after restart: same denials.
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.create_handoff_snapshot(
                self.actor("os:olga"), tampered, snapshot["digest"], NOW)
        self.assertEqual(ctx.exception.fields["reason"], "snapshot_digest_mismatch")
        with self.assertRaises(AdmissionDenied) as ctx:
            self.handoff.decide_snapshot(
                self.actor("os:owner"), "cmd-ac12-tamper-approve",
                {"snapshot_id": snapshot["snapshot_id"], "digest": "0" * 64,
                 "recipient_principal_id": "reader", "expected_version": 0, "decision": "approved"},
                NOW, "tampered digest approval attempt")
        self.assertEqual(ctx.exception.fields["reason"], "handoff_digest_mismatch")
        row = reopened._conn.execute(
            "SELECT digest, content_json FROM handoff_snapshots WHERE snapshot_id = ?",
            (snapshot["snapshot_id"],)).fetchone()
        self.assertEqual(row[0], captured_digest)
        self.assertEqual(json.loads(row[1])["work"]["title"], captured_title)
        approvals = reopened._conn.execute(
            "SELECT COUNT(*) FROM handoff_approvals WHERE snapshot_id = ?",
            (snapshot["snapshot_id"],)).fetchone()[0]
        self.assertEqual(approvals, 0)
        snapshots = reopened._conn.execute(
            "SELECT COUNT(*) FROM handoff_snapshots").fetchone()[0]
        self.assertEqual(snapshots, 1)
        response = self._mcp_read(self._mcp_adapter(store=reopened), snapshot["snapshot_id"])
        self.assertEqual(response["error"]["data"]["reason"], "handoff_access_denied")
        self._assert_delta(baseline, (0, 0, 0, 0))

    # 7. revoked access ---------------------------------------------------------
    def test_trace_revoked_access_reopen(self):
        self.assertEqual(self._counters(), (0, 0, 0, 0))
        self._execute_w1()
        self.assertEqual(self._counters(), (1, 1, 1, 1))
        baseline = self._counters()
        snapshot = self.handoff.build_snapshot(
            self.actor("os:olga"), {"request_id": "R1", "work_id": "W1"}, NOW)
        self.handoff.decide_snapshot(
            self.actor("os:owner"), "cmd-ac12-revoke-approve",
            {"snapshot_id": snapshot["snapshot_id"], "digest": snapshot["digest"],
             "recipient_principal_id": "reader", "expected_version": 0, "decision": "approved"},
            NOW, "approve before revocation trace")
        grant = self.handoff.issue_grant(
            self.actor("os:owner"), "cmd-ac12-revoke-grant",
            {"snapshot_id": snapshot["snapshot_id"], "digest": snapshot["digest"],
             "recipient_principal_id": "reader", "expires_at": "2026-01-01T23:00:00Z"},
            NOW)
        ok = self._mcp_read(self._mcp_adapter(), snapshot["snapshot_id"])
        self.assertIn("result", ok, ok)
        self.handoff.revoke_grant(
            self.actor("os:owner"), "cmd-ac12-revoke",
            {"grant_row_id": grant["grant_row_id"]}, NOW, "revocation trace")
        self._assert_delta(baseline, (0, 0, 0, 0))

        reopened = self._reopen()
        response = self._mcp_read(self._mcp_adapter(store=reopened), snapshot["snapshot_id"])
        self.assertEqual(response["error"]["data"]["reason"], "grant_revoked")
        self.assertNotIn("result", response)
        response = self._mcp_read(self._mcp_adapter(store=reopened), snapshot["snapshot_id"])
        self.assertEqual(response["error"]["data"]["reason"], "grant_revoked")
        grant_row = reopened._conn.execute(
            "SELECT revoked_at FROM handoff_grants WHERE grant_row_id = ?",
            (grant["grant_row_id"],)).fetchone()
        self.assertIsNotNone(grant_row[0])
        grants = reopened._conn.execute(
            "SELECT COUNT(*) FROM handoff_grants WHERE snapshot_id = ?",
            (snapshot["snapshot_id"],)).fetchone()[0]
        self.assertEqual(grants, 1)
        self._assert_delta(baseline, (0, 0, 0, 0))


class CapOneEndpointArrivalTest(P12WRehearsalTest):
    """P12-TB04 AC2: attempted sends != delivered arrivals.

    The endpoint sink is reached only after enforcement; it is the
    only arrival oracle. Product counters are never used as sink
    truth.
    """

    def setUp(self):
        super().setUp()
        self._endpoint = _EndpointSink()
        self._attempted = {"n": 0}
        original_setter = self.fake.set_internal_sender

        def counting_setter(sender):
            def wrapped(*args, **kwargs):
                self._attempted["n"] += 1
                return sender(*args, **kwargs)
            return original_setter(wrapped)

        self.fake.set_internal_sender = counting_setter

    def _run_dispatch(self, fake, internal_sink=None, command_id=None):
        admitted = self.admitted
        fake.report = {"exit_code": 0}
        binding = HostAdapterBinding(
            launcher_agent="codex", adapter_executable="codex-acp",
            adapter_version="2.13.0", fanout_enforcement="bounded",
            max_internal_requests_per_invocation=1,
        )
        # Build an isolated execution service so we can inject a
        # purpose-built fake without disturbing fixture state.
        exec_svc = ExecutionService(
            self.store, fake, self.target, self.adapter_path,
            Path(self.tmp.name) / f"ws-{command_id or id(fake)}",
            host_adapter_binding=binding,
            synthetic_clock=True,
        )
        return exec_svc.execute(
            self.actor("os:olga"),
            command_id or f"cmd-cap1-{id(fake)}-{internal_sink is not None}",
            {
                "admission_id": admitted["admission_id"],
                "plan_id": self.plan_id,
                "work_id": "W1",
                "product_id": "factorist",
                "selector": "demo/m",
                "expected_base_commit": self.base_commit,
                "target": {"repo": "factorist", "base_commit": self.base_commit},
                "allowed_paths": ["scripts/validate_manifest.py"],
                "freshness_evidence": {
                    "evaluated_at": FIXTURE["evaluated_at"],
                    "availability": FIXTURE["state"]["resources"]["A"]["availability"],
                    "discovery": FIXTURE["state"]["resources"]["A"]["discovery"],
                },
            },
            NOW,
            internal_sink=internal_sink,
        )

    def test_two_attempts_one_arrival_one_refusal(self):
        # Adapter tries to send twice under cap one.
        class TwoSendFake:
            fanout_enforcement = "mediated"
            adapter_version = "2.13.0"
            def __init__(self, binary):
                self.calls = 0
                self._sender = None
                self.report = {"exit_code": 0}
                self.binary = str(binary)
            def set_internal_sender(self, sender):
                self._sender = sender
            def run_once(self, argv, env, timeout=600):
                self.calls += 1
                # two attempts through the real sender
                try:
                    self._sender("req-1")
                except Exception:
                    pass
                try:
                    self._sender("req-2")
                except Exception:
                    raise
                class R:
                    returncode = 0
                    stdout = ""
                return R()

        endpoint = _EndpointSink()
        fake = TwoSendFake(self.adapter_path)
        # wrap sender to count attempts independently
        attempted = {"n": 0}
        orig = fake.set_internal_sender
        def setter(sender):
            def wrapped(*a, **k):
                attempted["n"] += 1
                return sender(*a, **k)
            return orig(wrapped)
        fake.set_internal_sender = setter

        outcome = self._run_dispatch(fake, internal_sink=endpoint, command_id="cmd-cap1-two-attempts")
        # Enforcement refused the second attempt (adapter surfaced it).
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_exceeded", outcome["hold_reasons"])
        # Two capability entries (attempts), one endpoint arrival, one refusal.
        self.assertEqual(attempted["n"], 2)
        self.assertEqual(endpoint.count, 1)
        # Durable evidence: admitted send count is recorded on the
        # attempt; endpoint arrival is the independent oracle (never
        # derived from product counters).
        stored = self.store.get_attempt(self.actor("os:olga"), outcome["attempt_id"], NOW)
        self.assertEqual(stored["internal_calls"], 1)
        # Bounded mode keeps internal_sends unknown in the durable
        # attempt record (only mediated reports a known count).
        self.assertIsNone(stored["internal_sends"])
        self.assertEqual(len(endpoint.payloads), 1)

    def test_failure_before_endpoint_counts_no_arrival(self):
        class FailBeforeEndpoint:
            def __init__(self):
                self.count = 0
            def __call__(self, payload=None):
                raise RuntimeError("network down before endpoint")
                self.count += 1  # unreachable: proves no arrival recorded
        endpoint = FailBeforeEndpoint()
        # use normal single-send fake
        fake = self.fake
        fake.modifies = {}
        try:
            outcome = self._run_dispatch(fake, internal_sink=endpoint, command_id="cmd-cap1-before-endpoint")
        except RuntimeError:
            outcome = None
        # Endpoint raised before recording arrival: no arrival counted.
        self.assertEqual(endpoint.count, 0)
        if outcome is not None:
            self.assertNotEqual(outcome["state"], "completed")
        # Durable evidence: pre-send boundary was recorded (one invocation
        # crossed into the sender) but no completed/confirmed send outcome.
        stored = self.store.find_attempt_by_work(self.plan_id, "W1")
        self.assertIsNotNone(stored)
        self.assertEqual(stored["internal_calls"], 1)
        self.assertIsNone(stored["internal_sends"])
        self.assertNotEqual(stored["state"], "completed")

    def test_interrupted_response_after_arrival_keeps_arrival(self):
        class InterruptAfterArrival:
            def __init__(self):
                self.count = 0
            def __call__(self, payload=None):
                self.count += 1
                raise RuntimeError("response interrupted after arrival")
        endpoint = InterruptAfterArrival()
        fake = self.fake
        fake.modifies = {}
        try:
            outcome = self._run_dispatch(fake, internal_sink=endpoint, command_id="cmd-cap1-interrupted-after-arrival")
        except RuntimeError:
            outcome = None
        # Arrival happened (endpoint counted) but caller saw interruption.
        self.assertEqual(endpoint.count, 1)
        # The interrupted response means the caller did not get a clean
        # completion; durable evidence must not claim a completed send.
        if outcome is not None:
            self.assertNotEqual(outcome["state"], "completed")
        # Durable record: boundary markers exist from the admitted send, but
        # the interrupted response prevented a completed durable outcome.
        attempt = self.store.find_attempt_by_work(self.plan_id, "W1")
        self.assertIsNotNone(attempt)
        self.assertEqual(attempt["internal_calls"], 1)
        self.assertIsNone(attempt["internal_sends"])
        self.assertNotEqual(attempt["state"], "completed")
        # No verified receipt identity was committed after interruption.
        self.assertNotEqual(attempt.get("identity_evidence"), "verified")
