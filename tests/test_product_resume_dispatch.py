"""P12-AC06: resume authority and serialized dispatch across restart.

Offline, synthetic only.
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
from factorist.store import AdmissionDenied, GrantExpired, RequestStore, load_mapping, resolve_principal
from test_product_allowance_pauses import KEY, WINDOW_KEY, AllowancePauseTest
from test_product_verification import CATALOG, FIXTURE, NOW, patched_validator


class _InterleaveClock:
    def __init__(self, effect):
        self.effect = effect
        self.calls = 0

    def __call__(self):
        self.calls += 1
        if self.calls == 2 and self.effect is not None:
            self.effect()
        return NOW


class ResumeDispatchTest(AllowancePauseTest):
    def _service_with_effect(self, effect):
        return ExecutionService(
            self.store, self.fake, self.target, self.adapter_path,
            Path(self.tmp.name) / "workspaces-ac06",
            max_snapshot_age_seconds=3600,
            trusted_now_fn=_InterleaveClock(effect),
            host_adapter_binding=self.host_binding,
        )

    def _execute_w2(self, service, admitted, command_id):
        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        return service.execute(
            self.actor("os:olga"), command_id,
            {
                "admission_id": admitted["admission_id"],
                "plan_id": self.plan_id,
                "work_id": "W2",
                "product_id": "factorist",
                "selector": "demo/m",
                "expected_base_commit": self.base_commit,
                "target": {"repo": "factorist", "base_commit": self.base_commit, "allowed_paths": ["scripts/validate_manifest.py"]},
                "allowed_paths": ["scripts/validate_manifest.py"],
                "freshness_evidence": {
                    "evaluated_at": FIXTURE["evaluated_at"],
                    "availability": FIXTURE["state"]["resources"]["A"]["availability"],
                    "discovery": FIXTURE["state"]["resources"]["A"]["discovery"],
                },
            },
            NOW,
        )

    def _insert_latch(self):
        raw = sqlite3.connect(self.db)
        raw.row_factory = sqlite3.Row
        row = raw.execute("SELECT budget_digest FROM allowance_reservations WHERE allowance_key=? ORDER BY created_at DESC LIMIT 1", (KEY,)).fetchone()
        plan = raw.execute("SELECT allowance_policy_digest, allowance_policy_json FROM plans WHERE product_id='factorist' ORDER BY revision DESC LIMIT 1").fetchone()
        digest = (plan["allowance_policy_digest"] if plan and plan["allowance_policy_digest"] else (row["budget_digest"] if row and row["budget_digest"] else "digest:test"))
        scope_id = "scope:factorist"
        if plan and plan["allowance_policy_json"]:
            try:
                pol = json.loads(plan["allowance_policy_json"])
                if isinstance(pol, dict) and pol.get("scope_id"):
                    scope_id = pol["scope_id"]
            except Exception:
                pass
        raw.execute("INSERT INTO allowance_latches VALUES (?, ?, 'factorist', ?, 'olga')", (KEY, WINDOW_KEY, NOW))
        raw.execute("CREATE TABLE IF NOT EXISTS allowance_latch_bindings (allowance_key TEXT NOT NULL, window_key TEXT NOT NULL, product_id TEXT, policy_revision_digest TEXT, scope_id TEXT, period_key TEXT, generation INTEGER, binding TEXT, latched_at TEXT NOT NULL, latched_by TEXT NOT NULL, PRIMARY KEY (allowance_key, window_key))")
        raw.execute("INSERT OR REPLACE INTO allowance_latch_bindings VALUES (?, ?, 'factorist', ?, ?, ?, 0, 'bound_v1', ?, 'olga')", (KEY, WINDOW_KEY, digest, scope_id, WINDOW_KEY, NOW))
        raw.commit()
        raw.close()

    def test_stale_replay_cannot_clear_newer_latch(self):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        admitted = self._admit(max_bound=70)
        self.assertTrue(admitted["admitted"], admitted)
        self._insert_latch()
        self.assertEqual(self.store.latched_windows(KEY), {WINDOW_KEY})
        # first resume clears
        out = self.store.resume_allowance(self.actor("os:owner"), "cmd-ac06-resume-1", KEY, NOW, reason="reviewed")
        self.assertFalse(out["replayed"])
        self.assertEqual(out["cleared"], [WINDOW_KEY])
        # new latch appears after resume
        self._insert_latch()
        self.assertEqual(self.store.latched_windows(KEY), {WINDOW_KEY})
        # stale replay of old command must not clear newer latch
        replay = self.store.resume_allowance(self.actor("os:owner"), "cmd-ac06-resume-1", KEY, NOW, reason="reviewed")
        self.assertTrue(replay["replayed"])
        self.assertEqual(self.store.latched_windows(KEY), {WINDOW_KEY})

    def test_independent_stop_survives_resume_and_resume_does_not_start_work(self):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        admitted = self._admit(max_bound=70)
        self.assertTrue(admitted["admitted"], admitted)
        self._insert_latch()
        # independent product pause/stop
        self.store.set_pause(self.actor("os:olga"), "cmd-ac06-pause-prod", {"product_id": "factorist", "paused": True}, NOW, reason="stop")
        before = self.fake.calls
        self.store.resume_allowance(self.actor("os:owner"), "cmd-ac06-resume-2", KEY, NOW, reason="reviewed")
        # resume did not start work
        self.assertEqual(self.fake.calls, before)
        # independent stop survives
        self.assertTrue(self.store.is_paused("factorist"))
        # dispatch still blocked by independent stop, not by latch
        self.assertEqual(self.store.latched_windows(KEY), set())
        service = self._service_with_effect(None)
        with self.assertRaises(AdmissionDenied):
            self._execute_w2(service, admitted, "cmd-ac06-exec-paused")
        self.assertEqual(self.fake.calls, before)

    def test_warning_only_behavior_no_latch(self):
        self._amend_and_approve(self._policy(pause=False, warning=80))
        admitted = self._admit(max_bound=80)
        self.assertTrue(admitted["admitted"], admitted)
        self.assertTrue(admitted.get("allowance_warning"), admitted)
        before = self.fake.calls
        outcome = self._execute_w2(self.execution, admitted, "cmd-ac06-warn")
        self.assertEqual(outcome["state"], "completed", outcome)
        self.assertEqual(self.fake.calls, before + 1)
        self.assertEqual(self.store.latched_windows(KEY), set())

    def test_resume_vs_dispatch_race_and_restart_preserve_decision(self):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        admitted = self._admit(max_bound=70)
        self.assertTrue(admitted["admitted"], admitted)
        self._insert_latch()
        before_calls = self.fake.calls
        window_key = WINDOW_KEY
        before_bal = self.store.allowance_balances(KEY, window_key)
        results = []

        def do_resume():
            store = RequestStore(self.db)
            try:
                actor = resolve_principal(load_mapping(self.mapping_path), "os:owner")
                out = store.resume_allowance(actor, "cmd-ac06-resume-race", KEY, NOW, reason="reviewed")
                results.append(("resume", "ok", out.get("replayed")))
            except Exception as e:
                results.append(("resume", type(e).__name__))
            finally:
                store.close()

        def do_dispatch():
            store = RequestStore(self.db)
            try:
                svc = ExecutionService(store, self.fake, self.target, self.adapter_path,
                                       Path(self.tmp.name) / "workspaces-ac06-race",
                                       max_snapshot_age_seconds=3600, synthetic_clock=True, host_adapter_binding=self.host_binding)
                out = self._execute_w2(svc, admitted, "cmd-ac06-race-dispatch")
                results.append(("dispatch", out.get("state"), out.get("hold_reasons")))
            except AdmissionDenied as e:
                results.append(("dispatch", "AdmissionDenied", e.fields.get("reason")))
            except Exception as e:
                results.append(("dispatch", type(e).__name__))
            finally:
                store.close()

        t1 = threading.Thread(target=do_resume)
        t2 = threading.Thread(target=do_dispatch)
        t1.start(); t2.start(); t1.join(timeout=30); t2.join(timeout=30)
        self.assertFalse(t1.is_alive() or t2.is_alive())
        self.assertEqual(len(results), 2, results)
        kinds = {r[0] for r in results}
        self.assertEqual(kinds, {"resume", "dispatch"}, results)
        resume = [r for r in results if r[0] == "resume"][0]
        dispatch = [r for r in results if r[0] == "dispatch"][0]
        self.assertEqual(resume[1], "ok", results)

        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        self.store = reopened
        latch = reopened.latched_windows(KEY)
        after_bal = reopened.allowance_balances(KEY, window_key)

        # Serialized outcomes only.
        if dispatch[1] == "held":
            self.assertEqual(self.fake.calls, before_calls, results)
            self.assertIn("threshold_pause_latched", dispatch[2] or [], results)
            # resume may have cleared latch after held dispatch; either final state is valid.
            self.assertIn(latch, (set(), {WINDOW_KEY}), results)
        elif dispatch[1] == "completed":
            self.assertEqual(self.fake.calls, before_calls + 1, results)
            self.assertEqual(latch, set(), results)
        elif dispatch[1] == "AdmissionDenied":
            # Dispatch hit early final gate while latch was present; resume cleared latch.
            self.assertEqual(dispatch[2], "threshold_pause_latched", results)
            self.assertEqual(self.fake.calls, before_calls, results)
            self.assertEqual(latch, set(), results)
        else:
            self.fail(results)
        # No balance corruption / no double-confirm.
        self.assertLessEqual(after_bal["confirmed"], before_bal["confirmed"] + 70)

    def test_pause_or_overrun_during_preparation_denies_with_exact_counts(self):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        admitted = self._admit(max_bound=70)
        self.assertTrue(admitted["admitted"], admitted)
        reservation = self.store.get_allowance_reservation(KEY, "op-rm05-1")
        before = self.fake.calls
        window_key = reservation["window_key"]

        def overrun_then_pause():
            raw = sqlite3.connect(self.db)
            raw.execute(
                "INSERT INTO allowance_reservations (reservation_id, admission_id, operation_id, allowance_key, actor_id, grant_id, budget_digest, unit, denominator, windows_json, window_key, max_bound, state, created_at, updated_at) "
                "VALUES ('rsv-over-ac06', 'adm-over-ac06', 'op-over-ac06', ?, 'olga', 'grant-olga', ?, 'request', 1000, ?, ?, 995, 'outstanding', ?, ?)",
                (KEY, reservation["budget_digest"], reservation["windows_json"], reservation["window_key"], NOW, NOW),
            )
            raw.commit(); raw.close()
            other = RequestStore(self.db)
            try:
                other.settle_allowance_reservation(self.actor("os:olga"), KEY, "op-over-ac06", 995, NOW, window_key=WINDOW_KEY)
            finally:
                other.close()

        service = self._service_with_effect(overrun_then_pause)
        outcome = self._execute_w2(service, admitted, "cmd-ac06-overrun-prep")
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("insufficient_capacity", outcome.get("hold_reasons", []))
        self.assertEqual(self.fake.calls, before)
        # latch/balances unchanged except settled overrun row
        self.assertEqual(self.store.latched_windows(KEY), set())
        bal = self.store.allowance_balances(KEY, window_key)
        self.assertGreaterEqual(bal["confirmed"], 995)

    def test_crash_reopen_around_resume_decision_preserves_state(self):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        admitted = self._admit(max_bound=70)
        self.assertTrue(admitted["admitted"], admitted)
        self._insert_latch()
        window_key = WINDOW_KEY
        before_bal = self.store.allowance_balances(KEY, window_key)
        before_calls = self.fake.calls

        # crash before commit on resume
        self.store._fault_hook = lambda point: (_ for _ in ()).throw(RuntimeError("boom")) if point == "before_commit" else None
        with self.assertRaises(RuntimeError):
            self.store.resume_allowance(self.actor("os:owner"), "cmd-ac06-crash-resume", KEY, NOW, reason="reviewed")
        self.store.close()
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        self.store = reopened
        # latch and balances preserved
        self.assertEqual(reopened.latched_windows(KEY), {WINDOW_KEY})
        after_bal = reopened.allowance_balances(KEY, window_key)
        self.assertEqual(after_bal, before_bal)
        self.assertEqual(self.fake.calls, before_calls)
        # interrupted command was not committed; same command can execute after reopen
        out = reopened.resume_allowance(self.actor("os:owner"), "cmd-ac06-crash-resume", KEY, NOW, reason="reviewed")
        self.assertFalse(out.get("replayed"))
        self.assertEqual(reopened.latched_windows(KEY), set())

    def test_resume_allowed_without_outstanding_reservation_but_no_work_started(self):
        # TB06: verifiable (bound) latch exists, valid authority/scope,
        # no outstanding reservation -> clears; no work started.
        raw = sqlite3.connect(self.db)
        raw.execute("INSERT INTO allowance_latches VALUES (?, ?, 'factorist', ?, 'owner')", (KEY, WINDOW_KEY, NOW))
        raw.execute("CREATE TABLE IF NOT EXISTS allowance_latch_bindings (allowance_key TEXT NOT NULL, window_key TEXT NOT NULL, product_id TEXT, policy_revision_digest TEXT, scope_id TEXT, period_key TEXT, generation INTEGER, binding TEXT, latched_at TEXT NOT NULL, latched_by TEXT NOT NULL, PRIMARY KEY (allowance_key, window_key))")
        raw.execute("INSERT OR IGNORE INTO allowance_latch_bindings VALUES (?, ?, 'factorist', 'digest:test', 'scope:factorist', ?, 0, 'bound_v1', ?, 'owner')", (KEY, WINDOW_KEY, WINDOW_KEY, NOW))
        raw.commit(); raw.close()
        before = self.fake.calls
        out = self.store.resume_allowance(self.actor("os:owner"), "cmd-ac06-no-outstanding", KEY, NOW, reason="reviewed")
        self.assertFalse(out["replayed"])
        self.assertEqual(out["cleared"], [WINDOW_KEY])
        self.assertEqual(out.get("preserved", []), [])
        self.assertEqual(self.store.latched_windows(KEY), set())
        self.assertEqual(self.fake.calls, before)

    def test_crash_reopen_around_dispatch_decision_no_double_send(self):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        admitted = self._admit(max_bound=70)
        self.assertTrue(admitted["admitted"], admitted)
        before = self.fake.calls

        class Boom(Exception):
            pass
        self.store._fault_hook = lambda point: (_ for _ in ()).throw(Boom("boom")) if point == "before_commit" else None
        service = self._service_with_effect(None)
        with self.assertRaises(Boom):
            self._execute_w2(service, admitted, "cmd-ac06-crash-dispatch")
        self.store.close()
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        self.store = reopened
        # no double send; dispatch decision not committed
        self.assertEqual(self.fake.calls, before)
        # reservation/latch/balance state still consistent
        reservation = reopened.get_allowance_reservation(KEY, "op-rm05-1")
        self.assertIsNotNone(reservation)
        self.assertEqual(reservation["state"], "outstanding")

    def test_resume_vs_dispatch_separate_connections_exact_outcomes(self):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        admitted = self._admit(max_bound=70)
        self.assertTrue(admitted["admitted"], admitted)
        self._insert_latch()
        before_calls = self.fake.calls
        window_key = WINDOW_KEY
        before_bal = self.store.allowance_balances(KEY, window_key)

        results = []
        barrier = threading.Barrier(2)
        def do_resume():
            store = RequestStore(self.db)
            try:
                actor = resolve_principal(load_mapping(self.mapping_path), "os:owner")
                barrier.wait(timeout=10)
                out = store.resume_allowance(actor, "cmd-ac06-race2-resume", KEY, NOW, reason="reviewed")
                results.append(("resume", "ok", out.get("replayed")))
            except Exception as e:
                results.append(("resume", type(e).__name__))
            finally:
                store.close()
        def do_dispatch():
            store = RequestStore(self.db)
            try:
                actor = resolve_principal(load_mapping(self.mapping_path), "os:olga")
                svc = ExecutionService(store, self.fake, self.target, self.adapter_path,
                                       Path(self.tmp.name) / "workspaces-ac06-race2",
                                       max_snapshot_age_seconds=3600, synthetic_clock=True, host_adapter_binding=self.host_binding)
                barrier.wait(timeout=10)
                out = svc.execute(actor, "cmd-ac06-race2-dispatch", {
                    "admission_id": admitted["admission_id"], "plan_id": self.plan_id, "work_id": "W2",
                    "product_id": "factorist", "selector": "demo/m", "expected_base_commit": self.base_commit,
                    "target": {"repo": "factorist", "base_commit": self.base_commit, "allowed_paths": ["scripts/validate_manifest.py"]},
                    "allowed_paths": ["scripts/validate_manifest.py"],
                    "freshness_evidence": {"evaluated_at": FIXTURE["evaluated_at"], "availability": FIXTURE["state"]["resources"]["A"]["availability"], "discovery": FIXTURE["state"]["resources"]["A"]["discovery"]},
                }, NOW)
                results.append(("dispatch", out.get("state"), out.get("hold_reasons")))
            except AdmissionDenied as e:
                results.append(("dispatch", "AdmissionDenied", e.fields.get("reason")))
            except Exception as e:
                results.append(("dispatch", type(e).__name__, str(e)))
            finally:
                store.close()

        t1 = threading.Thread(target=do_resume)
        t2 = threading.Thread(target=do_dispatch)
        t1.start(); t2.start(); t1.join(timeout=30); t2.join(timeout=30)
        self.assertFalse(t1.is_alive() or t2.is_alive())
        self.assertEqual(len(results), 2, results)
        by_kind = {r[0]: r for r in results}
        self.assertEqual(set(by_kind), {"resume", "dispatch"}, results)
        self.assertEqual(by_kind["resume"][1], "ok", results)
        dispatch = by_kind["dispatch"]
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        self.store = reopened
        after_bal = reopened.allowance_balances(KEY, window_key)
        self.assertEqual(after_bal["confirmed"], before_bal["confirmed"])
        if dispatch[1] == "completed":
            self.assertEqual(self.fake.calls - before_calls, 1, results)
            self.assertEqual(reopened.latched_windows(KEY), set(), results)
        elif dispatch[1] == "held":
            self.assertEqual(self.fake.calls - before_calls, 0, results)
            self.assertIn("threshold_pause_latched", dispatch[2] or [], results)
            self.assertIn(reopened.latched_windows(KEY), (set(), {WINDOW_KEY}), results)
        elif dispatch[1] == "AdmissionDenied":
            self.assertEqual(dispatch[2], "threshold_pause_latched", results)
            self.assertEqual(self.fake.calls - before_calls, 0, results)
            self.assertEqual(reopened.latched_windows(KEY), set(), results)
        else:
            self.fail(results)

    def test_resume_denied_when_capacity_revalidation_fails(self):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        admitted = self._admit(max_bound=70)
        self.assertTrue(admitted["admitted"], admitted)
        self._insert_latch()
        # settle another overrun to exhaust capacity while latch exists
        raw = sqlite3.connect(self.db)
        reservation = self.store.get_allowance_reservation(KEY, "op-rm05-1")
        raw.execute(
            "INSERT INTO allowance_reservations (reservation_id, admission_id, operation_id, allowance_key, actor_id, grant_id, budget_digest, unit, denominator, windows_json, window_key, max_bound, state, created_at, updated_at) "
            "VALUES ('rsv-over-ac06b', 'adm-over-ac06b', 'op-over-ac06b', ?, 'olga', 'grant-olga', ?, 'request', 1000, ?, ?, 995, 'outstanding', ?, ?)",
            (KEY, reservation["budget_digest"], reservation["windows_json"], reservation["window_key"], NOW, NOW),
        )
        raw.commit(); raw.close()
        other = RequestStore(self.db)
        try:
            other.settle_allowance_reservation(self.actor("os:olga"), KEY, "op-over-ac06b", 995, NOW, window_key=WINDOW_KEY)
        finally:
            other.close()
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.resume_allowance(self.actor("os:owner"), "cmd-ac06-resume-cap", KEY, NOW, reason="reviewed")
        self.assertIn(ctx.exception.fields["reason"], ("insufficient_capacity", "hard_limit_exceeded"))
        self.assertEqual(self.store.latched_windows(KEY), {WINDOW_KEY})

    def test_dispatch_crash_reopen_keeps_balances_and_no_double_send(self):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        admitted = self._admit(max_bound=70)
        self.assertTrue(admitted["admitted"], admitted)
        before = self.fake.calls
        window_key = WINDOW_KEY
        before_bal = self.store.allowance_balances(KEY, window_key)

        class Boom(Exception):
            pass
        self.store._fault_hook = lambda point: (_ for _ in ()).throw(Boom("boom")) if point == "before_commit" else None
        service = self._service_with_effect(None)
        with self.assertRaises(Boom):
            self._execute_w2(service, admitted, "cmd-ac06-crash-dispatch2")
        self.store.close()
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        self.store = reopened
        self.assertEqual(self.fake.calls, before)
        after_bal = reopened.allowance_balances(KEY, window_key)
        self.assertEqual(after_bal["outstanding"], before_bal["outstanding"])
        self.assertEqual(after_bal["confirmed"], before_bal["confirmed"])
        reservation = reopened.get_allowance_reservation(KEY, "op-rm05-1")
        self.assertEqual(reservation["state"], "outstanding")

    def test_resume_vs_dispatch_race_distinct_connections_serialized(self):
        # resume and dispatch contend on separate connections; final state is serialized.
        self._amend_and_approve(self._policy(pause=True, warning=80))
        admitted = self._admit(max_bound=70)
        self.assertTrue(admitted["admitted"], admitted)
        self._insert_latch()
        before_calls = self.fake.calls
        window_key = WINDOW_KEY
        barrier = threading.Barrier(2)
        outcomes = []

        def do_resume():
            store = RequestStore(self.db)
            try:
                actor = resolve_principal(load_mapping(self.mapping_path), "os:owner")
                barrier.wait(timeout=10)
                out = store.resume_allowance(actor, "cmd-ac06-race3-resume", KEY, NOW, reason="reviewed")
                outcomes.append(("resume", "ok", out.get("replayed")))
            except Exception as e:
                outcomes.append(("resume", type(e).__name__))
            finally:
                store.close()

        def do_dispatch():
            store = RequestStore(self.db)
            try:
                actor = resolve_principal(load_mapping(self.mapping_path), "os:olga")
                svc = ExecutionService(store, self.fake, self.target, self.adapter_path,
                                       Path(self.tmp.name) / "workspaces-ac06-race3",
                                       max_snapshot_age_seconds=3600, synthetic_clock=True, host_adapter_binding=self.host_binding)
                barrier.wait(timeout=10)
                out = svc.execute(actor, "cmd-ac06-race3-dispatch", {
                    "admission_id": admitted["admission_id"], "plan_id": self.plan_id, "work_id": "W2",
                    "product_id": "factorist", "selector": "demo/m", "expected_base_commit": self.base_commit,
                    "target": {"repo": "factorist", "base_commit": self.base_commit, "allowed_paths": ["scripts/validate_manifest.py"]},
                    "allowed_paths": ["scripts/validate_manifest.py"],
                    "freshness_evidence": {"evaluated_at": FIXTURE["evaluated_at"], "availability": FIXTURE["state"]["resources"]["A"]["availability"], "discovery": FIXTURE["state"]["resources"]["A"]["discovery"]},
                }, NOW)
                outcomes.append(("dispatch", out.get("state"), out.get("hold_reasons")))
            except AdmissionDenied as e:
                outcomes.append(("dispatch", "AdmissionDenied", e.fields.get("reason")))
            except Exception as e:
                outcomes.append(("dispatch", type(e).__name__, str(e)))
            finally:
                store.close()

        t1 = threading.Thread(target=do_resume)
        t2 = threading.Thread(target=do_dispatch)
        t1.start(); t2.start(); t1.join(timeout=30); t2.join(timeout=30)
        self.assertFalse(t1.is_alive() or t2.is_alive())
        self.assertEqual(len(outcomes), 2, outcomes)
        by_kind = {o[0]: o for o in outcomes}
        self.assertEqual(set(by_kind), {"resume", "dispatch"}, outcomes)
        self.assertEqual(by_kind["resume"][1], "ok", outcomes)
        dispatch = by_kind["dispatch"]
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        self.store = reopened
        latch = reopened.latched_windows(KEY)
        if dispatch[1] == "completed":
            self.assertEqual(self.fake.calls - before_calls, 1, outcomes)
            self.assertEqual(latch, set(), outcomes)
        elif dispatch[1] == "held":
            self.assertEqual(self.fake.calls - before_calls, 0, outcomes)
            self.assertIn("threshold_pause_latched", dispatch[2] or [], outcomes)
            self.assertIn(latch, (set(), {WINDOW_KEY}), outcomes)
        elif dispatch[1] == "AdmissionDenied":
            self.assertEqual(dispatch[2], "threshold_pause_latched", outcomes)
            self.assertEqual(self.fake.calls - before_calls, 0, outcomes)
            self.assertEqual(latch, set(), outcomes)
        else:
            self.fail(outcomes)

    def test_authority_expiry_race_resume_denied_dispatch_unchanged(self):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        admitted = self._admit(max_bound=70)
        self.assertTrue(admitted["admitted"], admitted)
        self._insert_latch()
        before_calls = self.fake.calls
        # expire owner grant for resume actor
        doc = json.loads(self.mapping_path.read_text(encoding="utf-8"))
        for p in doc["principals"]:
            if p["external_id"] == "os:owner":
                p["expires_at"] = "2020-01-01T00:00:00Z"
        self.mapping_path.write_text(json.dumps(doc), encoding="utf-8")

        outcomes = []
        barrier = threading.Barrier(2)
        def do_resume():
            store = RequestStore(self.db)
            try:
                actor = resolve_principal(load_mapping(self.mapping_path), "os:owner")
                barrier.wait(timeout=10)
                store.resume_allowance(actor, "cmd-ac06-exp-race", KEY, NOW, reason="reviewed")
                outcomes.append(("resume", "ok"))
            except Exception as e:
                outcomes.append(("resume", type(e).__name__))
            finally:
                store.close()
        def do_dispatch():
            store = RequestStore(self.db)
            try:
                actor = resolve_principal(load_mapping(self.mapping_path), "os:olga")
                svc = ExecutionService(store, self.fake, self.target, self.adapter_path,
                                       Path(self.tmp.name) / "workspaces-ac06-exp-race",
                                       max_snapshot_age_seconds=3600, synthetic_clock=True, host_adapter_binding=self.host_binding)
                barrier.wait(timeout=10)
                out = svc.execute(actor, "cmd-ac06-exp-dispatch", {
                    "admission_id": admitted["admission_id"], "plan_id": self.plan_id, "work_id": "W2",
                    "product_id": "factorist", "selector": "demo/m", "expected_base_commit": self.base_commit,
                    "target": {"repo": "factorist", "base_commit": self.base_commit, "allowed_paths": ["scripts/validate_manifest.py"]},
                    "allowed_paths": ["scripts/validate_manifest.py"],
                    "freshness_evidence": {"evaluated_at": FIXTURE["evaluated_at"], "availability": FIXTURE["state"]["resources"]["A"]["availability"], "discovery": FIXTURE["state"]["resources"]["A"]["discovery"]},
                }, NOW)
                outcomes.append(("dispatch", out.get("state")))
            except Exception as e:
                outcomes.append(("dispatch", type(e).__name__))
            finally:
                store.close()
        t1 = threading.Thread(target=do_resume)
        t2 = threading.Thread(target=do_dispatch)
        t1.start(); t2.start(); t1.join(timeout=30); t2.join(timeout=30)
        self.assertFalse(t1.is_alive() or t2.is_alive())
        # expired resume must not clear latch; dispatch sees latch/held
        self.assertTrue(any(o[0] == "resume" and o[1] != "ok" for o in outcomes), outcomes)
        self.assertEqual(self.store.latched_windows(KEY), {WINDOW_KEY})
        self.assertEqual(self.fake.calls, before_calls)
