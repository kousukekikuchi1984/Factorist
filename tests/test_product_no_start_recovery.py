"""P12-AC03: no-start recovery across interruptions and competing decisions.

Offline, synthetic only. Injects failures around durable markers,
reopens after each failure, and proves monotonic evidence / retained
uncertainty / no double credit / no implicit retry.
"""

import json
import sqlite3
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.execution import ExecutionService
from factorist.store import (
    DuplicateRequest,
    PrerequisiteMissing,
    RequestStore,
    load_mapping,
    resolve_principal,
)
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


class _Base(InternalFanoutTest):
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
            "SELECT admission_id, window_key, state, overrun FROM allowance_reservations WHERE allowance_key=? ORDER BY admission_id",
            (KEY,),
        ).fetchall()
        return [dict(r) for r in rows]

    def _assert_not_no_start(self, attempt_id, admission_id):
        row = self._attempt_row(attempt_id)
        self.assertIsNotNone(row)
        self.assertNotEqual(row["launch_state"], "none")
        self.assertNotEqual(row["disposition"], "never_started")
        res = self._reservation(admission_id)
        self.assertIsNotNone(res)
        self.assertNotEqual(res["state"], "released")

    def _prepare_no_launch_candidate(self, command_id="cmd-ac03-ns"):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        # Execute with a crash before marker so boundary is never crossed.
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

    def _stop_contain_inspect_zero(self, service, attempt_id, suffix):
        service.request_stop(self.actor("os:olga"), f"cmd-stop-{suffix}", attempt_id, NOW)
        service.confirm_containment(self.actor("os:olga"), f"cmd-contain-{suffix}", attempt_id, True, NOW)
        draft = service.inspect_attempt_draft(self.actor("os:olga"), attempt_id, NOW)
        service.record_inspection(
            self.actor("os:olga"), f"cmd-inspect-{suffix}", attempt_id,
            {**draft["inspection"], "launches": 0, "external_effects_checked": True},
            NOW,
        )


class FailureInjectionTest(_Base):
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
        self._reopen()
        row = self._attempt_row(attempt_id)
        self.assertEqual(row["launch_state"], "none")
        self.assertEqual(row["invocation_state"], "none")
        self.assertEqual(row["internal_sends"], 0)
        self.assertIsNone(row["disposition"])
        res = self._reservation(admitted["admission_id"])
        self.assertEqual(res["state"], "outstanding")
        self.assertEqual(self._window_snapshot(), windows)


class CompetingDecisionTest(_Base):
    def test_two_no_start_resolutions_race_one_outcome(self):
        admitted, plan_id, attempt = self._prepare_no_launch_candidate("cmd-ac03-race-prep")
        attempt_id = attempt["attempt_id"]
        self._stop_contain_inspect_zero(self.execution, attempt_id, "ac03-race")
        windows_before = self._window_snapshot()

        results = []
        def do(cmd, store_path):
            store = RequestStore(store_path)
            try:
                actor = resolve_principal(load_mapping(self.mapping_path), "os:olga")
                svc = ExecutionService(store, self.fake, self.target, self.adapter_path,
                                       Path(self.tmp.name) / f"ws-race-{cmd}",
                                       max_snapshot_age_seconds=3600, synthetic_clock=True)
                results.append(("ok", svc.reconcile(actor, cmd, attempt_id, "never_started", NOW)))
            except Exception as e:
                results.append(("err", type(e).__name__, str(e)))
            finally:
                store.close()

        t1 = threading.Thread(target=do, args=("cmd-ac03-race-a", self.db))
        t2 = threading.Thread(target=do, args=("cmd-ac03-race-b", self.db))
        t1.start(); t2.start(); t1.join(); t2.join()
        self.assertEqual(len(results), 2)
        oks = [r for r in results if r[0] == "ok"]
        errs = [r for r in results if r[0] == "err"]
        self.assertEqual(len(oks), 1)
        self.assertEqual(len(errs), 1)
        # no double credit / reservation released once
        row = self._attempt_row(attempt_id)
        self.assertEqual(row["disposition"], "never_started")
        res = self._reservation(admitted["admission_id"])
        self.assertEqual(res["state"], "released")
        # balances/windows unchanged beyond the single release
        self.assertEqual(self._window_snapshot(), windows_before[:-1] + [{**windows_before[-1], "state": "released"}] if windows_before else self._window_snapshot())

    def test_late_activity_marker_blocks_release(self):
        admitted, plan_id, attempt = self._prepare_no_launch_candidate("cmd-ac03-late-prep")
        attempt_id = attempt["attempt_id"]
        self._stop_contain_inspect_zero(self.execution, attempt_id, "ac03-late")
        # late activity marker arrives before reconcile
        self.store.record_sender_invocation(self.actor("os:olga"), attempt_id, 1, NOW, internal_sends_known=True)
        with self.assertRaises(PrerequisiteMissing):
            self.execution.reconcile(self.actor("os:olga"), "cmd-ac03-late-reconcile", attempt_id, "never_started", NOW)
        row = self._attempt_row(attempt_id)
        self.assertNotEqual(row["disposition"], "never_started")
        res = self._reservation(admitted["admission_id"])
        self.assertNotEqual(res["state"], "released")

    def test_verified_zero_stale_auth_duplicate_conflict_second_reopen(self):
        admitted, plan_id, attempt = self._prepare_no_launch_candidate("cmd-ac03-zero-prep")
        attempt_id = attempt["attempt_id"]
        self._stop_contain_inspect_zero(self.execution, attempt_id, "ac03-zero")
        # stale authorization (wrong principal)
        with self.assertRaises(Exception):
            self.execution.reconcile(self.actor("os:mallory"), "cmd-ac03-zero-bad", attempt_id, "never_started", NOW)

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

        # second reopen: independent sender counts and reservation stable
        self._reopen()
        row2 = self._attempt_row(attempt_id)
        res2 = self._reservation(admitted["admission_id"])
        self.assertEqual(row2["disposition"], "never_started")
        self.assertEqual(res2["state"], "released")
        self.assertEqual(row2["internal_sends"], 0)
        self.assertEqual(row2["internal_calls"], 0)
        windows = self._window_snapshot()
        released = [w for w in windows if w["admission_id"] == admitted["admission_id"]]
        self.assertTrue(released)
        self.assertTrue(all(w["state"] == "released" for w in released))
        # reopen again
        self._reopen()
        row3 = self._attempt_row(attempt_id)
        self.assertEqual(row3["internal_sends"], 0)
        self.assertEqual(row3["internal_calls"], 0)
        # no implicit retry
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
        self._reopen()
        row = self._attempt_row(attempt_id)
        self.assertIn(row["launch_state"], ("intent", "confirmed"))
        self.assertIn(row["invocation_state"], ("intent", "confirmed"))
        # no send marker was recorded; initial no-send remains (not fabricated positive)
        self.assertIn(row["internal_sends"], (0, None))
        self._assert_not_no_start(attempt_id, admitted["admission_id"])
        self.assertEqual(self._window_snapshot(), windows)


class CompetingDecisionTest(_Base):
    def test_two_no_start_resolutions_race_one_outcome(self):
        admitted, plan_id, attempt = self._prepare_no_launch_candidate("cmd-ac03-race-prep")
        attempt_id = attempt["attempt_id"]
        self._stop_contain_inspect_zero(self.execution, attempt_id, "ac03-race")
        windows_before = self._window_snapshot()

        results = []
        def do(cmd, store_path):
            store = RequestStore(store_path)
            try:
                actor = resolve_principal(load_mapping(self.mapping_path), "os:olga")
                svc = ExecutionService(store, self.fake, self.target, self.adapter_path,
                                       Path(self.tmp.name) / f"ws-race-{cmd}",
                                       max_snapshot_age_seconds=3600, synthetic_clock=True)
                results.append(("ok", svc.reconcile(actor, cmd, attempt_id, "never_started", NOW)))
            except Exception as e:
                results.append(("err", type(e).__name__, str(e)))
            finally:
                store.close()

        t1 = threading.Thread(target=do, args=("cmd-ac03-race-a", self.db))
        t2 = threading.Thread(target=do, args=("cmd-ac03-race-b", self.db))
        t1.start(); t2.start(); t1.join(); t2.join()
        self.assertEqual(len(results), 2)
        oks = [r for r in results if r[0] == "ok"]
        errs = [r for r in results if r[0] == "err"]
        self.assertEqual(len(oks), 1)
        self.assertEqual(len(errs), 1)
        # no double credit / reservation released once
        row = self._attempt_row(attempt_id)
        self.assertEqual(row["disposition"], "never_started")
        res = self._reservation(admitted["admission_id"])
        self.assertEqual(res["state"], "released")
        # balances/windows unchanged beyond the single release
        self.assertEqual(self._window_snapshot(), windows_before[:-1] + [{**windows_before[-1], "state": "released"}] if windows_before else self._window_snapshot())

    def test_late_activity_marker_blocks_release(self):
        admitted, plan_id, attempt = self._prepare_no_launch_candidate("cmd-ac03-late-prep")
        attempt_id = attempt["attempt_id"]
        self._stop_contain_inspect_zero(self.execution, attempt_id, "ac03-late")
        # late activity marker arrives before reconcile
        self.store.record_sender_invocation(self.actor("os:olga"), attempt_id, 1, NOW, internal_sends_known=True)
        with self.assertRaises(PrerequisiteMissing):
            self.execution.reconcile(self.actor("os:olga"), "cmd-ac03-late-reconcile", attempt_id, "never_started", NOW)
        row = self._attempt_row(attempt_id)
        self.assertNotEqual(row["disposition"], "never_started")
        res = self._reservation(admitted["admission_id"])
        self.assertNotEqual(res["state"], "released")

    def test_verified_zero_stale_auth_duplicate_conflict_second_reopen(self):
        admitted, plan_id, attempt = self._prepare_no_launch_candidate("cmd-ac03-zero-prep")
        attempt_id = attempt["attempt_id"]
        self._stop_contain_inspect_zero(self.execution, attempt_id, "ac03-zero")
        # stale authorization (wrong principal)
        with self.assertRaises(Exception):
            self.execution.reconcile(self.actor("os:mallory"), "cmd-ac03-zero-bad", attempt_id, "never_started", NOW)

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

        # second reopen: independent sender counts and reservation stable
        self._reopen()
        row2 = self._attempt_row(attempt_id)
        res2 = self._reservation(admitted["admission_id"])
        self.assertEqual(row2["disposition"], "never_started")
        self.assertEqual(res2["state"], "released")
        self.assertEqual(row2["internal_sends"], 0)
        self.assertEqual(row2["internal_calls"], 0)
        windows = self._window_snapshot()
        released = [w for w in windows if w["admission_id"] == admitted["admission_id"]]
        self.assertTrue(released)
        self.assertTrue(all(w["state"] == "released" for w in released))
        # reopen again
        self._reopen()
        row3 = self._attempt_row(attempt_id)
        self.assertEqual(row3["internal_sends"], 0)
        self.assertEqual(row3["internal_calls"], 0)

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
        self._reopen()
        row = self._attempt_row(attempt_id)
        self.assertEqual(row["state"], "prepared")  # classification did not happen
        self.assertIn(row["launch_state"], ("intent", "confirmed"))
        # mediated send marker was recorded before crash
        self.assertEqual(row["internal_sends"], 1)
        self._assert_not_no_start(attempt_id, admitted["admission_id"])
        self.assertEqual(self._window_snapshot(), windows)


class CompetingDecisionTest(_Base):
    def test_two_no_start_resolutions_race_one_outcome(self):
        admitted, plan_id, attempt = self._prepare_no_launch_candidate("cmd-ac03-race-prep")
        attempt_id = attempt["attempt_id"]
        self._stop_contain_inspect_zero(self.execution, attempt_id, "ac03-race")
        windows_before = self._window_snapshot()

        results = []
        def do(cmd, store_path):
            store = RequestStore(store_path)
            try:
                actor = resolve_principal(load_mapping(self.mapping_path), "os:olga")
                svc = ExecutionService(store, self.fake, self.target, self.adapter_path,
                                       Path(self.tmp.name) / f"ws-race-{cmd}",
                                       max_snapshot_age_seconds=3600, synthetic_clock=True)
                results.append(("ok", svc.reconcile(actor, cmd, attempt_id, "never_started", NOW)))
            except Exception as e:
                results.append(("err", type(e).__name__, str(e)))
            finally:
                store.close()

        t1 = threading.Thread(target=do, args=("cmd-ac03-race-a", self.db))
        t2 = threading.Thread(target=do, args=("cmd-ac03-race-b", self.db))
        t1.start(); t2.start(); t1.join(); t2.join()
        self.assertEqual(len(results), 2)
        oks = [r for r in results if r[0] == "ok"]
        errs = [r for r in results if r[0] == "err"]
        self.assertEqual(len(oks), 1)
        self.assertEqual(len(errs), 1)
        # no double credit / reservation released once
        row = self._attempt_row(attempt_id)
        self.assertEqual(row["disposition"], "never_started")
        res = self._reservation(admitted["admission_id"])
        self.assertEqual(res["state"], "released")
        # balances/windows unchanged beyond the single release
        self.assertEqual(self._window_snapshot(), windows_before[:-1] + [{**windows_before[-1], "state": "released"}] if windows_before else self._window_snapshot())

    def test_late_activity_marker_blocks_release(self):
        admitted, plan_id, attempt = self._prepare_no_launch_candidate("cmd-ac03-late-prep")
        attempt_id = attempt["attempt_id"]
        self._stop_contain_inspect_zero(self.execution, attempt_id, "ac03-late")
        # late activity marker arrives before reconcile
        self.store.record_sender_invocation(self.actor("os:olga"), attempt_id, 1, NOW, internal_sends_known=True)
        with self.assertRaises(PrerequisiteMissing):
            self.execution.reconcile(self.actor("os:olga"), "cmd-ac03-late-reconcile", attempt_id, "never_started", NOW)
        row = self._attempt_row(attempt_id)
        self.assertNotEqual(row["disposition"], "never_started")
        res = self._reservation(admitted["admission_id"])
        self.assertNotEqual(res["state"], "released")

    def test_verified_zero_stale_auth_duplicate_conflict_second_reopen(self):
        admitted, plan_id, attempt = self._prepare_no_launch_candidate("cmd-ac03-zero-prep")
        attempt_id = attempt["attempt_id"]
        self._stop_contain_inspect_zero(self.execution, attempt_id, "ac03-zero")
        # stale authorization (wrong principal)
        with self.assertRaises(Exception):
            self.execution.reconcile(self.actor("os:mallory"), "cmd-ac03-zero-bad", attempt_id, "never_started", NOW)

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

        # second reopen: independent sender counts and reservation stable
        self._reopen()
        row2 = self._attempt_row(attempt_id)
        res2 = self._reservation(admitted["admission_id"])
        self.assertEqual(row2["disposition"], "never_started")
        self.assertEqual(res2["state"], "released")
        self.assertEqual(row2["internal_sends"], 0)
        self.assertEqual(row2["internal_calls"], 0)
        windows = self._window_snapshot()
        released = [w for w in windows if w["admission_id"] == admitted["admission_id"]]
        self.assertTrue(released)
        self.assertTrue(all(w["state"] == "released" for w in released))
        # reopen again
        self._reopen()
        row3 = self._attempt_row(attempt_id)
        self.assertEqual(row3["internal_sends"], 0)
        self.assertEqual(row3["internal_calls"], 0)

    def test_after_durable_send_marker_before_classification(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        fake = CrashAdapter("ok_not_used")
        # use a normal mediated fake but crash at classify
        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        orig = self.store.classify_attempt
        def boom(*a, **k):
            orig(*a, **k)  # commit classification? no - classify commits; so crash before classify by raising before
        # better: crash before classify by monkeypatching
        def boom_before(*a, **k):
            raise RuntimeError("crash before classification")
        self.store.classify_attempt = boom_before
        # need a fake that actually completes
        class OkAdapter:
            binary = self.fake.binary
            fanout_enforcement = "mediated"
            adapter_version = "2.13.0"
            def __init__(self): self.calls=0; self._sender=None
            def set_internal_sender(self, sender): self._sender=sender
            def run_once(self, argv, env, timeout=600):
                self.calls += 1
                if self._sender: self._sender("req-1")
                return CompletedProcess(0, json.dumps({"status": "completed", "id": "x", "report": None}))
        ok = OkAdapter()
        self.execution.adapter = ok
        with self.assertRaises(RuntimeError):
            self.execution.execute(self.actor("os:olga"), "cmd-ac03-before-classify", self._execute_payload(admitted, plan_id), NOW)
        self.store.classify_attempt = orig
        attempt = self.store.find_attempt_by_work(plan_id, "W2")
        attempt_id = attempt["attempt_id"]
        windows = self._window_snapshot()
        self._reopen()
        row = self._attempt_row(attempt_id)
        # send marker already durably recorded
        self.assertIn(row["launch_state"], ("intent", "confirmed"))
        self.assertIn(row["invocation_state"], ("intent", "confirmed"))
        # internal_sends may be 1 (known send) from marker; must not be fabricated 0
        self.assertNotEqual(row["internal_sends"], 0)
        self._assert_not_no_start(attempt_id, admitted["admission_id"])
        self.assertEqual(self._window_snapshot(), windows)


class CompetingDecisionTest(_Base):
    def test_two_no_start_resolutions_race_one_outcome(self):
        admitted, plan_id, attempt = self._prepare_no_launch_candidate("cmd-ac03-race-prep")
        attempt_id = attempt["attempt_id"]
        self._stop_contain_inspect_zero(self.execution, attempt_id, "ac03-race")
        windows_before = self._window_snapshot()

        results = []
        def do(cmd, store_path):
            store = RequestStore(store_path)
            try:
                actor = resolve_principal(load_mapping(self.mapping_path), "os:olga")
                svc = ExecutionService(store, self.fake, self.target, self.adapter_path,
                                       Path(self.tmp.name) / f"ws-race-{cmd}",
                                       max_snapshot_age_seconds=3600, synthetic_clock=True)
                results.append(("ok", svc.reconcile(actor, cmd, attempt_id, "never_started", NOW)))
            except Exception as e:
                results.append(("err", type(e).__name__, str(e)))
            finally:
                store.close()

        t1 = threading.Thread(target=do, args=("cmd-ac03-race-a", self.db))
        t2 = threading.Thread(target=do, args=("cmd-ac03-race-b", self.db))
        t1.start(); t2.start(); t1.join(); t2.join()
        self.assertEqual(len(results), 2)
        oks = [r for r in results if r[0] == "ok"]
        errs = [r for r in results if r[0] == "err"]
        self.assertEqual(len(oks), 1)
        self.assertEqual(len(errs), 1)
        # no double credit / reservation released once
        row = self._attempt_row(attempt_id)
        self.assertEqual(row["disposition"], "never_started")
        res = self._reservation(admitted["admission_id"])
        self.assertEqual(res["state"], "released")
        # balances/windows unchanged beyond the single release
        self.assertEqual(self._window_snapshot(), windows_before[:-1] + [{**windows_before[-1], "state": "released"}] if windows_before else self._window_snapshot())

    def test_late_activity_marker_blocks_release(self):
        admitted, plan_id, attempt = self._prepare_no_launch_candidate("cmd-ac03-late-prep")
        attempt_id = attempt["attempt_id"]
        self._stop_contain_inspect_zero(self.execution, attempt_id, "ac03-late")
        # late activity marker arrives before reconcile
        self.store.record_sender_invocation(self.actor("os:olga"), attempt_id, 1, NOW, internal_sends_known=True)
        with self.assertRaises(PrerequisiteMissing):
            self.execution.reconcile(self.actor("os:olga"), "cmd-ac03-late-reconcile", attempt_id, "never_started", NOW)
        row = self._attempt_row(attempt_id)
        self.assertNotEqual(row["disposition"], "never_started")
        res = self._reservation(admitted["admission_id"])
        self.assertNotEqual(res["state"], "released")

    def test_verified_zero_stale_auth_duplicate_conflict_second_reopen(self):
        admitted, plan_id, attempt = self._prepare_no_launch_candidate("cmd-ac03-zero-prep")
        attempt_id = attempt["attempt_id"]
        self._stop_contain_inspect_zero(self.execution, attempt_id, "ac03-zero")
        # stale authorization (wrong principal)
        with self.assertRaises(Exception):
            self.execution.reconcile(self.actor("os:mallory"), "cmd-ac03-zero-bad", attempt_id, "never_started", NOW)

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

        # second reopen: independent sender counts and reservation stable
        self._reopen()
        row2 = self._attempt_row(attempt_id)
        res2 = self._reservation(admitted["admission_id"])
        self.assertEqual(row2["disposition"], "never_started")
        self.assertEqual(res2["state"], "released")
        self.assertEqual(row2["internal_sends"], 0)
        self.assertEqual(row2["internal_calls"], 0)
        windows = self._window_snapshot()
        released = [w for w in windows if w["admission_id"] == admitted["admission_id"]]
        self.assertTrue(released)
        self.assertTrue(all(w["state"] == "released" for w in released))
        # reopen again
        self._reopen()
        row3 = self._attempt_row(attempt_id)
        self.assertEqual(row3["internal_sends"], 0)
        self.assertEqual(row3["internal_calls"], 0)
