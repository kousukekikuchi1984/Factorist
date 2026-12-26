"""P12-MD02 (#199): mediation ledger persistence (offline, synthetic).

Smallest compatible store migration (schema v21 -> v22): trial
generations bound to existing admission/reservation identities,
unique request identities with monotonic allocated sequences, and
append-only mediation events. No dispatch is enabled here.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.store import (  # noqa: E402
    AdmissionDenied,
    ChangedPayload,
    DuplicateRequest,
    RequestStore,
)
from test_product_capacity_windows import KEY, CapacityWindowsTest  # noqa: E402
from test_product_verification import NOW  # noqa: E402

EXPIRES = "2029-01-01T00:00:00Z"


def _digest(label):
    return hashlib.sha256(label.encode()).hexdigest()


class MediationLedgerTest(CapacityWindowsTest):
    def setUp(self):
        super().setUp()
        doc = json.loads(self.mapping_path.read_text(encoding="utf-8"))
        olga_ops = None
        for entry in doc["principals"]:
            if entry["external_id"] == "os:olga":
                entry["operations"] = sorted(
                    set(entry["operations"])
                    | {"open_mediation_generation", "register_mediation_request"}
                )
                olga_ops = list(entry["operations"])
        doc["principals"].append({
            "external_id": "os:ivan", "principal_id": "ivan", "kind": "human",
            "grant_id": "grant-ivan", "operations": olga_ops,
            "products": ["factorist"], "expires_at": "2030-01-01T00:00:00Z",
            "revoked": False,
        })
        self.mapping_path.write_text(json.dumps(doc), encoding="utf-8")

    def _admitted(self, operation_id="op-md02-1", command_id="cmd-md02-admit"):
        admitted = self._admit(operation_id=operation_id, command_id=command_id, max_bound=10)
        self.assertTrue(admitted["admitted"], admitted)
        reservation = self.store.get_allowance_reservation(KEY, operation_id)
        return admitted, reservation

    def _open_payload(self, admitted, reservation, **overrides):
        payload = {
            "generation_id": "gen-md02-1",
            "trial_ref": "trial-md02-1",
            "approval_ref": "approval-md02-1",
            "product_id": "factorist",
            "plan_revision_digest": _digest("md02-plan-rev"),
            "policy_digest": _digest("md02-policy"),
            "admission_id": admitted["admission_id"],
            "reservation_id": reservation["reservation_id"],
            "allowance_key": reservation["allowance_key"],
            "window_key": reservation["window_key"],
            "route_digest": _digest("md02-route"),
            "expires_at": EXPIRES,
        }
        payload.update(overrides)
        return payload

    def _open(self, admitted, reservation, command_id="cmd-md02-open", **overrides):
        return self.store.open_mediation_generation(
            self.actor("os:olga"), command_id,
            self._open_payload(admitted, reservation, **overrides), NOW,
        )

    def _register(self, generation_id, request_id, command_id):
        return self.store.register_mediation_request(
            self.actor("os:olga"), command_id,
            {"generation_id": generation_id, "request_id": request_id,
             "product_id": "factorist"},
            NOW,
        )

    def _activate(self, generation_id, request_id, command_id, active=True, store=None):
        # MD08 compatibility: bookkeeping activation can no longer
        # mint the active state; activation goes through the
        # protected delivery path (begin_mediation_send), while
        # deactivation stays on the bookkeeping primitive.
        target_store = store or self.store
        if active:
            return target_store.begin_mediation_send(
                self.actor("os:olga"), command_id,
                {"generation_id": generation_id, "request_id": request_id,
                 "product_id": "factorist"}, NOW)
        return target_store.set_mediation_request_active(
            self.actor("os:olga"), command_id,
            {"generation_id": generation_id, "request_id": request_id,
             "product_id": "factorist"},
            NOW, active=False,
        )

    def test_fresh_open_register_sequence_events_and_no_double_debit(self):
        self._amend_and_approve(self._policy(self._two_windows()))
        admitted, reservation = self._admitted()
        before_bal = {
            wk: self.store.allowance_balances(KEY, wk)
            for wk in {reservation["window_key"]}
        }
        opened = self._open(admitted, reservation)
        self.assertEqual(opened["state"], "open")
        self.assertFalse(opened["replayed"])
        replay = self._open(admitted, reservation)
        self.assertTrue(replay["replayed"])
        with self.assertRaises(ChangedPayload):
            self._open(admitted, reservation, generation_id="gen-md02-other")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._open(admitted, reservation, command_id="cmd-md02-open-2",
                       generation_id="gen-md02-2")
        self.assertEqual(ctx.exception.fields["reason"], "mediation_trial_exists")

        r1 = self._register("gen-md02-1", "req-md02-1", "cmd-md02-reg-1")
        r2 = self._register("gen-md02-1", "req-md02-2", "cmd-md02-reg-2")
        self.assertEqual((r1["allocated_seq"], r2["allocated_seq"]), (1, 2))
        reg_replay = self._register("gen-md02-1", "req-md02-1", "cmd-md02-reg-1")
        self.assertTrue(reg_replay["replayed"])
        self.assertEqual(reg_replay["allocated_seq"], 1)
        with self.assertRaises(DuplicateRequest):
            self._register("gen-md02-1", "req-md02-1", "cmd-md02-reg-3")
        with self.assertRaises(ChangedPayload):
            self.store.register_mediation_request(
                self.actor("os:olga"), "cmd-md02-reg-1",
                {"generation_id": "gen-md02-1", "request_id": "req-md02-9",
                 "product_id": "factorist"},
                NOW,
            )

        events = self.store.list_mediation_events("gen-md02-1")
        self.assertEqual([e["event_kind"] for e in events],
                         ["generation_opened", "request_registered", "request_registered"])
        self.assertEqual([e["seq"] for e in events], [1, 2, 3])
        self.assertTrue(all(len(e["payload_digest"]) == 64 for e in events))
        gen = self.store.get_mediation_generation("gen-md02-1")
        self.assertEqual(gen["admission_id"], admitted["admission_id"])
        self.assertEqual(gen["reservation_id"], reservation["reservation_id"])
        self.assertEqual(gen["principal_id"], "olga")
        after_bal = {
            wk: self.store.allowance_balances(KEY, wk)
            for wk in {reservation["window_key"]}
        }
        self.assertEqual(after_bal, before_bal, "ledger writes must not debit allowances")

    def test_cross_scope_stale_and_rollback_leave_no_rows(self):
        self._amend_and_approve(self._policy(self._two_windows()))
        admitted, reservation = self._admitted()
        with self.assertRaises(AdmissionDenied) as ctx:
            self._open(admitted, reservation, window_key="bogus:window")
        self.assertEqual(ctx.exception.fields["reason"], "mediation_scope_mismatch")
        self.assertIsNone(self.store.get_mediation_generation("gen-md02-1"))
        with self.assertRaises(AdmissionDenied) as ctx:
            self._open(admitted, reservation, command_id="cmd-md02-open-bad-rsv",
                       reservation_id="rsv-does-not-exist")
        self.assertEqual(ctx.exception.fields["reason"], "mediation_scope_mismatch")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._open(admitted, reservation, command_id="cmd-md02-open-expired",
                       expires_at=NOW)
        self.assertEqual(ctx.exception.fields["reason"], "stale_generation")
        self.assertIsNone(self.store.get_mediation_generation("gen-md02-1"))
        self.assertEqual(self.store.list_mediation_events("gen-md02-1"), [])

        opened = self._open(admitted, reservation, command_id="cmd-md02-open-good")
        self.assertEqual(opened["state"], "open")
        # Register after expiry (now == expires_at is already stale/exclusive via <= check vs stored expiry)
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.register_mediation_request(
                self.actor("os:olga"), "cmd-md02-reg-late",
                {"generation_id": "gen-md02-1", "request_id": "req-late",
                 "product_id": "factorist"},
                EXPIRES,
            )
        self.assertEqual(ctx.exception.fields["reason"], "stale_generation")
        self.assertIsNone(self.store.get_mediation_request("gen-md02-1", "req-late"))

    def test_one_active_enforced_across_connections(self):
        self._amend_and_approve(self._policy(self._two_windows()))
        admitted, reservation = self._admitted()
        self._open(admitted, reservation)
        self._register("gen-md02-1", "req-md02-1", "cmd-md02-reg-1")
        self._register("gen-md02-1", "req-md02-2", "cmd-md02-reg-2")

        # MD08: bookkeeping activation requires a durable allocation.
        with self.assertRaises(AdmissionDenied) as ctx:
            self._activate("gen-md02-1", "req-md02-1", "cmd-md02-act-early")
        self.assertEqual(ctx.exception.fields["reason"], "not_allocated")
        for rid, cmd in (("req-md02-1", "cmd-md02-alloc-1"), ("req-md02-2", "cmd-md02-alloc-2")):
            self.store.allocate_mediation_request(
                self.actor("os:olga"), cmd,
                {"generation_id": "gen-md02-1", "request_id": rid,
                 "product_id": "factorist"}, NOW)
        act1 = self._activate("gen-md02-1", "req-md02-1", "cmd-md02-act-1")
        self.assertEqual(act1["state"], "active")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._activate("gen-md02-1", "req-md02-2", "cmd-md02-act-2")
        self.assertEqual(ctx.exception.fields["reason"], "unresolved_exposure")

        other = RequestStore(self.db, evidence_resolver=self.evidence_resolver)
        self.addCleanup(other.close)
        with self.assertRaises(AdmissionDenied) as ctx:
            self._activate("gen-md02-1", "req-md02-2", "cmd-md02-act-3", store=other)
        self.assertEqual(ctx.exception.fields["reason"], "unresolved_exposure")
        # MD08: deactivating an active request is a refused rewind;
        # sender return (complete) is the only way out of active.
        with self.assertRaises(AdmissionDenied) as ctx:
            self._activate("gen-md02-1", "req-md02-1", "cmd-md02-deact-1",
                           active=False, store=other)
        self.assertEqual(ctx.exception.fields["reason"], "mediation_rewind_refused")
        self.evidence_resolver.load({
            "kind": "mediation_arrival",
            "scope": {"product_id": "factorist", "plan_id": self.plan_id},
            "subject": {}, "source_authority": "synthetic_endpoint",
            "source_id": "arrival-md02-1", "source_revision": "1",
            "source_content_digest": hashlib.sha256(b"md02-arrival").hexdigest(),
            "row_locator": "synthetic:arrival:md02-1",
            "normalized_row_digest": hashlib.sha256(b"md02-arrival-norm").hexdigest(),
            "observed_at": NOW,
            "fields": {"generation_id": "gen-md02-1", "request_id": "req-md02-1",
                       "endpoint_id": "endpoint-md02",
                       "endpoint_digest": hashlib.sha256(b"md02-endpoint").hexdigest()},
        })
        other.record_mediation_arrival(
            self.actor("os:olga"), "cmd-md02-arrive-1",
            {"generation_id": "gen-md02-1", "request_id": "req-md02-1",
             "product_id": "factorist", "endpoint_id": "endpoint-md02",
             "arrival_ref": "arrival-md02-1",
             "endpoint_digest": hashlib.sha256(b"md02-endpoint").hexdigest()}, NOW)
        other.complete_mediation_send(
            self.actor("os:olga"), "cmd-md02-complete-1",
            {"generation_id": "gen-md02-1", "request_id": "req-md02-1",
             "product_id": "factorist"}, NOW)
        act2 = self._activate("gen-md02-1", "req-md02-2", "cmd-md02-act-4", store=other)
        self.assertEqual(act2["state"], "active")

        active = [r for r in self.store.list_mediation_requests("gen-md02-1")
                  if r["state"] == "active"]
        self.assertEqual([r["request_id"] for r in active], ["req-md02-2"])
        events = self.store.list_mediation_events("gen-md02-1")
        self.assertEqual([e["seq"] for e in events], list(range(1, len(events) + 1)))

    def test_conflicting_open_across_connections_exactly_one_wins(self):
        self._amend_and_approve(self._policy(self._two_windows()))
        admitted, reservation = self._admitted()
        barrier = threading.Barrier(2)
        outcomes = []

        def worker(idx):
            store = RequestStore(self.db)
            try:
                barrier.wait(timeout=10)
                result = store.open_mediation_generation(
                    self.actor("os:olga"), f"cmd-md02-race-{idx}",
                    self._open_payload(
                        admitted, reservation,
                        generation_id=f"gen-md02-race-{idx}",
                    ),
                    NOW,
                )
                outcomes.append(("ok", result))
            except AdmissionDenied as exc:
                outcomes.append(("denied", exc.fields.get("reason")))
            finally:
                store.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertFalse(any(t.is_alive() for t in threads))
        oks = [o for o in outcomes if o[0] == "ok"]
        denied = [o for o in outcomes if o[0] == "denied"]
        self.assertEqual(len(oks), 1, outcomes)
        self.assertEqual(len(denied), 1, outcomes)
        self.assertEqual(denied[0][1], "mediation_trial_exists")
        rows = self.store._conn.execute(
            "SELECT COUNT(*) FROM mediation_generations WHERE trial_ref = 'trial-md02-1'"
        ).fetchone()[0]
        self.assertEqual(rows, 1)

    def test_upgrade_from_preceding_schema_v21_and_reopen_stability(self):
        self._amend_and_approve(self._policy(self._two_windows()))
        admitted, reservation = self._admitted()
        self._open(admitted, reservation)
        self._register("gen-md02-1", "req-md02-1", "cmd-md02-reg-1")
        before_bal = self.store.allowance_balances(KEY, reservation["window_key"])
        self.store.close()

        raw = sqlite3.connect(self.db)
        raw.execute("DROP TABLE mediation_events")
        raw.execute("DROP TABLE mediation_requests")
        raw.execute("DROP TABLE mediation_generations")
        raw.execute("PRAGMA user_version=21")
        raw.commit()
        raw.close()

        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        self.store = reopened
        version = reopened._conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(version, 24)
        self.assertEqual(self.store.list_mediation_events("gen-md02-1"), [])
        after_bal = reopened.allowance_balances(KEY, reservation["window_key"])
        self.assertEqual(after_bal, before_bal, "upgrade must not double-debit or lose reservations")

        reopened2 = RequestStore(self.db)
        self.addCleanup(reopened2.close)
        self.assertEqual(
            reopened2._conn.execute("PRAGMA user_version").fetchone()[0], 24)
        # Idempotent reopen + repeat open still works on the upgraded schema.
        opened = self._open(admitted, reservation, command_id="cmd-md02-open-after-upgrade")
        self.assertEqual(opened["state"], "open")

    def test_events_append_only_triggers(self):
        self._amend_and_approve(self._policy(self._two_windows()))
        admitted, reservation = self._admitted()
        self._open(admitted, reservation)
        with self.assertRaises(sqlite3.Error):
            self.store._conn.execute(
                "UPDATE mediation_events SET event_kind = 'tampered'"
            )
        with self.assertRaises(sqlite3.Error):
            self.store._conn.execute("DELETE FROM mediation_events")
        with self.assertRaises(sqlite3.Error):
            self.store._conn.execute("DELETE FROM mediation_generations")
        events = self.store.list_mediation_events("gen-md02-1")
        self.assertEqual(len(events), 1)

    def test_cross_principal_same_command_replays_own_row(self):
        # Iceman R1 B1 regression: replay lookup must be principal-scoped.
        self._amend_and_approve(self._policy(self._two_windows()))
        admitted, reservation = self._admitted()
        # Ivan's own admission/reservation rows (store-level fixture;
        # AdmissionService would refuse a second intent for W2).
        conn = self.store._conn
        conn.execute(
            "INSERT INTO admissions (admission_id, evaluation_id, request_id, plan_id,"
            " work_id, product_id, resource, agent, selector, model, provider, account,"
            " profile, launcher_agent, adapter_executable, adapter_version, state,"
            " created_by, grant_id, created_at)"
            " VALUES ('adm-md02-ivan', 'eval-md02-ivan', 'R1', ?, 'W2', 'factorist',"
            " 'res', 'codex', 'demo/m', 'm', 'prov', 'acct', 'prof', 'codex',"
            " 'codex-acp', '2.13.0', 'admitted', 'ivan', 'grant-ivan', ?)",
            (self.plan_id, NOW),
        )
        conn.execute(
            "INSERT INTO allowance_reservations (reservation_id, admission_id,"
            " operation_id, allowance_key, actor_id, grant_id, budget_digest, unit,"
            " denominator, windows_json, window_key, max_bound, state, created_at,"
            " updated_at) VALUES ('rsv-md02-ivan', 'adm-md02-ivan', 'op-md02-ivan', ?,"
            " 'ivan', 'grant-ivan', ?, 'request', 100, ?, ?, 10, 'outstanding', ?, ?)",
            (KEY, reservation["budget_digest"], reservation["windows_json"],
             reservation["window_key"], NOW, NOW),
        )
        ivan_admitted = {"admission_id": "adm-md02-ivan"}
        ivan_reservation = self.store.get_allowance_reservation(KEY, "op-md02-ivan")

        olga_open = self._open(admitted, reservation, command_id="cmd-md02-shared")
        self.assertEqual(olga_open["generation_id"], "gen-md02-1")
        ivan_payload = self._open_payload(
            ivan_admitted, ivan_reservation,
            generation_id="gen-md02-ivan", trial_ref="trial-md02-ivan",
            approval_ref="approval-md02-ivan",
        )
        ivan_open = self.store.open_mediation_generation(
            self.actor("os:ivan"), "cmd-md02-shared", ivan_payload, NOW)
        self.assertFalse(ivan_open["replayed"])
        self.assertEqual(ivan_open["generation_id"], "gen-md02-ivan")

        ivan_replay = self.store.open_mediation_generation(
            self.actor("os:ivan"), "cmd-md02-shared", ivan_payload, NOW)
        self.assertTrue(ivan_replay["replayed"])
        self.assertEqual(ivan_replay["generation_id"], "gen-md02-ivan")
        self.assertEqual(ivan_replay["trial_ref"], "trial-md02-ivan")

    def test_noop_deactivate_consumes_command_id(self):
        # Iceman R1 B2 regression: a fresh no-op must record its outcome.
        self._amend_and_approve(self._policy(self._two_windows()))
        admitted, reservation = self._admitted()
        self._open(admitted, reservation)
        self._register("gen-md02-1", "req-md02-1", "cmd-md02-reg-1")
        events_before = len(self.store.list_mediation_events("gen-md02-1"))

        noop = self._activate("gen-md02-1", "req-md02-1", "cmd-md02-noop", active=False)
        self.assertFalse(noop["replayed"])
        self.assertEqual(noop["state"], "registered")
        self.assertEqual(len(self.store.list_mediation_events("gen-md02-1")), events_before + 1)

        replay = self._activate("gen-md02-1", "req-md02-1", "cmd-md02-noop", active=False)
        self.assertTrue(replay["replayed"])

        with self.assertRaises(ChangedPayload):
            self._activate("gen-md02-1", "req-md02-1", "cmd-md02-noop", active=True)
        self.assertEqual(
            self.store.get_mediation_request("gen-md02-1", "req-md02-1")["state"],
            "registered",
        )


if __name__ == "__main__":
    unittest.main()
