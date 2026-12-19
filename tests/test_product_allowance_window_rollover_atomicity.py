"""P12-AC05: atomic reservation/rollover with unequal window balances.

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

from factorist.admission import AdmissionService
from factorist.store import AdmissionDenied, ChangedPayload, DuplicateRequest, RequestStore, load_mapping, resolve_principal
from test_product_capacity_windows import CapacityWindowsTest, KEY
from test_product_verification import CATALOG, FIXTURE, NOW, patched_validator


class WindowRolloverAtomicityTest(CapacityWindowsTest):
    def _two_windows(self):
        return [
            {"kind": "fixed", "start": "2025-01-01T00:00:00Z", "end": "2030-01-01T00:00:00Z"},
            {"kind": "rolling", "anchor_at": "2025-12-01T00:00:00Z", "duration_seconds": 2592000},
        ]

    def _per_window_evidence(self, fixed_total=20, rolling_total=99, *, fixed_obs="2025-12-31T00:00:00Z", rolling_obs="2025-12-31T00:00:00Z"):
        from factorist.entitlement import applicable_windows, normalize_allowance_policy
        from factorist.freshness import to_epoch
        policy = self._policy(self._two_windows(), denominator=100)
        normalized = normalize_allowance_policy(policy, approved_budget_digest=policy["budget_revision_digest"], approved_currency="USD")
        windows = applicable_windows(normalized, to_epoch(NOW))
        fixed_key = [w["key"] for w in windows if w["kind"] == "fixed"][0]
        rolling_key = [w["key"] for w in windows if w["kind"] == "rolling"][0]
        return {
            "status": "measured",
            "source_kind": "provider_entitlement",
            "per_window": {
                fixed_key: {"window_key": fixed_key, "identity": "obs-synth-1", "coverage": "whole_attempt", "unit": "request", "value": 0, "other_consumption": fixed_total, "observed_at": fixed_obs, "expires_at": "2027-01-01T00:00:00Z"},
                rolling_key: {"window_key": rolling_key, "identity": "obs-synth-1", "coverage": "whole_attempt", "unit": "request", "value": 0, "other_consumption": rolling_total, "observed_at": rolling_obs, "expires_at": "2027-01-01T00:00:00Z"},
            },
        }

    def _window_keys(self):
        from factorist.entitlement import applicable_windows, normalize_allowance_policy
        from factorist.freshness import to_epoch
        policy = self._policy(self._two_windows(), denominator=100)
        normalized = normalize_allowance_policy(policy, approved_budget_digest=policy["budget_revision_digest"], approved_currency="USD")
        windows = applicable_windows(normalized, to_epoch(NOW))
        return {w["kind"]: w["key"] for w in windows}

    def _balances(self, store, key):
        return store.allowance_balances(KEY, key)

    def test_last_slot_race_distinct_observations_atomic(self):
        self._amend_and_approve(self._policy(self._two_windows(), denominator=100))
        keys = self._window_keys()
        before_fixed = self._balances(self.store, keys["fixed"])
        before_rolling = self._balances(self.store, keys["rolling"])
        slot_before = self.store._conn.execute("SELECT admission_id FROM slot_state WHERE id=1").fetchone()[0]

        outcomes = []
        barrier = threading.Barrier(2)
        def claim(command_id, operation_id, bound):
            store = RequestStore(self.db)
            try:
                actor = resolve_principal(load_mapping(self.mapping_path), "os:olga")
                service = AdmissionService(store, self.admission.allocist, CATALOG, max_snapshot_age_seconds=3600)
                payload = {
                    "request_id": "R1", "plan_id": self.plan_id, "work_id": "W2", "product_id": "factorist",
                    "required_account": "acct", "allocist_input": __import__('copy').deepcopy(FIXTURE),
                    "allowance_evidence": self._per_window_evidence(fixed_total=20, rolling_total=85),
                    "allowance_operation": {"operation_id": operation_id, "max_bound": bound, "request_bound": 100},
                }
                barrier.wait(timeout=10)
                result = service.admit(actor, command_id, payload, NOW)
                outcomes.append(("admitted", result.get("admitted")))
            except AdmissionDenied as exc:
                outcomes.append(("denied", exc.fields.get("reason")))
            except Exception as exc:
                outcomes.append(("error", type(exc).__name__, str(exc)))
            finally:
                store.close()

        threads = [threading.Thread(target=claim, args=("cmd-ac05-race-a", "op-ac05-race-a", 10)),
                   threading.Thread(target=claim, args=("cmd-ac05-race-b", "op-ac05-race-b", 10))]
        for t in threads: t.start()
        for t in threads: t.join(timeout=30)
        self.assertFalse(any(t.is_alive() for t in threads))
        admitted = [o for o in outcomes if o[0] == "admitted"]
        denied = [o for o in outcomes if o[0] == "denied"]
        self.assertEqual(len(admitted), 1, outcomes)
        self.assertEqual(len(denied), 1, outcomes)
        # slot and reservations committed together or none
        rows = self.store._conn.execute("SELECT COUNT(*) FROM allowance_reservations").fetchall()[0][0]
        slot = self.store._conn.execute("SELECT admission_id FROM slot_state WHERE id=1").fetchone()[0]
        self.assertEqual(rows, 1)
        self.assertIsNotNone(slot)
        # losing side left no partial window mutation
        after_fixed = self._balances(self.store, keys["fixed"])
        after_rolling = self._balances(self.store, keys["rolling"])
        self.assertEqual(after_fixed["outstanding"], before_fixed["outstanding"] + 10)
        self.assertEqual(after_rolling["outstanding"], before_rolling["outstanding"] + 10)
        self.assertEqual(after_fixed["confirmed"], before_fixed["confirmed"])
        self.assertEqual(after_rolling["confirmed"], before_rolling["confirmed"])

    def test_interrupt_reopen_replay_and_rollover_one_period(self):
        self._amend_and_approve(self._policy(self._two_windows(), denominator=100))
        keys = self._window_keys()
        fixed_before = self._balances(self.store, keys["fixed"])
        rolling_before = self._balances(self.store, keys["rolling"])

        # Interrupt between writes (before commit) => atomic rollback.
        class Boom(Exception):
            pass
        self.store._fault_hook = lambda point: (_ for _ in ()).throw(Boom("boom")) if point == "before_commit" else None
        with self.assertRaises(Boom):
            self._admit(command_id="cmd-ac05-int-1", operation_id="op-ac05-int-1", max_bound=10,
                        evidence=self._per_window_evidence(fixed_total=20, rolling_total=20))
        # reopen
        self.store.close()
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        self.store = reopened
        self.admission = AdmissionService(reopened, self.admission.allocist, CATALOG, max_snapshot_age_seconds=3600)

        # no partial reservation/slot
        self.assertEqual(reopened._conn.execute("SELECT COUNT(*) FROM allowance_reservations").fetchone()[0], 0)
        self.assertIsNone(reopened._conn.execute("SELECT admission_id FROM slot_state WHERE id=1").fetchone()[0])
        self.assertEqual(self._balances(reopened, keys["fixed"])['outstanding'], fixed_before['outstanding'])
        self.assertEqual(self._balances(reopened, keys["rolling"])['outstanding'], rolling_before['outstanding'])

        # replay identical after interruption succeeds as fresh command (no prior committed command)
        admitted = self.admission.admit(
            self.actor("os:olga"), "cmd-ac05-int-1-retry",
            {
                "request_id": "R1", "plan_id": self.plan_id, "work_id": "W2", "product_id": "factorist",
                "required_account": "acct", "allocist_input": __import__('copy').deepcopy(FIXTURE),
                "allowance_evidence": self._per_window_evidence(fixed_total=20, rolling_total=20),
                "allowance_operation": {"operation_id": "op-ac05-int-1", "max_bound": 10, "request_bound": 100},
            },
            NOW,
        )
        self.assertTrue(admitted["admitted"], admitted)
        # identical replay
        replay = self.admission.admit(
            self.actor("os:olga"), "cmd-ac05-int-1-retry",
            {
                "request_id": "R1", "plan_id": self.plan_id, "work_id": "W2", "product_id": "factorist",
                "required_account": "acct", "allocist_input": __import__('copy').deepcopy(FIXTURE),
                "allowance_evidence": self._per_window_evidence(fixed_total=20, rolling_total=20),
                "allowance_operation": {"operation_id": "op-ac05-int-1", "max_bound": 10, "request_bound": 100},
            },
            NOW,
        )
        self.assertTrue(replay.get("replayed"), replay)
        # conflicting replay
        with self.assertRaises(ChangedPayload):
            self.admission.admit(
                self.actor("os:olga"), "cmd-ac05-int-1-retry",
                {
                    "request_id": "R1", "plan_id": self.plan_id, "work_id": "W2", "product_id": "factorist",
                    "required_account": "acct", "allocist_input": __import__('copy').deepcopy(FIXTURE),
                    "allowance_evidence": self._per_window_evidence(fixed_total=20, rolling_total=20),
                    "allowance_operation": {"operation_id": "op-ac05-int-1", "max_bound": 11, "request_bound": 100},
                },
                NOW,
            )

        # roll only one period forward (rolling window)
        reopened.mark_allowance_unknown(self.actor("os:olga"), KEY, "op-ac05-int-1", NOW)
        row = reopened.get_allowance_reservation(KEY, "op-ac05-int-1")
        windows = json.loads(row["windows_json"])
        rolling = [w for w in windows if w["kind"] == "rolling"][0]
        start = rolling["start"]; end = rolling["end"]; dur = end-start
        next_key = f"{start+dur}:{end+dur}"
        cur = self._balances(reopened, rolling["key"])
        nxt = self._balances(reopened, next_key)
        self.assertEqual(cur["outstanding"], 10)
        self.assertEqual(nxt["outstanding"], 10)  # carried into next period
        self.assertEqual(cur["confirmed"], 0)
        self.assertEqual(nxt["confirmed"], 0)
        self.assertEqual(cur["retained_unknown"], 1)
        self.assertEqual(nxt["retained_unknown"], 1)

        # delayed settlement resolves unknown exposure
        reopened.resolve_allowance_unknown(self.actor("os:olga"), KEY, "op-ac05-int-1", 7, NOW, window_key=next_key)
        cur2 = self._balances(reopened, rolling["key"])
        nxt2b = self._balances(reopened, next_key)
        self.assertEqual(cur2["outstanding"], 0)
        self.assertEqual(nxt2b["outstanding"], 0)
        self.assertEqual(nxt2b["confirmed"], 7)
        # retained unknown cleared
        self.assertEqual(cur2["retained_unknown"], 0)
        self.assertEqual(nxt2b["retained_unknown"], 0)

    def test_migration_ambiguous_old_aggregate_no_new_rights(self):
        # Build a populated DB, then simulate preceding schema rows.
        self._amend_and_approve(self._policy(self._two_windows(), denominator=100))
        admitted = self._admit(command_id="cmd-ac05-mig-1", operation_id="op-ac05-mig-1", max_bound=10,
                               evidence=self._per_window_evidence(fixed_total=0, rolling_total=0))
        self.assertTrue(admitted["admitted"], admitted)
        # settle a row to have settled rows present
        # create another reservation by releasing slot? easier: insert a settled row directly
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        # add a settled reservation row (synthetic)
        conn.execute("""INSERT INTO allowance_reservations
            (reservation_id, admission_id, operation_id, allowance_key, actor_id, grant_id, budget_digest, unit, denominator,
             windows_json, window_key, max_bound, state, confirmed_amount, settled_window_key, overrun, request_bound,
             warning_threshold, hard_limit, pause_on_threshold, allowance_warning, external_consumption, external_observed_at,
             window_observations_json, created_at, updated_at)
            VALUES ('rsv-settled-1','adm-settled','op-settled','allowance:synthetic-shared-001','p-os-olga','g-os-olga','bd','request',100,
             ?, '1735689600:1893456000', 5, 'settled', 5, '1735689600:1893456000', 0, 100, NULL, NULL, 0, 0, 7, 1735603200,
             NULL, ?, ?)""",
            (json.dumps([{"kind":"fixed","key":"1735689600:1893456000","start":1735689600,"end":1893456000},{"kind":"rolling","key":"1767139200:1769731200","start":1767139200,"end":1769731200}], sort_keys=True), NOW, NOW))
        # make the existing outstanding reservation ambiguous old aggregate (no per-window observations)
        conn.execute("UPDATE allowance_reservations SET window_observations_json=NULL WHERE operation_id='op-ac05-mig-1'")
        conn.commit()
        conn.close()

        # reopen (migration/idempotent)
        self.store.close()
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        # idempotent reopen
        reopened2 = RequestStore(self.db)
        reopened2.close()

        # no invented allocation
        row = reopened.get_allowance_reservation(KEY, "op-ac05-mig-1")
        self.assertIsNone(row["window_observations_json"])
        settled = reopened.get_allowance_reservation(KEY, "op-settled")
        self.assertIsNotNone(settled)
        self.assertEqual(settled["state"], "settled")

        # ambiguous old aggregate gets no new dispatch rights
        gate = reopened.allowance_dispatch_gate(self.actor("os:olga"), admitted["admission_id"], now=NOW)
        self.assertEqual(gate["outcome"], "deny")
        self.assertEqual(gate["reason"], "ambiguous_sharing")

        # documented resolution path: reconcile/resolve held work explicitly, then new reservation with per-window evidence.
        # (No automatic rewrite/invented allocation.)
        row2 = reopened.get_allowance_reservation(KEY, "op-ac05-mig-1")
        self.assertEqual(row2["state"], "outstanding")
        self.assertIsNone(row2["window_observations_json"])
