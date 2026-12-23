"""P12-TB07 (#174): dispatch/release ordering through races and recovery.

Offline, synthetic only. Deterministic barriers on separate store
connections (no sleep-based ordering), named fault injection at the
dispatch-decision and sender boundaries, reopen + same-command replay,
and exact persisted-state assertions after a second reopen.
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

from factorist.execution import ExecutionService  # noqa: E402
from factorist.store import (  # noqa: E402
    GrantExpired,
    PrerequisiteMissing,
    RequestStore,
    load_mapping,
    resolve_principal,
)
from test_product_allowance_pauses import KEY, WINDOW_KEY, AllowancePauseTest  # noqa: E402
from test_product_verification import FIXTURE, NOW, patched_validator  # noqa: E402


class Boom(RuntimeError):
    pass


class _PauseHook:
    """Fault hook that pauses once at a named point between two barriers."""

    def __init__(self, point):
        self.point = point
        self.arrived = threading.Barrier(2)
        self.release = threading.Barrier(2)
        self.fired = False

    def __call__(self, point):
        if point == self.point and not self.fired:
            self.fired = True
            self.arrived.wait(timeout=10)
            self.release.wait(timeout=10)


class TB07DispatchReleaseRacesTest(AllowancePauseTest):
    # --- helpers (mirroring ResumeDispatchTest/FinalDispatchTest patterns) ---

    def _execute_payload(self, admitted):
        return {
            "admission_id": admitted["admission_id"],
            "plan_id": self.plan_id,
            "work_id": "W2",
            "product_id": "factorist",
            "selector": "demo/m",
            "expected_base_commit": self.base_commit,
            "target": {"repo": "factorist", "base_commit": self.base_commit,
                       "allowed_paths": ["scripts/validate_manifest.py"]},
            "allowed_paths": ["scripts/validate_manifest.py"],
            "freshness_evidence": {
                "evaluated_at": FIXTURE["evaluated_at"],
                "availability": FIXTURE["state"]["resources"]["A"]["availability"],
                "discovery": FIXTURE["state"]["resources"]["A"]["discovery"],
            },
        }

    def _execute_w2(self, service, admitted, command_id):
        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        return service.execute(
            self.actor("os:olga"), command_id, self._execute_payload(admitted), NOW)

    def _service(self, store, fault_hook=None, tag="tb07"):
        return ExecutionService(
            store, self.fake, self.target, self.adapter_path,
            Path(self.tmp.name) / f"workspaces-{tag}",
            max_snapshot_age_seconds=3600, synthetic_clock=True,
            host_adapter_binding=self.host_binding, fault_hook=fault_hook)

    def _insert_latch(self):
        raw = sqlite3.connect(self.db)
        raw.row_factory = sqlite3.Row
        plan = raw.execute(
            "SELECT allowance_policy_digest, allowance_policy_json FROM plans "
            "WHERE product_id='factorist' ORDER BY revision DESC LIMIT 1").fetchone()
        digest = (plan["allowance_policy_digest"] if plan and plan["allowance_policy_digest"]
                  else "digest:test")
        scope_id = "scope:factorist"
        if plan and plan["allowance_policy_json"]:
            pol = json.loads(plan["allowance_policy_json"])
            if isinstance(pol, dict) and pol.get("scope_id"):
                scope_id = pol["scope_id"]
        raw.execute(
            "INSERT OR IGNORE INTO allowance_latches VALUES (?, ?, 'factorist', ?, 'olga')",
            (KEY, WINDOW_KEY, NOW))
        raw.execute(
            "CREATE TABLE IF NOT EXISTS allowance_latch_bindings (allowance_key TEXT NOT NULL, window_key TEXT NOT NULL, product_id TEXT, policy_revision_digest TEXT, scope_id TEXT, period_key TEXT, generation INTEGER, binding TEXT, latched_at TEXT NOT NULL, latched_by TEXT NOT NULL, PRIMARY KEY (allowance_key, window_key))")
        raw.execute(
            "INSERT OR REPLACE INTO allowance_latch_bindings VALUES (?, ?, 'factorist', ?, ?, ?, 0, 'bound_v1', ?, 'olga')",
            (KEY, WINDOW_KEY, digest, scope_id, WINDOW_KEY, NOW))
        raw.commit()
        raw.close()

    def _latch_generation(self):
        raw = sqlite3.connect(self.db)
        raw.row_factory = sqlite3.Row
        row = raw.execute(
            "SELECT generation, binding FROM allowance_latch_bindings "
            "WHERE allowance_key=? AND window_key=?", (KEY, WINDOW_KEY)).fetchone()
        raw.close()
        return dict(row) if row else None

    def _snapshot(self, attempt_id=None, admission_id=None):
        store = RequestStore(self.db)
        try:
            conn = store._conn
            attempt = None
            if attempt_id:
                r = conn.execute(
                    "SELECT state, disposition, launch_state, invocation_state, "
                    "internal_calls, internal_sends, hold_reasons_json FROM attempts WHERE attempt_id=?",
                    (attempt_id,)).fetchone()
                attempt = dict(r) if r else None
                if attempt is not None:
                    attempt["hold_reasons"] = json.loads(attempt.pop("hold_reasons_json") or "[]")
            reservation = None
            if admission_id:
                r = conn.execute(
                    "SELECT state, window_key FROM allowance_reservations "
                    "WHERE admission_id=?", (admission_id,)).fetchone()
                reservation = dict(r) if r else None
            slot = conn.execute(
                "SELECT admission_id FROM slot_state WHERE id=1").fetchone()
            return {
                "attempt": attempt,
                "reservation": reservation,
                "slot_admission_id": slot["admission_id"] if slot else None,
                "latched": sorted(store.latched_windows(KEY)),
                "latch_binding": self._latch_binding(store),
                "balances": store.allowance_balances(KEY, WINDOW_KEY),
            }
        finally:
            store.close()

    def _latch_binding(self, store):
        r = store._conn.execute(
            "SELECT generation, binding FROM allowance_latch_bindings "
            "WHERE allowance_key=? AND window_key=?", (KEY, WINDOW_KEY)).fetchone()
        return dict(r) if r else None

    def _assert_final_state(self, attempt_id, admission_id, *, attempt=None,
                            reservation_state=None, latched=None, generation="skip",
                            slot_admission_id="skip", fake_calls=None,
                            hold_reasons="skip", expected_balances=None):
        first = self._snapshot(attempt_id, admission_id)
        second = self._snapshot(attempt_id, admission_id)
        self.assertEqual(first, second, "state must be stable after a second reopen")
        if attempt is not None:
            self.assertEqual(
                {k: first["attempt"][k] for k in attempt}, attempt)
        if reservation_state is not None:
            self.assertEqual(first["reservation"]["state"], reservation_state)
        if latched is not None:
            self.assertEqual(first["latched"], latched)
        if generation != "skip":
            actual = None if first["latch_binding"] is None else first["latch_binding"]["generation"]
            self.assertEqual(actual, generation)
        if slot_admission_id != "skip":
            self.assertEqual(first["slot_admission_id"], slot_admission_id)
        if fake_calls is not None:
            self.assertEqual(self.fake.calls, fake_calls)
        if hold_reasons != "skip":
            self.assertEqual(first["attempt"]["hold_reasons"], hold_reasons)
        if expected_balances is not None:
            self.assertEqual(first["balances"], expected_balances)
        return first

    @staticmethod
    def _run_thread(fn):
        box = {}

        def target():
            try:
                box["value"] = fn()
            except BaseException as exc:  # propagated/asserted in main thread
                box["error"] = exc

        thread = threading.Thread(target=target)
        thread.start()
        return thread, box

    def _join(self, thread, box):
        thread.join(timeout=15)
        self.assertFalse(thread.is_alive(), "worker thread did not finish")
        return box

    @staticmethod
    def _released_balances(before, max_bound):
        expected = dict(before)
        expected["outstanding"] = before["outstanding"] - max_bound
        return expected

    def _admit_pause(self, command_id="cmd-tb07-admit", operation_id="op-tb07-1", max_bound=70):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        admitted = self._admit(command_id=command_id, operation_id=operation_id, max_bound=max_bound)
        self.assertTrue(admitted["admitted"], admitted)
        return admitted

    # --- AC1: resume vs dispatch, both orderings (deterministic barriers) ---

    def test_ac1_resume_commits_before_dispatch_decision(self):
        admitted = self._admit_pause()
        self._insert_latch()
        before = self.fake.calls
        balances_before = self.store.allowance_balances(KEY, WINDOW_KEY)
        hook = _PauseHook("before_commit")

        def do_resume():
            store = RequestStore(self.db)
            store._fault_hook = hook
            try:
                actor = resolve_principal(load_mapping(self.mapping_path), "os:owner")
                return store.resume_allowance(actor, "cmd-tb07-resume-first", KEY, NOW, reason="reviewed")
            finally:
                store.close()

        def do_dispatch():
            store = RequestStore(self.db)
            try:
                svc = self._service(store, tag="tb07-resume-first")
                return self._execute_w2(svc, admitted, "cmd-tb07-dispatch-after-resume")
            finally:
                store.close()

        t_resume, box_resume = self._run_thread(do_resume)
        hook.arrived.wait(timeout=10)  # resume tx open, before commit
        t_dispatch, box_dispatch = self._run_thread(do_dispatch)
        hook.release.wait(timeout=10)  # resume commits first
        self._join(t_resume, box_resume)
        self._join(t_dispatch, box_dispatch)
        self.assertNotIn("error", box_resume, box_resume)
        self.assertNotIn("error", box_dispatch, box_dispatch)
        self.assertEqual(box_resume["value"]["cleared"], [WINDOW_KEY])
        outcome = box_dispatch["value"]
        self.assertEqual(outcome["state"], "completed", outcome)
        self.assertEqual(outcome["launches"], 1)
        self._assert_final_state(
            outcome["attempt_id"], admitted["admission_id"],
            attempt={"state": "completed", "disposition": None,
                     "launch_state": "confirmed", "invocation_state": "confirmed",
                     "internal_calls": 1, "internal_sends": 1},
            reservation_state="outstanding", latched=[], generation=None,
            slot_admission_id=admitted["admission_id"], fake_calls=before + 1,
            hold_reasons=[], expected_balances=balances_before)

    def test_ac1_dispatch_decides_before_resume(self):
        admitted = self._admit_pause()
        before = self.fake.calls
        balances_before = self.store.allowance_balances(KEY, WINDOW_KEY)
        hook = _PauseHook("before_dispatch_decision")

        def do_dispatch():
            store = RequestStore(self.db)
            try:
                svc = self._service(store, fault_hook=hook, tag="tb07-dispatch-first")
                return self._execute_w2(svc, admitted, "cmd-tb07-dispatch-first")
            finally:
                store.close()

        t_dispatch, box_dispatch = self._run_thread(do_dispatch)
        hook.arrived.wait(timeout=10)  # dispatch in preparation, before its decision
        self._insert_latch()  # latch lands before the decision; no resume yet
        hook.release.wait(timeout=10)  # decision runs now, before any resume
        self._join(t_dispatch, box_dispatch)
        self.assertNotIn("error", box_dispatch, box_dispatch)
        outcome = box_dispatch["value"]
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("threshold_pause_latched", outcome["hold_reasons"])
        self.assertEqual(outcome["launches"], 0)
        # resume only after the dispatch decision has been persisted
        resumed = self.store.resume_allowance(
            self.actor("os:owner"), "cmd-tb07-resume-after-dispatch", KEY, NOW, reason="reviewed")
        self.assertEqual(resumed["cleared"], [WINDOW_KEY])
        self._assert_final_state(
            outcome["attempt_id"], admitted["admission_id"],
            attempt={"state": "held", "disposition": None,
                     "launch_state": "none", "invocation_state": "none",
                     "internal_calls": 0, "internal_sends": 0},
            reservation_state="outstanding", latched=[], generation=None,
            slot_admission_id=admitted["admission_id"], fake_calls=before,
            hold_reasons=["threshold_pause_latched"], expected_balances=balances_before)

    def test_ac1_pause_during_preparation_barrier(self):
        admitted = self._admit_pause()
        before = self.fake.calls
        balances_before = self.store.allowance_balances(KEY, WINDOW_KEY)
        hook = _PauseHook("before_dispatch_decision")

        def do_dispatch():
            store = RequestStore(self.db)
            try:
                svc = self._service(store, fault_hook=hook, tag="tb07-pause")
                return self._execute_w2(svc, admitted, "cmd-tb07-pause-dispatch")
            finally:
                store.close()

        t_dispatch, box_dispatch = self._run_thread(do_dispatch)
        hook.arrived.wait(timeout=10)
        self._insert_latch()  # pause lands while dispatch is in preparation
        hook.release.wait(timeout=10)
        self._join(t_dispatch, box_dispatch)
        self.assertNotIn("error", box_dispatch, box_dispatch)
        outcome = box_dispatch["value"]
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("threshold_pause_latched", outcome["hold_reasons"])
        self._assert_final_state(
            outcome["attempt_id"], admitted["admission_id"],
            attempt={"state": "held", "launch_state": "none", "invocation_state": "none",
                     "internal_calls": 0, "internal_sends": 0},
            reservation_state="outstanding", latched=[WINDOW_KEY], generation=0,
            fake_calls=before, hold_reasons=["threshold_pause_latched"],
            expected_balances=balances_before)

    def test_ac1_overrun_during_preparation_barrier(self):
        admitted = self._admit_pause()
        reservation = self.store.get_allowance_reservation(KEY, "op-tb07-1")
        before = self.fake.calls
        hook = _PauseHook("before_dispatch_decision")

        def do_dispatch():
            store = RequestStore(self.db)
            try:
                svc = self._service(store, fault_hook=hook, tag="tb07-overrun")
                return self._execute_w2(svc, admitted, "cmd-tb07-overrun-dispatch")
            finally:
                store.close()

        t_dispatch, box_dispatch = self._run_thread(do_dispatch)
        hook.arrived.wait(timeout=10)
        # overrun settlement lands on a separate connection during preparation
        raw = sqlite3.connect(self.db)
        raw.execute(
            "INSERT INTO allowance_reservations (reservation_id, admission_id, operation_id, "
            "allowance_key, actor_id, grant_id, budget_digest, unit, denominator, windows_json, "
            "window_key, max_bound, state, created_at, updated_at) VALUES "
            "('rsv-tb07-over', 'adm-tb07-over', 'op-tb07-over', ?, 'olga', 'grant-olga', ?, "
            "'request', 1000, ?, ?, 995, 'outstanding', ?, ?)",
            (KEY, reservation["budget_digest"], reservation["windows_json"],
             reservation["window_key"], NOW, NOW))
        raw.commit()
        raw.close()
        other = RequestStore(self.db)
        try:
            other.settle_allowance_reservation(
                self.actor("os:olga"), KEY, "op-tb07-over", 995, NOW, window_key=WINDOW_KEY)
        finally:
            other.close()
        balances_after_overrun = self.store.allowance_balances(KEY, WINDOW_KEY)
        hook.release.wait(timeout=10)
        self._join(t_dispatch, box_dispatch)
        self.assertNotIn("error", box_dispatch, box_dispatch)
        outcome = box_dispatch["value"]
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("insufficient_capacity", outcome["hold_reasons"])
        snap = self._assert_final_state(
            outcome["attempt_id"], admitted["admission_id"],
            attempt={"state": "held", "launch_state": "none", "invocation_state": "none",
                     "internal_calls": 0, "internal_sends": 0},
            reservation_state="outstanding", latched=[], generation=None,
            fake_calls=before, hold_reasons=["insufficient_capacity"],
            expected_balances=balances_after_overrun)
        self.assertEqual(snap["balances"], balances_after_overrun)

    # --- AC1/AC2: no-start release races (competing releases, expiry, late marker) ---

    def _prepare_no_launch_candidate(self, command_id="cmd-tb07-prep", suffix="prep"):
        admitted = self._admit_pause(command_id=f"cmd-tb07-admit-{suffix}", operation_id=f"op-tb07-{suffix}")
        orig = self.store.mark_attempt_boundary

        def boom(*a, **k):
            raise RuntimeError("crash before marker")

        self.store.mark_attempt_boundary = boom
        try:
            with self.assertRaises(RuntimeError):
                self._execute_w2(self._service(self.store, tag="tb07-prep"), admitted, command_id)
        finally:
            self.store.mark_attempt_boundary = orig
        attempt = self.store.find_attempt_by_work(self.plan_id, "W2")
        self.assertIsNotNone(attempt)
        self.assertEqual(attempt["launch_state"], "none")
        svc = self._service(self.store, tag="tb07-prep2")
        svc.request_stop(self.actor("os:olga"), f"cmd-tb07-stop-{suffix}", attempt["attempt_id"], NOW)
        svc.confirm_containment(self.actor("os:olga"), f"cmd-tb07-contain-{suffix}", attempt["attempt_id"], True, NOW)
        draft = svc.inspect_attempt_draft(self.actor("os:olga"), attempt["attempt_id"], NOW)
        svc.record_inspection(
            self.actor("os:olga"), f"cmd-tb07-inspect-{suffix}", attempt["attempt_id"],
            {**draft["inspection"], "launches": 0, "external_effects_checked": True}, NOW)
        return admitted, attempt

    def _reconcile_thread(self, command_id, hook=None, external_id="os:olga"):
        def do():
            store = RequestStore(self.db)
            if hook is not None:
                store._fault_hook = hook
            try:
                svc = self._service(store, tag=f"tb07-rec-{command_id}")
                actor = resolve_principal(load_mapping(self.mapping_path), external_id)
                return svc.reconcile(actor, command_id, self._candidate_attempt_id, "never_started", NOW)
            finally:
                store.close()

        return self._run_thread(do)

    def test_ac1_two_competing_releases_one_wins_deterministic(self):
        admitted, attempt = self._prepare_no_launch_candidate()
        self._candidate_attempt_id = attempt["attempt_id"]
        before = self.fake.calls
        balances_before = self.store.allowance_balances(KEY, WINDOW_KEY)
        hook = _PauseHook("before_commit")
        t_a, box_a = self._reconcile_thread("cmd-tb07-release-a", hook=hook)
        hook.arrived.wait(timeout=10)  # release A inside its tx, before commit
        t_b, box_b = self._reconcile_thread("cmd-tb07-release-b")
        hook.release.wait(timeout=10)
        self._join(t_a, box_a)
        self._join(t_b, box_b)
        self.assertNotIn("error", box_a, box_a)
        self.assertEqual(box_a["value"]["disposition"], "never_started")
        self.assertIn("error", box_b, box_b)
        self.assertIn(type(box_b["error"]).__name__,
                      ("PrerequisiteMissing", "InvalidPayload"), box_b)
        self.assertIn("already_reconciled", str(box_b["error"]) + str(getattr(box_b["error"], "fields", {})), box_b)
        snap = self._assert_final_state(
            attempt["attempt_id"], admitted["admission_id"],
            attempt={"state": "reconciled", "disposition": "never_started",
                     "launch_state": "none", "invocation_state": "none",
                     "internal_calls": 0, "internal_sends": 0},
            reservation_state="released", latched=[], generation=None,
            slot_admission_id=None, fake_calls=before, hold_reasons=[],
            expected_balances=self._released_balances(balances_before, 70))
        # released exactly once: balances already exclude the reservation and stay stable
        self.assertEqual(snap["reservation"]["state"], "released")

    def test_ac1_late_marker_before_release_blocks_it(self):
        admitted, attempt = self._prepare_no_launch_candidate()
        attempt_id = attempt["attempt_id"]
        before = self.fake.calls
        balances_before = self.store.allowance_balances(KEY, WINDOW_KEY)
        other = RequestStore(self.db)
        try:
            other.record_sender_invocation(
                self.actor("os:olga"), attempt_id, 1, NOW, internal_sends_known=True)
        finally:
            other.close()
        with self.assertRaises(PrerequisiteMissing):
            self._service(self.store, tag="tb07-late1").reconcile(
                self.actor("os:olga"), "cmd-tb07-late-reconcile", attempt_id, "never_started", NOW)
        snap = self._assert_final_state(
            attempt_id, admitted["admission_id"],
            attempt={"disposition": None, "internal_calls": 1, "internal_sends": 1,
                     "launch_state": "confirmed", "invocation_state": "confirmed"},
            reservation_state="outstanding", latched=[], generation=None,
            fake_calls=before, hold_reasons=[], expected_balances=balances_before)
        self.assertEqual(snap["balances"], balances_before)

    def test_ac1_release_before_late_marker_rejects_marker(self):
        admitted, attempt = self._prepare_no_launch_candidate()
        attempt_id = attempt["attempt_id"]
        self._candidate_attempt_id = attempt_id
        before = self.fake.calls
        balances_before = self.store.allowance_balances(KEY, WINDOW_KEY)
        hook = _PauseHook("before_commit")
        t_rel, box_rel = self._reconcile_thread("cmd-tb07-release-first", hook=hook)
        hook.arrived.wait(timeout=10)  # release tx open; marker must serialize behind it

        def do_marker():
            store = RequestStore(self.db)
            try:
                return store.record_sender_invocation(
                    self.actor("os:olga"), attempt_id, 1, NOW, internal_sends_known=True)
            finally:
                store.close()

        t_mark, box_mark = self._run_thread(do_marker)
        hook.release.wait(timeout=10)
        self._join(t_rel, box_rel)
        self._join(t_mark, box_mark)
        self.assertNotIn("error", box_rel, box_rel)
        self.assertIn("error", box_mark, box_mark)
        self.assertEqual(type(box_mark["error"]).__name__, "PrerequisiteMissing", box_mark)
        self._assert_final_state(
            attempt_id, admitted["admission_id"],
            attempt={"state": "reconciled", "disposition": "never_started",
                     "launch_state": "none", "invocation_state": "none",
                     "internal_calls": 0, "internal_sends": 0},
            reservation_state="released", latched=[], generation=None,
            slot_admission_id=None, fake_calls=before, hold_reasons=[],
            expected_balances=self._released_balances(balances_before, 70))
        with self.assertRaises(PrerequisiteMissing):
            self.store.mark_attempt_boundary(
                self.actor("os:olga"), attempt_id, "launch", "intent", NOW)

    def test_ac1_authority_expiry_vs_release_both_orderings(self):
        # expired principal cloned from olga
        doc = json.loads(self.mapping_path.read_text(encoding="utf-8"))
        olga = next(p for p in doc["principals"] if p["external_id"] == "os:olga")
        expired = dict(olga, external_id="os:expired", principal_id="expired",
                       grant_id="grant-expired", expires_at="2020-01-01T00:00:00Z")
        doc["principals"].append(expired)
        self.mapping_path.write_text(json.dumps(doc), encoding="utf-8")

        # ordering 1: valid release commits first (paused before commit), expired second
        admitted, attempt = self._prepare_no_launch_candidate()
        attempt_id = attempt["attempt_id"]
        self._candidate_attempt_id = attempt_id
        before = self.fake.calls
        balances_before = self.store.allowance_balances(KEY, WINDOW_KEY)
        hook = _PauseHook("before_commit")
        t_valid, box_valid = self._reconcile_thread("cmd-tb07-valid-release", hook=hook)
        hook.arrived.wait(timeout=10)
        t_exp, box_exp = self._reconcile_thread(
            "cmd-tb07-expired-release", external_id="os:expired")
        hook.release.wait(timeout=10)
        self._join(t_valid, box_valid)
        self._join(t_exp, box_exp)
        self.assertNotIn("error", box_valid, box_valid)
        self.assertIn("error", box_exp, box_exp)
        self.assertIsInstance(box_exp["error"], GrantExpired, box_exp)
        self.assertEqual(box_exp["error"].fields.get("grant_id"), "grant-expired", box_exp)
        self._assert_final_state(
            attempt_id, admitted["admission_id"],
            attempt={"state": "reconciled", "disposition": "never_started",
                     "internal_calls": 0, "internal_sends": 0},
            reservation_state="released", latched=[], generation=None,
            slot_admission_id=None, fake_calls=before, hold_reasons=[],
            expected_balances=self._released_balances(balances_before, 70))

        # ordering 2: expired first (fresh candidate), valid second
        admitted2, attempt2 = self._prepare_no_launch_candidate("cmd-tb07-prep2", suffix="prep2")
        balances_before2 = self.store.allowance_balances(KEY, WINDOW_KEY)
        with self.assertRaises(GrantExpired) as ctx:
            self._service(self.store, tag="tb07-exp-first").reconcile(
                self.actor("os:expired"), "cmd-tb07-expired-first",
                attempt2["attempt_id"], "never_started", NOW)
        self.assertEqual(ctx.exception.fields.get("grant_id"), "grant-expired")
        snap = self._assert_final_state(
            attempt2["attempt_id"], admitted2["admission_id"],
            attempt={"disposition": None, "internal_calls": 0, "internal_sends": 0,
                     "launch_state": "none", "invocation_state": "none"},
            reservation_state="outstanding", latched=[], generation=None,
            slot_admission_id=admitted2["admission_id"], fake_calls=before,
            hold_reasons=[], expected_balances=balances_before2)
        self.assertIs(snap["attempt"]["disposition"], None)
        out = self._service(self.store, tag="tb07-valid2").reconcile(
            self.actor("os:olga"), "cmd-tb07-valid-second",
            attempt2["attempt_id"], "never_started", NOW)
        self.assertEqual(out["disposition"], "never_started")
        self._assert_final_state(
            attempt2["attempt_id"], admitted2["admission_id"],
            attempt={"state": "reconciled", "disposition": "never_started",
                     "internal_calls": 0, "internal_sends": 0},
            reservation_state="released", latched=[], generation=None,
            slot_admission_id=None, fake_calls=before, hold_reasons=[],
            expected_balances=self._released_balances(balances_before2, 70))

    # --- AC2: named faults before/after dispatch decision and at sender boundary ---

    def _faulty_service(self, store, point, tag):
        def hook(p):
            if p == point:
                raise Boom(f"fault at {point}")

        return self._service(store, fault_hook=hook, tag=tag)

    def _replay_execute(self, admitted, command_id):
        store = RequestStore(self.db)
        try:
            svc = self._service(store, tag="tb07-replay")
            return self._execute_w2(svc, admitted, command_id)
        finally:
            store.close()

    def test_ac2_fault_before_dispatch_decision_then_replay_no_send(self):
        admitted = self._admit_pause()
        before = self.fake.calls
        balances_before = self.store.allowance_balances(KEY, WINDOW_KEY)
        svc = self._faulty_service(self.store, "before_dispatch_decision", "tb07-f-before")
        with self.assertRaises(Boom):
            self._execute_w2(svc, admitted, "cmd-tb07-fault-before")
        attempt = self.store.find_attempt_by_work(self.plan_id, "W2")
        self.assertEqual(self.fake.calls, before)
        self._assert_final_state(
            attempt["attempt_id"], admitted["admission_id"],
            attempt={"state": "prepared", "disposition": None,
                     "launch_state": "none", "invocation_state": "none",
                     "internal_calls": 0, "internal_sends": 0},
            reservation_state="outstanding", latched=[], generation=None,
            slot_admission_id=admitted["admission_id"], fake_calls=before,
            hold_reasons=[], expected_balances=balances_before)
        replay = self._replay_execute(admitted, "cmd-tb07-fault-before")
        self.assertEqual(replay.get("launches"), 0, replay)
        self.assertEqual(self.fake.calls, before)
        self._assert_final_state(
            attempt["attempt_id"], admitted["admission_id"],
            attempt={"state": "prepared", "launch_state": "none", "invocation_state": "none",
                     "internal_calls": 0, "internal_sends": 0},
            reservation_state="outstanding", latched=[], generation=None,
            slot_admission_id=admitted["admission_id"], fake_calls=before,
            hold_reasons=[], expected_balances=balances_before)

    def test_ac2_fault_after_dispatch_decision_then_replay_no_send(self):
        admitted = self._admit_pause()
        before = self.fake.calls
        balances_before = self.store.allowance_balances(KEY, WINDOW_KEY)
        svc = self._faulty_service(self.store, "after_dispatch_decision", "tb07-f-after")
        with self.assertRaises(Boom):
            self._execute_w2(svc, admitted, "cmd-tb07-fault-after")
        attempt = self.store.find_attempt_by_work(self.plan_id, "W2")
        self.assertEqual(self.fake.calls, before)
        self._assert_final_state(
            attempt["attempt_id"], admitted["admission_id"],
            attempt={"state": "prepared", "disposition": None,
                     "launch_state": "none", "invocation_state": "none",
                     "internal_calls": 0, "internal_sends": 0},
            reservation_state="outstanding", latched=[], generation=None,
            slot_admission_id=admitted["admission_id"], fake_calls=before,
            hold_reasons=[], expected_balances=balances_before)
        replay = self._replay_execute(admitted, "cmd-tb07-fault-after")
        self.assertEqual(replay.get("launches"), 0, replay)
        self.assertTrue(replay.get("replayed"), replay)
        self.assertEqual(self.fake.calls, before)
        self._assert_final_state(
            attempt["attempt_id"], admitted["admission_id"],
            attempt={"state": "prepared", "launch_state": "none", "invocation_state": "none",
                     "internal_calls": 0, "internal_sends": 0},
            reservation_state="outstanding", latched=[], generation=None,
            slot_admission_id=admitted["admission_id"], fake_calls=before,
            hold_reasons=[], expected_balances=balances_before)

    def test_ac2_fault_at_sender_boundary_preserves_unknown_no_retry(self):
        admitted = self._admit_pause()
        before = self.fake.calls
        balances_before = self.store.allowance_balances(KEY, WINDOW_KEY)
        svc = self._faulty_service(self.store, "sender_boundary", "tb07-f-sender")
        with self.assertRaises(Boom):
            self._execute_w2(svc, admitted, "cmd-tb07-fault-sender")
        attempt = self.store.find_attempt_by_work(self.plan_id, "W2")
        attempt_id = attempt["attempt_id"]
        self.assertEqual(self.fake.calls, before)
        snap = self._assert_final_state(
            attempt_id, admitted["admission_id"],
            attempt={"state": "prepared", "disposition": None,
                     "launch_state": "intent", "invocation_state": "intent",
                     "internal_calls": 0, "internal_sends": 0},
            reservation_state="outstanding", latched=[], generation=None,
            slot_admission_id=admitted["admission_id"], fake_calls=before,
            hold_reasons=[], expected_balances=balances_before)
        self.assertEqual(snap["reservation"]["state"], "outstanding")
        # uncertain exposure preserved: no-start release must refuse (activity evidence)
        svc2 = self._service(self.store, tag="tb07-sender-contain")
        svc2.request_stop(self.actor("os:olga"), "cmd-tb07-sender-stop", attempt_id, NOW)
        svc2.confirm_containment(self.actor("os:olga"), "cmd-tb07-sender-contain", attempt_id, True, NOW)
        draft = svc2.inspect_attempt_draft(self.actor("os:olga"), attempt_id, NOW)
        svc2.record_inspection(
            self.actor("os:olga"), "cmd-tb07-sender-inspect", attempt_id,
            {**draft["inspection"], "launches": 1, "external_effects_checked": True}, NOW)
        with self.assertRaises(PrerequisiteMissing):
            svc2.reconcile(self.actor("os:olga"), "cmd-tb07-sender-reconcile",
                           attempt_id, "never_started", NOW)
        self._assert_final_state(
            attempt_id, admitted["admission_id"],
            attempt={"disposition": None, "launch_state": "intent",
                     "invocation_state": "intent", "internal_calls": 0, "internal_sends": 0},
            reservation_state="outstanding", latched=[], generation=None,
            fake_calls=before, hold_reasons=[], expected_balances=balances_before)
        # replay same operation after reopen: no implicit retry / duplicate send
        replay = self._replay_execute(admitted, "cmd-tb07-fault-sender")
        self.assertTrue(replay.get("replayed"), replay)
        self.assertEqual(replay.get("internal_sends"), 0, replay)
        self.assertEqual(self.fake.calls, before)
        self._assert_final_state(
            attempt_id, admitted["admission_id"],
            attempt={"state": "prepared", "disposition": None,
                     "launch_state": "intent", "invocation_state": "intent",
                     "internal_calls": 0, "internal_sends": 0},
            reservation_state="outstanding", latched=[], generation=None,
            slot_admission_id=admitted["admission_id"], fake_calls=before,
            hold_reasons=[], expected_balances=balances_before)

    def test_ac2_fault_after_send_before_classification_then_replay(self):
        admitted = self._admit_pause()
        before = self.fake.calls
        balances_before = self.store.allowance_balances(KEY, WINDOW_KEY)
        orig = self.store.classify_attempt

        def boom_classify(*a, **k):
            raise Boom("crash before classification")

        self.store.classify_attempt = boom_classify
        try:
            with self.assertRaises(Boom):
                self._execute_w2(self._service(self.store, tag="tb07-f-classify"),
                                 admitted, "cmd-tb07-fault-classify")
        finally:
            self.store.classify_attempt = orig
        attempt = self.store.find_attempt_by_work(self.plan_id, "W2")
        attempt_id = attempt["attempt_id"]
        self.assertEqual(self.fake.calls, before + 1)
        self._assert_final_state(
            attempt_id, admitted["admission_id"],
            attempt={"state": "prepared", "disposition": None,
                     "launch_state": "confirmed", "invocation_state": "confirmed",
                     "internal_calls": 1, "internal_sends": 1},
            reservation_state="outstanding", latched=[], generation=None,
            slot_admission_id=admitted["admission_id"], fake_calls=before + 1,
            hold_reasons=[], expected_balances=balances_before)
        replay = self._replay_execute(admitted, "cmd-tb07-fault-classify")
        self.assertTrue(replay.get("replayed"), replay)
        self.assertEqual(self.fake.calls, before + 1)
        self._assert_final_state(
            attempt_id, admitted["admission_id"],
            attempt={"state": "prepared", "disposition": None,
                     "internal_calls": 1, "internal_sends": 1},
            reservation_state="outstanding", latched=[], generation=None,
            fake_calls=before + 1, hold_reasons=[], expected_balances=balances_before)

    # --- AC3 controls preserved ---

    def test_ac3_warning_only_control_no_latch_exact_counts(self):
        self._amend_and_approve(self._policy(pause=False, warning=80))
        admitted = self._admit(command_id="cmd-tb07-warn-admit", operation_id="op-tb07-warn", max_bound=80)
        self.assertTrue(admitted["admitted"], admitted)
        self.assertTrue(admitted.get("allowance_warning"), admitted)
        before = self.fake.calls
        balances_before = self.store.allowance_balances(KEY, WINDOW_KEY)
        outcome = self._execute_w2(self._service(self.store, tag="tb07-warn"),
                                   admitted, "cmd-tb07-warn")
        self.assertEqual(outcome["state"], "completed", outcome)
        self._assert_final_state(
            outcome["attempt_id"], admitted["admission_id"],
            attempt={"state": "completed", "launch_state": "confirmed",
                     "invocation_state": "confirmed", "internal_calls": 1, "internal_sends": 1},
            reservation_state="outstanding", latched=[], generation=None,
            slot_admission_id=admitted["admission_id"], fake_calls=before + 1,
            hold_reasons=[], expected_balances=balances_before)


if __name__ == "__main__":
    unittest.main()
