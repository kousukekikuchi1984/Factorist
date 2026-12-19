"""P12-O: durable shared-allowance reservations bound to admission.

Exercises src/factorist/store.py reservation persistence and the
AdmissionService atomic slot+reservation commit with synthetic
policies/evidence only.
"""

import copy
import hashlib
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.store import AdmissionDenied, DuplicateRequest  # noqa: E402
from test_product_admission import NOW, AdmissionTestCase  # noqa: E402


def fresh_doc(evaluated=1767225000, expires=1767228600):
    import json

    doc = json.loads(
        (ROOT / "tests/fixtures/allocist-selected.input.json").read_text(encoding="utf-8")
    )
    doc["evaluated_at"] = evaluated
    for kind in ("availability", "discovery"):
        doc["state"]["resources"]["A"][kind]["expires_at"] = expires
        doc["state"]["resources"]["A"][kind]["as_of"] = evaluated - 600
    return doc


class AllowanceReservationTest(AdmissionTestCase):
    def setUp(self):
        super().setUp()
        self._rev_counter = 0
        self._policy_lock = threading.Lock()

    def _ensure_stored_policy(self, policy):
        # P12-RM01-F: payload policy cannot substitute for plan approval.
        # Amend+approve a revision carrying this exact policy once.
        from factorist.approvals import compute_plan_digests, canonical_policy_digest
        from factorist.entitlement import normalize_allowance_policy

        plan = self.store.get_plan(self.actor(), self.plan["plan_id"], NOW)
        try:
            normalized = normalize_allowance_policy(
                policy,
                approved_budget_digest=plan["budget_digest"],
                approved_currency=policy.get("currency") or plan.get("allowance_policy", {}).get("currency") if plan.get("allowance_policy") else policy.get("currency"),
            )
            want = canonical_policy_digest(normalized)
        except Exception:
            want = None
        if want is not None and plan.get("allowance_policy_digest") == want:
            return self.plan["plan_id"]
        with self._policy_lock:
            plan = self.store.get_plan(self.actor(), self.plan["plan_id"], NOW)
            if want is not None and plan.get("allowance_policy_digest") == want:
                return self.plan["plan_id"]
            self._rev_counter += 1
            n = self._rev_counter
            semantic = {
                "request_id": "R1",
                "product_id": "factorist",
                "mode": "supervised",
                "requirements": ["Reviewers need compact commit display"],
                "specification_refs": [
                    {
                        "source_id": "manifest-rule",
                        "revision": 1,
                        "digest": hashlib.sha256(b"rule").hexdigest(),
                    }
                ],
                "criteria": ["summary output stable", "storage unchanged"],
                "target": {"repo": "factorist", "base_commit": "57adbdc6992ee321625d9e90100f99367bf7f61c"},
                "budget": {"cap": "25", "currency": "USD"},
                "allowance_policy": policy,
                "work_items": [
                    {"work_id": "W1", "title": "Freeze oracle", "depends_on": []},
                    {"work_id": "W2", "title": "Implement", "depends_on": ["W1"]},
                ],
            }
            amended = self.approvals.amend_plan(
                self.actor("os:carol"), f"cmd-amend-rsv-{n}",
                {"plan_id": self.plan["plan_id"], **semantic}, NOW,
            )
            plan_id = amended["plan_id"]
            self.plan = {"plan_id": plan_id}
            self.approvals.approve_requirement(
                self.actor("os:paula"), f"cmd-req-rsv-{n}", plan_id, NOW
            )
            self.approvals.approve_plan(
                self.actor("os:leo"), f"cmd-planok-rsv-{n}", plan_id, NOW
            )
            self.approvals.approve_run(
                self.actor("os:olga"), f"cmd-run-w1-rsv-{n}", plan_id, "W1", NOW
            )
            self.approvals.record_work_pass(
                self.actor("os:olga"), f"cmd-pass-w1-rsv-{n}", plan_id, "W1", NOW
            )
            self.approvals.approve_run(
                self.actor("os:olga"), f"cmd-run-w2-rsv-{n}", plan_id, "W2", NOW
            )
            return plan_id

    def policy(self, **overrides):
        base = {
            "mode": "windowed",
            "allowance_key": "allowance:synthetic-shared-001",
            "sharing": "shared",
            "scope_id": "scope:factorist",
            "unit": "request",
            "denominator": 100,
            "window": {
                "kind": "fixed",
                "start": "2025-01-01T00:00:00Z",
                "end": "2030-01-01T00:00:00Z",
            },
            "enforcement": "provider_enforced",
            "budget_revision_digest": self.store.get_plan(
                self.actor(), self.plan["plan_id"], NOW
            )["budget_digest"],
        }
        base.update(overrides)
        return base

    def evidence(self, **overrides):
        base = {
            "status": "measured",
            "value": 3,
            "unit": "request",
            "coverage": "whole_attempt",
            "source_kind": "provider_entitlement",
            "observed_at": "2025-12-31T00:00:00Z",
            "expires_at": "2027-01-01T00:00:00Z",
            "other_consumption": 0,
        }
        base.update(overrides)
        return base

    def admit_with_reservation(self, command_id="cmd-rsv-1", operation_id="op-1", max_bound=10, work_id="W2", policy=None, doc=None, now=NOW, request_bound=None):
        policy = policy or self.policy()
        self._ensure_stored_policy(policy)
        operation = {"operation_id": operation_id, "max_bound": max_bound}
        # Default proven fan-out bound (RM06 requires one for every
        # allowance operation); explicit request_bound overrides,
        # and the fanout-cap test passes request_bound=None-missing
        # semantics via a sentinel below.
        if request_bound is None:
            operation["request_bound"] = 100
        else:
            operation["request_bound"] = request_bound
        payload = self.admit_payload(
            work_id=work_id,
            required_account="acct",
            allowance_policy=policy,
            allowance_evidence=self.evidence(),
            allowance_operation=operation,
        )
        if doc is not None:
            payload["allocist_input"] = doc
        return self.service.admit(self.actor(), command_id, payload, now)

    def test_admission_and_reservation_commit_together(self):
        outcome = self.admit_with_reservation()
        self.assertTrue(outcome["admitted"], outcome)
        reservation = self.store.get_allowance_reservation(
            "allowance:synthetic-shared-001", "op-1"
        )
        self.assertIsNotNone(reservation)
        self.assertEqual(reservation["state"], "outstanding")
        self.assertEqual(reservation["max_bound"], 10)
        self.assertEqual(reservation["admission_id"], outcome["admission_id"])
        self.assertEqual(reservation["actor_id"], "olga")
        balances = self.store.allowance_balances(
            "allowance:synthetic-shared-001", reservation["window_key"]
        )
        self.assertEqual(balances["outstanding"], 10)
        self.assertEqual(balances["confirmed"], 0)

    def test_identical_replay_idempotent_no_double_reservation(self):
        first = self.admit_with_reservation()
        replay = self.admit_with_reservation()
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["admission_id"], first["admission_id"])
        rows = self.store._conn.execute(
            "SELECT COUNT(*) FROM allowance_reservations"
        ).fetchone()[0]
        self.assertEqual(rows, 1)

    def test_warning_only_threshold_admits_with_warning_at_boundary(self):
        policy = self.policy(warning_threshold=80, hard_limit=100, denominator=1000)
        outcome = self.admit_with_reservation(policy=policy, max_bound=80)
        self.assertTrue(outcome["admitted"], outcome)
        self.assertTrue(outcome.get("allowance_warning"))
        # Identical replay restores the warning flag from the
        # persisted reservation instead of dropping it.
        replay = self.admit_with_reservation(policy=policy, max_bound=80)
        self.assertTrue(replay["replayed"], replay)
        self.assertTrue(replay.get("allowance_warning"))

    def test_below_warning_no_flag_and_at_hard_admits(self):
        policy = self.policy(warning_threshold=80, hard_limit=100, denominator=1000)
        outcome = self.admit_with_reservation(policy=policy, max_bound=70)
        self.assertTrue(outcome["admitted"], outcome)
        self.assertNotIn("allowance_warning", outcome)

    def test_at_hard_limit_admits_with_warning(self):
        # projected == hard_limit is admissible (deny only above),
        # and necessarily at/above the warning threshold. Since
        # P12-RM04 the evidence observation (value 3 above) counts
        # as trusted external consumption, so bound 97 projects
        # to exactly the limit (3 + 97 == 100).
        policy = self.policy(warning_threshold=80, hard_limit=100, denominator=1000)
        outcome = self.admit_with_reservation(policy=policy, max_bound=97)
        self.assertTrue(outcome["admitted"], outcome)
        self.assertTrue(outcome.get("allowance_warning"))

    def test_above_hard_limit_denies_before_routing(self):
        policy = self.policy(warning_threshold=80, hard_limit=100, denominator=1000)
        with self.assertRaises(AdmissionDenied) as ctx:
            self.admit_with_reservation(policy=policy, max_bound=101)
        self.assertEqual(ctx.exception.fields["reason"], "hard_limit_exceeded")
        self.assertEqual(self.fake.calls, 0)
        self.assertIsNone(self.store.find_admission_by_work(self.plan["plan_id"], "W2"))

    def test_pause_on_threshold_latches_until_resume(self):
        policy = self.policy(
            warning_threshold=80, hard_limit=1000, denominator=1000,
            pause_on_threshold=True,
        )
        with self.assertRaises(AdmissionDenied) as ctx:
            self.admit_with_reservation(policy=policy, max_bound=80)
        self.assertEqual(ctx.exception.fields["reason"], "threshold_pause")
        self.assertEqual(self.fake.calls, 0)
        # P12-RM05: the reached pause is latched — even a smaller
        # follow-up that would fit under the threshold is denied
        # until an authorized resume clears the latch.
        with self.assertRaises(AdmissionDenied) as ctx:
            self.admit_with_reservation(
                command_id="cmd-rsv-2", operation_id="op-2", max_bound=50, policy=policy
            )
        self.assertEqual(ctx.exception.fields["reason"], "threshold_pause_latched")
        rows = self.store._conn.execute(
            "SELECT COUNT(*) FROM allowance_reservations"
        ).fetchone()[0]
        self.assertEqual(rows, 0)

    def test_fanout_cap_requires_bounded_operation(self):
        policy = self.policy(max_requests_per_operation=3)
        # Default helper bound (100) exceeds the cap of 3.
        with self.assertRaises(AdmissionDenied) as ctx:
            self.admit_with_reservation(policy=policy, max_bound=10)
        self.assertEqual(ctx.exception.fields["reason"], "request_bound_exceeded")
        # Explicitly missing bound also denies fanout_unbounded.
        with self.assertRaises(AdmissionDenied) as ctx:
            self.service.admit(
                self.actor(), "cmd-rsv-fan-missing",
                self.admit_payload(
                    allowance_policy=policy,
                    allowance_evidence=self.evidence(),
                    allowance_operation={"operation_id": "op-missing", "max_bound": 10},
                ),
                NOW,
            )
        self.assertEqual(ctx.exception.fields["reason"], "fanout_unbounded")
        with self.assertRaises(AdmissionDenied) as ctx:
            self.admit_with_reservation(
                command_id="cmd-rsv-fan2", operation_id="op-2", max_bound=10,
                policy=policy, request_bound=5,
            )
        self.assertEqual(ctx.exception.fields["reason"], "request_bound_exceeded")
        outcome = self.admit_with_reservation(
            command_id="cmd-rsv-fan3", operation_id="op-3", max_bound=10,
            policy=policy, request_bound=3,
        )
        self.assertTrue(outcome["admitted"], outcome)
        reservation = self.store.get_allowance_reservation(
            "allowance:synthetic-shared-001", "op-3"
        )
        self.assertEqual(reservation["request_bound"], 3)

    def test_dispatch_gate_fanout_and_hard_limit(self):
        policy = self.policy(
            warning_threshold=90, hard_limit=100, denominator=1000,
            max_requests_per_operation=3,
        )
        outcome = self.admit_with_reservation(
            policy=policy, max_bound=60, request_bound=2
        )
        self.assertTrue(outcome["admitted"], outcome)
        # P12-RM06: caller estimates are advisory only — the gate
        # allows regardless of the declared count (even omitted
        # or above-bound estimates); the CountingSender at the
        # adapter boundary enforces request_bound=2. Malformed
        # estimates still deny.
        gate = self.store.allowance_dispatch_gate(outcome["admission_id"], internal_calls=2)
        self.assertEqual(gate["outcome"], "allow")
        gate = self.store.allowance_dispatch_gate(outcome["admission_id"])
        self.assertEqual(gate["outcome"], "allow")
        gate = self.store.allowance_dispatch_gate(outcome["admission_id"], internal_calls=99)
        self.assertEqual(gate["outcome"], "allow")
        gate = self.store.allowance_dispatch_gate(outcome["admission_id"], internal_calls="x")
        self.assertEqual(gate["outcome"], "deny")
        self.assertEqual(gate["reason"], "fanout_malformed")
        # A second outstanding bound (raw row, as a concurrent
        # admission would leave) pushes dispatch over the hard limit.
        self.store._conn.execute(
            "INSERT INTO allowance_reservations (reservation_id, admission_id,"
            " operation_id, allowance_key, actor_id, grant_id, budget_digest, unit,"
            " denominator, windows_json, window_key, max_bound, state, created_at,"
            " updated_at) VALUES ('rsv-x', 'adm-x', 'op-x',"
            " 'allowance:synthetic-shared-001', 'olga', 'grant-olga', 'digest',"
            " 'request', 1000, '[]', ?, 50, 'outstanding', ?, ?)",
            (
                self.store.get_allowance_reservation(
                    "allowance:synthetic-shared-001", "op-1"
                )["window_key"],
                NOW, NOW,
            ),
        )
        gate = self.store.allowance_dispatch_gate(outcome["admission_id"], internal_calls=1)
        self.assertEqual(gate["outcome"], "deny")
        self.assertEqual(gate["reason"], "hard_limit_exceeded")

    def test_dispatch_gate_threshold_pause_survives_restart(self):
        policy = self.policy(
            warning_threshold=80, hard_limit=1000, denominator=1000,
            pause_on_threshold=True,
        )
        outcome = self.admit_with_reservation(policy=policy, max_bound=60)
        self.assertTrue(outcome["admitted"], outcome)
        reservation = self.store.get_allowance_reservation(
            "allowance:synthetic-shared-001", "op-1"
        )
        self.store._conn.execute(
            "INSERT INTO allowance_reservations (reservation_id, admission_id,"
            " operation_id, allowance_key, actor_id, grant_id, budget_digest, unit,"
            " denominator, windows_json, window_key, max_bound, state, created_at,"
            " updated_at) VALUES ('rsv-y', 'adm-y', 'op-y',"
            " 'allowance:synthetic-shared-001', 'olga', 'grant-olga', 'digest',"
            " 'request', 1000, '[]', ?, 30, 'outstanding', ?, ?)",
            (reservation["window_key"], NOW, NOW),
        )
        self.store._conn.commit()
        gate = self.store.allowance_dispatch_gate(outcome["admission_id"])
        self.assertEqual(gate["reason"], "threshold_pause")
        # Restart: thresholds persist and the gate still denies.
        from factorist.store import RequestStore

        self.store.close()
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        persisted = reopened.get_allowance_reservation(
            "allowance:synthetic-shared-001", "op-1"
        )
        self.assertEqual(persisted["warning_threshold"], 80)
        self.assertEqual(persisted["pause_on_threshold"], 1)
        gate = reopened.allowance_dispatch_gate(outcome["admission_id"])
        self.assertEqual(gate["reason"], "threshold_pause")

    def test_unknown_max_bound_denies_before_routing(self):
        self._ensure_stored_policy(self.policy())
        payload = self.admit_payload(
            required_account="acct",
            allowance_policy=self.policy(),
            allowance_evidence=self.evidence(),
        )
        with self.assertRaises(AdmissionDenied) as ctx:
            self.service.admit(self.actor(), "cmd-rsv-nobound", payload, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "unknown_maximum_cost")
        self.assertEqual(self.fake.calls, 0)
        count = self.store._conn.execute(
            "SELECT COUNT(*) FROM allowance_reservations"
        ).fetchone()[0]
        self.assertEqual(count, 0)

    def test_exhausted_capacity_denies_before_routing(self):
        first = self.admit_with_reservation(max_bound=90)
        self.assertTrue(first["admitted"])
        # Settle the first reservation for its full bound.
        self.store.settle_allowance_reservation(
            self.actor(), "allowance:synthetic-shared-001", "op-1", 90, NOW,
            window_key=self.store.get_allowance_reservation(
                "allowance:synthetic-shared-001", "op-1"
            )["window_key"],
        )
        # A second work admission with bound 20 exceeds denom 100
        # (confirmed 90 + outstanding 0 + 20 > 100) -> deny.
        with self.assertRaises(AdmissionDenied) as ctx:
            self.admit_with_reservation(
                command_id="cmd-rsv-2", operation_id="op-2", max_bound=20, work_id="W1"
            )
        self.assertEqual(ctx.exception.fields["reason"], "insufficient_capacity")

    def test_settle_exactly_once_and_actor_ownership(self):
        self.admit_with_reservation()
        reservation = self.store.get_allowance_reservation(
            "allowance:synthetic-shared-001", "op-1"
        )
        # Wrong actor cannot settle.
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.settle_allowance_reservation(
                self.actor("os:carol"), "allowance:synthetic-shared-001", "op-1",
                5, NOW, window_key=reservation["window_key"],
            )
        self.assertEqual(ctx.exception.fields["reason"], "actor_mismatch")
        settled = self.store.settle_allowance_reservation(
            self.actor(), "allowance:synthetic-shared-001", "op-1", 7, NOW,
            window_key=reservation["window_key"],
        )
        self.assertEqual(settled["state"], "settled")
        self.assertEqual(settled["confirmed_amount"], 7)
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.settle_allowance_reservation(
                self.actor(), "allowance:synthetic-shared-001", "op-1", 7, NOW,
                window_key=reservation["window_key"],
            )
        self.assertEqual(ctx.exception.fields["reason"], "already_settled")
        balances = self.store.allowance_balances(
            "allowance:synthetic-shared-001", reservation["window_key"]
        )
        self.assertEqual(balances["confirmed"], 7)
        self.assertEqual(balances["outstanding"], 0)

    def test_negative_actual_and_bad_window_key_rejected(self):
        self.admit_with_reservation()
        reservation = self.store.get_allowance_reservation(
            "allowance:synthetic-shared-001", "op-1"
        )
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.settle_allowance_reservation(
                self.actor(), "allowance:synthetic-shared-001", "op-1", -5, NOW,
                window_key=reservation["window_key"],
            )
        self.assertEqual(ctx.exception.fields["reason"], "invalid_actual")
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.settle_allowance_reservation(
                self.actor(), "allowance:synthetic-shared-001", "op-1", 5, NOW,
                window_key=None,
            )
        self.assertEqual(ctx.exception.fields["reason"], "invalid_window_key")
        # Existence precedes amount validation.
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.settle_allowance_reservation(
                self.actor(), "allowance:synthetic-shared-001", "op-nope", -5, NOW,
                window_key=reservation["window_key"],
            )
        self.assertEqual(ctx.exception.fields["reason"], "unknown_reservation")
        # SQLite-range overflow and whitespace-padded keys are invalid.
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.settle_allowance_reservation(
                self.actor(), "allowance:synthetic-shared-001", "op-1", 2**63, NOW,
                window_key=reservation["window_key"],
            )
        self.assertEqual(ctx.exception.fields["reason"], "invalid_actual")
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.settle_allowance_reservation(
                self.actor(), "allowance:synthetic-shared-001", "op-1", 5, NOW,
                window_key=f" {reservation['window_key']} ",
            )
        self.assertEqual(ctx.exception.fields["reason"], "invalid_window_key")
        for bad_key in ("+1:2", "01:2", "1: 2", "1:+2"):
            with self.subTest(window_key=bad_key):
                with self.assertRaises(AdmissionDenied) as ctx:
                    self.store.settle_allowance_reservation(
                        self.actor(), "allowance:synthetic-shared-001", "op-1", 5, NOW,
                        window_key=bad_key,
                    )
                self.assertEqual(ctx.exception.fields["reason"], "invalid_window_key")
        # Balances unchanged by every rejected transition.
        balances = self.store.allowance_balances(
            "allowance:synthetic-shared-001", reservation["window_key"]
        )
        self.assertEqual(balances["confirmed"], 0)
        self.assertEqual(balances["outstanding"], 10)

    def test_overrun_flag_recorded_on_settle(self):
        self.admit_with_reservation(max_bound=10)
        reservation = self.store.get_allowance_reservation(
            "allowance:synthetic-shared-001", "op-1"
        )
        settled = self.store.settle_allowance_reservation(
            self.actor(), "allowance:synthetic-shared-001", "op-1", 25, NOW,
            window_key=reservation["window_key"],
        )
        self.assertEqual(settled["overrun"], 1)
        self.assertEqual(settled["confirmed_amount"], 25)

    def test_fault_before_commit_rolls_back_reservation(self):
        from factorist.admission import AdmissionService
        from factorist.store import RequestStore
        from test_product_admission import CATALOG

        calls = {"n": 0}

        def hook(point):
            if point == "before_commit" and calls["n"] == 0:
                calls["n"] += 1
                raise RuntimeError("simulated crash")

        hooked = RequestStore(self.db, fault_hook=hook)
        self.addCleanup(hooked.close)
        service = AdmissionService(
            hooked, self.fake, CATALOG, max_snapshot_age_seconds=3600
        )
        self._ensure_stored_policy(self.policy())
        payload = self.admit_payload(
            required_account="acct",
            allowance_policy=self.policy(),
            allowance_evidence=self.evidence(),
            allowance_operation={"operation_id": "op-fault", "max_bound": 10, "request_bound": 100},
        )
        with self.assertRaises(RuntimeError):
            service.admit(self.actor(), "cmd-rsv-fault", payload, NOW)
        rows = self.store._conn.execute(
            "SELECT COUNT(*) FROM allowance_reservations"
        ).fetchone()[0]
        self.assertEqual(rows, 0)
        admissions = self.store._conn.execute(
            "SELECT COUNT(*) FROM admissions"
        ).fetchone()[0]
        self.assertEqual(admissions, 0)

    def test_unknown_retention_blocks_then_resolves_once(self):
        self.admit_with_reservation()
        reservation = self.store.get_allowance_reservation(
            "allowance:synthetic-shared-001", "op-1"
        )
        self.store.mark_allowance_unknown(
            self.actor(), "allowance:synthetic-shared-001", "op-1", NOW
        )
        # Retained unknown effects block any new reservation.
        with self.assertRaises(AdmissionDenied) as ctx:
            self.admit_with_reservation(
                command_id="cmd-rsv-blocked", operation_id="op-2", work_id="W1"
            )
        self.assertEqual(
            ctx.exception.fields["reason"], "unknown_effects_outstanding"
        )
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.settle_allowance_reservation(
                self.actor(), "allowance:synthetic-shared-001", "op-1", 5, NOW,
                window_key=reservation["window_key"],
            )
        self.assertEqual(ctx.exception.fields["reason"], "retained_unknown")
        resolved = self.store.resolve_allowance_unknown(
            self.actor(), "allowance:synthetic-shared-001", "op-1", 5, NOW,
            window_key=reservation["window_key"],
        )
        self.assertEqual(resolved["state"], "settled")
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.resolve_allowance_unknown(
                self.actor(), "allowance:synthetic-shared-001", "op-1", 5, NOW,
                window_key=reservation["window_key"],
            )
        self.assertEqual(ctx.exception.fields["reason"], "already_settled")

    def test_rollover_carries_outstanding_and_settles_into_new_window(self):
        # Window 1: fixed policy window ending at epoch X; reserve.
        policy = self.policy(window={
            "kind": "rolling",
            "anchor_at": "2025-12-01T00:00:00Z",
            "duration_seconds": 2592000,
        })
        first = self.admit_with_reservation(policy=policy, max_bound=40)
        self.assertTrue(first["admitted"], first)
        reservation = self.store.get_allowance_reservation(
            "allowance:synthetic-shared-001", "op-1"
        )
        first_window = reservation["window_key"]
        # Next rolling window key: 30 days later.
        start = int(first_window.split(":")[0])
        next_window = f"{start + 2592000}:{start + 2 * 2592000}"
        balances = self.store.allowance_balances(
            "allowance:synthetic-shared-001", next_window
        )
        self.assertEqual(balances["confirmed"], 0)
        self.assertEqual(balances["outstanding"], 40)  # carried, not reset
        settled = self.store.settle_allowance_reservation(
            self.actor(), "allowance:synthetic-shared-001", "op-1", 35, NOW,
            window_key=next_window,
        )
        self.assertEqual(settled["settled_window_key"], next_window)
        balances = self.store.allowance_balances(
            "allowance:synthetic-shared-001", next_window
        )
        self.assertEqual(balances["confirmed"], 35)
        self.assertEqual(balances["outstanding"], 0)

    def test_restart_preserves_reservation(self):
        self.admit_with_reservation()
        db = self.db
        self.store.close()
        from factorist.store import RequestStore

        reopened = RequestStore(db)
        self.addCleanup(reopened.close)
        reservation = reopened.get_allowance_reservation(
            "allowance:synthetic-shared-001", "op-1"
        )
        self.assertIsNotNone(reservation)
        self.assertEqual(reservation["state"], "outstanding")
        self.assertEqual(reservation["max_bound"], 10)

    def test_simultaneous_claims_across_connections_one_wins(self):
        # Two service instances on separate connections race for
        # the last capacity (denominator 100, bounds 60 + 60).
        from factorist.admission import AdmissionService
        from factorist.store import RequestStore
        from test_product_admission import CATALOG
        from test_product_execution import FakeAllocist

        outcomes = []

        def make_payload(operation_id, work_id):
            return self.admit_payload(
                work_id=work_id,
                required_account="acct",
                allowance_policy=self.policy(),
                allowance_evidence=self.evidence(),
                allowance_operation={"operation_id": operation_id, "max_bound": 60, "request_bound": 100},
            )

        self._ensure_stored_policy(self.policy())
        barrier = threading.Barrier(2)

        def claim(command_id, payload):
            # Each connection is created inside its own thread
            # (sqlite connections are thread-bound).
            barrier.wait(timeout=10)
            store = RequestStore(self.db)
            service = AdmissionService(
                store, FakeAllocist(), CATALOG, max_snapshot_age_seconds=3600
            )
            try:
                result = service.admit(self.actor(), command_id, payload, NOW)
                outcomes.append(("admitted", result.get("admitted"), result.get("reason")))
            except Exception as exc:  # noqa: BLE001 - asserted below
                outcomes.append(
                    ("raised", getattr(exc, "fields", {}).get("reason"), repr(exc))
                )
            finally:
                store.close()

        threads = [
            threading.Thread(target=claim, args=("cmd-race-a", make_payload("op-a", "W2"))),
            threading.Thread(target=claim, args=("cmd-race-b", make_payload("op-b", "W1"))),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertFalse(any(t.is_alive() for t in threads))
        admitted = [o for o in outcomes if o[0] == "admitted" and o[1] is True]
        self.assertEqual(len(admitted), 1, outcomes)
        losers = [o for o in outcomes if o not in admitted]
        self.assertEqual(len(losers), 1, outcomes)
        self.assertIn(losers[0][1], ("insufficient_capacity", "slot_conflict"), outcomes)
        rows = self.store._conn.execute(
            "SELECT COUNT(*) FROM allowance_reservations"
        ).fetchone()[0]
        self.assertEqual(rows, 1)


if __name__ == "__main__":
    unittest.main()
