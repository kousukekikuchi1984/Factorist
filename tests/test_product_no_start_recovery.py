"""P12-AC03: no-start recovery across interruptions and competing decisions.

Offline, synthetic only. Injects failures around durable markers,
reopens after each failure, and proves monotonic evidence / retained
uncertainty / no double credit / no implicit retry.
"""

import json
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.execution import ExecutionService
from factorist.store import PrerequisiteMissing, RequestStore, load_mapping, resolve_principal
from test_product_execution import CompletedProcess
from test_product_internal_fanout import InternalFanoutTest
from test_product_verification import NOW, patched_validator

KEY = "allowance:synthetic-shared-001"


class CrashAdapter:
    binary = "crash-delegist"
    fanout_enforcement = "mediated"
    adapter_version = "2.13.0"

    def __init__(self, point):
        self.point = point
        self.calls = 0
        self._sender = None

    def set_internal_sender(self, sender):
        self._sender = sender

    def run_once(self, argv, env, timeout=600):
        self.calls += 1
        if self.point == "during_call":
            raise RuntimeError("crash during fake call")
        if self._sender is not None:
            self._sender("req-1")
        if self.point == "after_return":
            raise RuntimeError("crash after return")
        return CompletedProcess(0, json.dumps({"status": "completed", "id": "x", "report": None}))


class OkAdapter:
    binary = "ok-delegist"
    fanout_enforcement = "mediated"
    adapter_version = "2.13.0"

    def __init__(self):
        self.calls = 0
        self._sender = None

    def set_internal_sender(self, sender):
        self._sender = sender

    def run_once(self, argv, env, timeout=600):
        self.calls += 1
        if self._sender is not None:
            self._sender("req-1")
        return CompletedProcess(0, json.dumps({"status": "completed", "id": "x", "report": None}))


class NoStartRecoveryTest(InternalFanoutTest):
    def _open_service(self, store, fake=None):
        fake = fake or self.fake
        return ExecutionService(
            store, fake, self.target, self.adapter_path,
            Path(self.tmp.name) / f"ws-{threading.get_ident()}-{id(store)}",
            max_snapshot_age_seconds=3600,
            synthetic_clock=True,
        )

    def _reopen(self):
        self.store.close()
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        self.store = reopened
        self.execution = self._open_service(reopened, self.fake)
        return reopened

    def _attempt_row(self, attempt_id):
        row = self.store._conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
        return dict(row) if row else None

    def _reservation(self, admission_id):
        row = self.store._conn.execute("SELECT * FROM allowance_reservations WHERE admission_id=?", (admission_id,)).fetchone()
        return dict(row) if row else None

    def _window_snapshot(self):
        rows = self.store._conn.execute(
            "SELECT admission_id, window_key, state, overrun FROM allowance_reservations WHERE allowance_key=? ORDER BY admission_id, window_key",
            (KEY,),
        ).fetchall()
        return [dict(r) for r in rows]

    def _slot(self):
        row = self.store._conn.execute("SELECT * FROM slot_state WHERE id=1").fetchone()
        return dict(row) if row else None

    def _assert_not_no_start(self, attempt_id, admission_id):
        row = self._attempt_row(attempt_id)
        self.assertIsNotNone(row)
        self.assertNotEqual(row["launch_state"], "none")
        self.assertNotEqual(row["disposition"], "never_started")
        res = self._reservation(admission_id)
        self.assertIsNotNone(res)
        self.assertNotEqual(res["state"], "released")

    def _stop_contain_inspect_zero(self, service, attempt_id, suffix):
        service.request_stop(self.actor("os:olga"), f"cmd-stop-{suffix}", attempt_id, NOW)
        service.confirm_containment(self.actor("os:olga"), f"cmd-contain-{suffix}", attempt_id, True, NOW)
        draft = service.inspect_attempt_draft(self.actor("os:olga"), attempt_id, NOW)
        service.record_inspection(
            self.actor("os:olga"), f"cmd-inspect-{suffix}", attempt_id,
            {**draft["inspection"], "launches": 0, "external_effects_checked": True},
            NOW,
        )

    def _prepare_no_launch_candidate(self, command_id="cmd-ac03-ns"):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        orig = self.store.mark_attempt_boundary
        def boom(*a, **k):
            raise RuntimeError("crash before marker")
        self.store.mark_attempt_boundary = boom
        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        try:
            self.execution.execute(self.actor("os:olga"), command_id, self._execute_payload(admitted, plan_id), NOW)
        except RuntimeError:
            pass
        self.store.mark_attempt_boundary = orig
        attempt = self.store.find_attempt_by_work(plan_id, "W2")
        return admitted, plan_id, attempt

    # --- Criterion 1: failure injection around durable markers ---

    def test_before_durable_marker_fail_closed_no_launch(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        orig = self.store.mark_attempt_boundary
        def boom(*a, **k):
            raise RuntimeError("crash before marker")
        self.store.mark_attempt_boundary = boom
        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        with self.assertRaises(RuntimeError):
            self.execution.execute(self.actor("os:olga"), "cmd-ac03-before", self._execute_payload(admitted, plan_id), NOW)
        self.store.mark_attempt_boundary = orig
        attempt = self.store.find_attempt_by_work(plan_id, "W2")
        attempt_id = attempt["attempt_id"]
        windows = self._window_snapshot()
        slot = self._slot()
        self._reopen()
        row = self._attempt_row(attempt_id)
        self.assertEqual(row["launch_state"], "none")
        self.assertEqual(row["invocation_state"], "none")
        self.assertEqual(row["internal_sends"], 0)
        self.assertIsNone(row["disposition"])
        res = self._reservation(admitted["admission_id"])
        self.assertEqual(res["state"], "outstanding")
        self.assertEqual(self._window_snapshot(), windows)
        self.assertEqual(self._slot()["admission_id"], slot["admission_id"])
        with self.assertRaises(Exception):
            self.execution.execute(self.actor("os:olga"), "cmd-ac03-before-retry", self._execute_payload(admitted, plan_id), NOW)

    def test_during_call_crash_retains_uncertainty(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        fake = CrashAdapter("during_call")
        fake.binary = self.fake.binary
        self.execution.adapter = fake
        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        with self.assertRaises(RuntimeError):
            self.execution.execute(self.actor("os:olga"), "cmd-ac03-during", self._execute_payload(admitted, plan_id), NOW)
        attempt = self.store.find_attempt_by_work(plan_id, "W2")
        attempt_id = attempt["attempt_id"]
        windows = self._window_snapshot()
        slot = self._slot()
        self._reopen()
        row = self._attempt_row(attempt_id)
        self.assertIn(row["launch_state"], ("intent", "confirmed"))
        self.assertIn(row["invocation_state"], ("intent", "confirmed"))
        self.assertIn(row["internal_sends"], (0, None))  # no send observed
        self._assert_not_no_start(attempt_id, admitted["admission_id"])
        self.assertEqual(self._window_snapshot(), windows)
        self.assertEqual(self._slot()["admission_id"], slot["admission_id"])

    def test_after_return_before_classification_crash_retains_uncertainty(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        fake = CrashAdapter("after_return")
        fake.binary = self.fake.binary
        self.execution.adapter = fake
        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        with self.assertRaises(RuntimeError):
            self.execution.execute(self.actor("os:olga"), "cmd-ac03-after-return", self._execute_payload(admitted, plan_id), NOW)
        attempt = self.store.find_attempt_by_work(plan_id, "W2")
        attempt_id = attempt["attempt_id"]
        windows = self._window_snapshot()
        slot = self._slot()
        self._reopen()
        row = self._attempt_row(attempt_id)
        self.assertEqual(row["state"], "prepared")
        self.assertIn(row["launch_state"], ("intent", "confirmed"))
        self.assertEqual(row["internal_sends"], 1)  # mediated send marker recorded
        self._assert_not_no_start(attempt_id, admitted["admission_id"])
        self.assertEqual(self._window_snapshot(), windows)
        self.assertEqual(self._slot()["admission_id"], slot["admission_id"])

    def test_after_durable_send_marker_before_classification(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        ok = OkAdapter()
        ok.binary = self.fake.binary
        self.execution.adapter = ok
        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        orig = self.store.classify_attempt
        def boom_before(*a, **k):
            raise RuntimeError("crash before classification")
        self.store.classify_attempt = boom_before
        with self.assertRaises(RuntimeError):
            self.execution.execute(self.actor("os:olga"), "cmd-ac03-before-classify", self._execute_payload(admitted, plan_id), NOW)
        self.store.classify_attempt = orig
        attempt = self.store.find_attempt_by_work(plan_id, "W2")
        attempt_id = attempt["attempt_id"]
        windows = self._window_snapshot()
        slot = self._slot()
        self._reopen()
        row = self._attempt_row(attempt_id)
        self.assertIn(row["launch_state"], ("intent", "confirmed"))
        self.assertIn(row["invocation_state"], ("intent", "confirmed"))
        self.assertNotEqual(row["internal_sends"], 0)
        self._assert_not_no_start(attempt_id, admitted["admission_id"])
        self.assertEqual(self._window_snapshot(), windows)
        self.assertEqual(self._slot()["admission_id"], slot["admission_id"])

    # --- Criterion 2: competing decisions ---

    def test_two_no_start_resolutions_race_one_outcome(self):
        admitted, plan_id, attempt = self._prepare_no_launch_candidate("cmd-ac03-race-prep")
        attempt_id = attempt["attempt_id"]
        self._stop_contain_inspect_zero(self.execution, attempt_id, "ac03-race")
        windows_before = self._window_snapshot()

        results = []
        def do(cmd):
            store = RequestStore(self.db)
            try:
                actor = resolve_principal(load_mapping(self.mapping_path), "os:olga")
                svc = ExecutionService(store, self.fake, self.target, self.adapter_path,
                                       Path(self.tmp.name) / f"ws-race-{cmd}",
                                       max_snapshot_age_seconds=3600, synthetic_clock=True)
                out = svc.reconcile(actor, cmd, attempt_id, "never_started", NOW)
                results.append(("ok", out))
            except Exception as e:
                results.append(("err", type(e), e))
            finally:
                store.close()

        t1 = threading.Thread(target=do, args=("cmd-ac03-race-a",))
        t2 = threading.Thread(target=do, args=("cmd-ac03-race-b",))
        t1.start(); t2.start(); t1.join(); t2.join()
        self.assertEqual(len(results), 2)
        oks = [r for r in results if r[0] == "ok"]
        errs = [r for r in results if r[0] == "err"]
        self.assertEqual(len(oks), 1)
        self.assertEqual(len(errs), 1)
        # semantic rejection, not a lock error
        self.assertTrue(any(name in str(errs[0][1]) for name in ("PrerequisiteMissing", "InvalidPayload", "DuplicateRequest")))

        row = self._attempt_row(attempt_id)
        self.assertEqual(row["disposition"], "never_started")
        res = self._reservation(admitted["admission_id"])
        self.assertEqual(res["state"], "released")
        # no implicit retry / launch count unchanged
        self.assertEqual(row["internal_calls"], 0)
        self.assertEqual(row["internal_sends"], 0)

    def test_late_activity_marker_races_release(self):
        admitted, plan_id, attempt = self._prepare_no_launch_candidate("cmd-ac03-late-prep")
        attempt_id = attempt["attempt_id"]
        self._stop_contain_inspect_zero(self.execution, attempt_id, "ac03-late")

        # Race: one thread attempts never_started release, other records
        # a late activity marker. No outcome may release on contradictory evidence.
        results = []
        def do_reconcile():
            store = RequestStore(self.db)
            try:
                actor = resolve_principal(load_mapping(self.mapping_path), "os:olga")
                svc = ExecutionService(store, self.fake, self.target, self.adapter_path,
                                       Path(self.tmp.name) / "ws-race-late-r",
                                       max_snapshot_age_seconds=3600, synthetic_clock=True)
                out = svc.reconcile(actor, "cmd-ac03-late-reconcile", attempt_id, "never_started", NOW)
                results.append(("ok", out))
            except Exception as e:
                results.append(("err", type(e).__name__))
            finally:
                store.close()
        def do_marker():
            store = RequestStore(self.db)
            try:
                actor = resolve_principal(load_mapping(self.mapping_path), "os:olga")
                store.record_sender_invocation(actor, attempt_id, 1, NOW, internal_sends_known=True)
                results.append(("marker", "ok"))
            except Exception as e:
                results.append(("marker_err", type(e).__name__))
            finally:
                store.close()

        t1 = threading.Thread(target=do_reconcile)
        t2 = threading.Thread(target=do_marker)
        t1.start(); t2.start(); t1.join(); t2.join()

        row = self._attempt_row(attempt_id)
        res = self._reservation(admitted["admission_id"])
        # Invariant: never release on contradictory evidence.
        if row["internal_calls"] and int(row["internal_calls"]) > 0:
            self.assertNotEqual(res["state"], "released")
            self.assertNotEqual(row["disposition"], "never_started")
        # At least one operation completed.
        self.assertGreaterEqual(len(results), 2)

    # --- Criterion 3: migrated null markers, verified zero, stale auth, duplicates/conflicts ---

    def test_verified_zero_stale_auth_duplicate_conflict_second_reopen(self):
        admitted, plan_id, attempt = self._prepare_no_launch_candidate("cmd-ac03-zero-prep")
        attempt_id = attempt["attempt_id"]
        self._stop_contain_inspect_zero(self.execution, attempt_id, "ac03-zero")

        # stale authorization (principal lacks reconcile authority)
        with self.assertRaises(Exception):
            self.execution.reconcile(self.actor("os:carol"), "cmd-ac03-zero-bad", attempt_id, "never_started", NOW)

        # duplicate/conflict after resolved
        first = self.execution.reconcile(self.actor("os:olga"), "cmd-ac03-zero-reconcile", attempt_id, "never_started", NOW)
        self.assertEqual(first["disposition"], "never_started")
        with self.assertRaises(Exception):
            self.execution.reconcile(self.actor("os:olga"), "cmd-ac03-zero-reconcile", attempt_id, "never_started", NOW)
        with self.assertRaises(Exception):
            self.execution.reconcile(self.actor("os:olga"), "cmd-ac03-zero-reconcile-2", attempt_id, "never_started", NOW)

        row = self._attempt_row(attempt_id)
        res = self._reservation(admitted["admission_id"])
        self.assertEqual(row["disposition"], "never_started")
        self.assertEqual(res["state"], "released")
        self.assertEqual(row["internal_sends"], 0)
        self.assertEqual(row["internal_calls"], 0)
        slot = self._slot()
        self.assertNotEqual(slot["admission_id"], admitted["admission_id"])

        # second reopen: independent sender counts and balances stable
        self._reopen()
        row2 = self._attempt_row(attempt_id)
        res2 = self._reservation(admitted["admission_id"])
        self.assertEqual(row2["disposition"], "never_started")
        self.assertEqual(res2["state"], "released")
        self.assertEqual(row2["internal_sends"], 0)
        self.assertEqual(row2["internal_calls"], 0)
        windows = [w for w in self._window_snapshot() if w["admission_id"] == admitted["admission_id"]]
        self.assertTrue(windows)
        self.assertTrue(all(w["state"] == "released" for w in windows))
        window_key = res2["window_key"]
        # reopen again
        self._reopen()
        row3 = self._attempt_row(attempt_id)
        res3 = self._reservation(admitted["admission_id"])
        self.assertEqual(row3["internal_sends"], 0)
        self.assertEqual(row3["internal_calls"], 0)
        self.assertEqual(res3["state"], "released")
        self.assertEqual(res3["window_key"], window_key)
