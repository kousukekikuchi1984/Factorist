"""P12-AC12: seven isolated negative traces with reopen-after-trace.

Offline, synthetic only. Each trace runs isolated, then the
database is closed and reopened BEFORE durable outcomes are
checked. Adapter invocations, launch-log lines, and actual fake
sink sends are counted independently from the fake itself (never
inferred from product counters), with setup phases separated by
baseline snapshots.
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


class NegativeTracesAC12Test(P12WRehearsalTest):
    def setUp(self):
        super().setUp()
        # Count actual fake sink sends independently: wrap the
        # mediated sender the execution service installs.
        self._sink_sends = {"n": 0}
        original_setter = self.fake.set_internal_sender

        def counting_setter(sender):
            def wrapped(*args, **kwargs):
                self._sink_sends["n"] += 1
                return sender(*args, **kwargs)
            return original_setter(wrapped)

        self.fake.set_internal_sender = counting_setter

    def _counters(self):
        """(adapter invocations, launch-log lines, actual sink sends)."""
        launches = 0
        try:
            launches = len(self.fake.log_path.read_text(encoding="utf-8").splitlines())
        except FileNotFoundError:
            launches = 0
        return (self.fake.calls, launches, self._sink_sends["n"])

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
        self.assertEqual(self._counters(), (0, 0, 0))
        self._execute_w1()
        self.assertEqual(self._counters(), (1, 1, 1))  # setup launch separated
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
        self._assert_delta(baseline, (0, 0, 0))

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
        self._assert_delta(baseline, (0, 0, 0))
        stored = reopened.get_attempt(self.actor("os:olga"), attempt["attempt_id"], NOW)
        self.assertEqual(stored["state"], "completed")

    # 2. stale evidence ------------------------------------------------------
    def test_trace_stale_evidence_reopen(self):
        self.assertEqual(self._counters(), (0, 0, 0))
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
        self._assert_delta(baseline, (0, 0, 0))

        reopened = self._reopen()
        self.assertIsNone(reopened.find_admission_by_work(self.plan_id, "W2"))
        reservations = reopened._conn.execute(
            "SELECT COUNT(*) FROM allowance_reservations").fetchone()[0]
        self.assertEqual(reservations, 0)
        self.assertEqual(self._slot_admission(), slot_before)
        balances = reopened.allowance_balances(ALLOWANCE_KEY, FIXED_WINDOW_KEY)
        self.assertEqual((balances["confirmed"], balances["outstanding"]), (0, 0))
        self._assert_delta(baseline, (0, 0, 0))

    # 3. quota exhaustion ----------------------------------------------------
    def test_trace_quota_exhaustion_reopen(self):
        self.assertEqual(self._counters(), (0, 0, 0))
        baseline = self._counters()
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit_w2_with_reservation(max_bound=200)
        self.assertEqual(ctx.exception.fields["reason"], "insufficient_capacity")
        # Exactly the helper's prelude W1 launch (asserted completed
        # inside the helper): 1 invocation, 1 launch, 1 send. The
        # denied W2 admission contributed zero of each.
        self._assert_delta(baseline, (1, 1, 1))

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
        self._assert_delta(baseline, (1, 1, 1))

    # 4. model substitution --------------------------------------------------
    def test_trace_model_substitution_reopen_replay(self):
        self.assertEqual(self._counters(), (0, 0, 0))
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
        self._assert_delta(baseline, (1, 1, 1))
        attempt_id = outcome["attempt_id"]

        reopened = self._reopen()
        stored = reopened.find_attempt_by_work(self.plan_id, "W1")
        self.assertEqual(stored["attempt_id"], attempt_id)
        self.assertEqual(stored["state"], "held")
        self.assertEqual(stored["receipt_status"], "completed")
        self.assertEqual(stored["identity_evidence"], "present")
        self.assertIn("model_substitution", json.loads(stored["hold_reasons_json"]))
        self._assert_delta(baseline, (1, 1, 1))
        # Replay of the same execute command after restart: no resend.
        replayed = self.execute({"scripts/validate_manifest.py": patched_validator()})
        self.assertTrue(replayed.get("replayed"), replayed)
        self._assert_delta(baseline, (1, 1, 1))

    # 5. unmatched charges ---------------------------------------------------
    def test_trace_unmatched_charges_reopen(self):
        admitted = self._admit_w2_with_reservation()
        attempt, verification = self._execute_and_verify_w2(admitted)
        # Setup separated: prelude W1 + W2 = 2 of each counter.
        self.assertEqual(self._counters(), (2, 2, 2))
        baseline = self._counters()
        self._record_all(attempt, admitted, skip_kinds=("billing_line",))
        result = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-ac12-unmatched", attempt["attempt_id"], NOW)
        self.assertEqual(result["status"], "unresolved")
        self.assertIn("missing_record:billing_line", result["reasons"])
        self._assert_delta(baseline, (0, 0, 0))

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
        self._assert_delta(baseline, (0, 0, 0))

    def _reservation_state(self, store):
        return store.get_allowance_reservation(ALLOWANCE_KEY, "op-rehearsal-1")["state"]

    # 6. changed snapshot ------------------------------------------------------
    def test_trace_changed_snapshot_reopen(self):
        self.assertEqual(self._counters(), (0, 0, 0))
        self._execute_w1()
        self.assertEqual(self._counters(), (1, 1, 1))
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
        self._assert_delta(baseline, (0, 0, 0))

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
        self._assert_delta(baseline, (0, 0, 0))

    # 7. revoked access ---------------------------------------------------------
    def test_trace_revoked_access_reopen(self):
        self.assertEqual(self._counters(), (0, 0, 0))
        self._execute_w1()
        self.assertEqual(self._counters(), (1, 1, 1))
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
        self._assert_delta(baseline, (0, 0, 0))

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
        self._assert_delta(baseline, (0, 0, 0))
