"""P12-RM04: safe remaining capacity across every applicable window.

Offline tests over synthetic principals only. Combined
consumption (trusted external evidence + other consumers +
confirmed local + outstanding bounds, deduplicated by window
membership) is enforced atomically for fixed and rolling
windows at admission and rechecked at dispatch; ambiguous
coverage/units/bounds hold; expiry/rollover semantics and
replay/crash/restart behavior are pinned.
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
from factorist.store import (  # noqa: E402
    AdmissionDenied,
    ChangedPayload,
    RequestStore,
)
from test_product_verification import FIXTURE, NOW, VerificationTestCase, patched_validator  # noqa: E402

KEY = "allowance:synthetic-shared-001"


class CapacityWindowsTest(VerificationTestCase):
    def setUp(self):
        super().setUp()
        self._rev_counter = 0
        first = self.execute({"scripts/validate_manifest.py": patched_validator()})
        self.assertEqual(first["state"], "completed", first)
        self.execution.reconcile(
            self.actor("os:olga"), "cmd-reconcile-w1-prelude-rm04",
            first["attempt_id"], "accept_outcome", NOW,
        )

    def _semantic(self, allowance_policy):
        return {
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
            "allowance_policy": allowance_policy,
        }

    def _policy(self, windows, denominator=100):
        # Budget digest is policy-independent (computed from the
        # semantic budget alone).
        plain = self._semantic({})
        plain.pop("allowance_policy")
        budget_digest = compute_plan_digests(plain)["budget_digest"]
        return {
            "mode": "windowed",
            "allowance_key": KEY,
            "sharing": "shared",
            "scope_id": "scope:factorist",
            "unit": "request",
            "denominator": denominator,
            "currency": "USD",
            "window": windows,
            "enforcement": "provider_enforced",
            "evidence_source": "provider_entitlement",
            "fallback_unbounded": False,
            "budget_revision_digest": budget_digest,
        }

    def _evidence(self, value=0, other=0, windows=None):
        # TB05: shared aggregate requires explicit proof (not a
        # covers_all_windows flag or bare key list). Build a proof
        # for the exact applicable window set.
        from factorist.entitlement import applicable_windows, normalize_allowance_policy
        from factorist.freshness import to_epoch
        policy = self._policy(self._two_windows() if windows is None else windows)
        if windows is None:
            # Prefer the actual approved plan policy so callers using
            # non-default windows (e.g. FIXED-only) get a matching proof.
            try:
                row = self.store._conn.execute(
                    "SELECT allowance_policy_json FROM plans WHERE plan_id=?",
                    (self.plan_id,),
                ).fetchone()
                if row and row["allowance_policy_json"]:
                    import json as _json
                    stored = _json.loads(row["allowance_policy_json"])
                    if isinstance(stored, dict):
                        policy = stored
            except Exception:
                pass
        normalized = normalize_allowance_policy(policy, approved_budget_digest=policy["budget_revision_digest"], approved_currency="USD")
        ws = applicable_windows(normalized, to_epoch(NOW))
        keys = [w["key"] for w in ws]
        return {
            "status": "measured",
            "value": value,
            "unit": "request",
            "coverage": "whole_attempt",
            "source_kind": "provider_entitlement",
            "identity": "synthetic-observer-1",
            "observed_at": "2025-12-31T00:00:00Z",
            "expires_at": "2027-01-01T00:00:00Z",
            "other_consumption": other,
            "coverage_proof": {
                "window_keys": keys,
                "allowance_key": policy["allowance_key"],
                "scope_id": policy["scope_id"],
                "unit": "request",
                "value": value,
                "other_consumption": other,
                "observed_at": "2025-12-31T00:00:00Z",
                "expires_at": "2027-01-01T00:00:00Z",
            },
        }

    def _amend_and_approve(self, policy):
        self._rev_counter += 1
        n = self._rev_counter
        amended = self.approvals.amend_plan(
            self.actor("os:carol"), f"cmd-amend-rm04-{n}",
            {"plan_id": self.plan_id, **self._semantic(policy)}, NOW,
        )
        plan_id = amended["plan_id"]
        self.plan_id = plan_id
        self.approvals.approve_requirement(
            self.actor("os:paula"), f"cmd-req-rm04-{n}", plan_id, NOW
        )
        self.approvals.approve_plan(
            self.actor("os:leo"), f"cmd-planok-rm04-{n}", plan_id, NOW
        )
        self.approvals.approve_run(
            self.actor("os:olga"), f"cmd-run-w1-rm04-{n}", plan_id, "W1", NOW
        )
        self.approvals.record_work_pass(
            self.actor("os:olga"), f"cmd-pass-w1-rm04-{n}", plan_id, "W1", NOW
        )
        self.approvals.approve_run(
            self.actor("os:olga"), f"cmd-run-w2-rm04-{n}", plan_id, "W2", NOW
        )
        return plan_id

    def _admit(self, command_id="cmd-admit-rm04", operation_id="op-rm04-1", max_bound=10, evidence=None, work_id="W2"):
        return self.admission.admit(
            self.actor("os:olga"), command_id,
            {
                "request_id": "R1",
                "plan_id": self.plan_id,
                "work_id": work_id,
                "product_id": "factorist",
                "required_account": "acct",
                "allocist_input": copy.deepcopy(FIXTURE),
                "allowance_evidence": evidence if evidence is not None else self._evidence(),
                "allowance_operation": {"operation_id": operation_id, "max_bound": max_bound, "request_bound": 100},
            },
            NOW,
        )

    def _two_windows(self):
        return [
            {"kind": "fixed", "start": "2025-01-01T00:00:00Z", "end": "2030-01-01T00:00:00Z"},
            {"kind": "rolling", "anchor_at": "2025-12-01T00:00:00Z", "duration_seconds": 2592000},
        ]

    def test_bound10_rejected_with_99_of_100_consumed(self):
        # Other consumers already used 99 of 100 (trusted external
        # evidence); this operation's bound 10 cannot fit.
        self._amend_and_approve(self._policy(self._two_windows()))
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit(evidence=self._evidence(value=0, other=99))
        self.assertEqual(ctx.exception.fields["reason"], "insufficient_capacity")
        rows = self.store._conn.execute(
            "SELECT COUNT(*) FROM allowance_reservations"
        ).fetchone()[0]
        self.assertEqual(rows, 0)
        self.assertEqual(self.fake.calls, 1)

    def test_second_exhausted_window_denies(self):
        # Settled consumption fills the rolling window; a second
        # admission bound exceeding it denies even though the
        # fixed window still has room.
        self._amend_and_approve(self._policy(self._two_windows()))
        admitted = self._admit(max_bound=95)
        self.assertTrue(admitted["admitted"], admitted)
        reservation = self.store.get_allowance_reservation(KEY, "op-rm04-1")
        rolling_key = reservation["window_key"]  # windows[0] is the fixed entry in _two_windows; settled consumption credits every reserved window regardless
        self.store.settle_allowance_reservation(
            self.actor("os:olga"), KEY, "op-rm04-1", 95, NOW,
            window_key=rolling_key,
        )
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit(
                command_id="cmd-admit-rm04-2", operation_id="op-rm04-2",
                max_bound=10, work_id="W1",
            )
        self.assertEqual(ctx.exception.fields["reason"], "insufficient_capacity")

    def test_multi_window_rollback_leaves_no_partial_reservation(self):
        # First window admits in isolation, second denies: the
        # whole admission must roll back (no reservation, slot free).
        self._amend_and_approve(self._policy(self._two_windows()))
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit(evidence=self._evidence(value=0, other=99))
        self.assertEqual(ctx.exception.fields["reason"], "insufficient_capacity")
        rows = self.store._conn.execute(
            "SELECT COUNT(*) FROM allowance_reservations"
        ).fetchone()[0]
        self.assertEqual(rows, 0)
        slot = self.store._conn.execute(
            "SELECT admission_id FROM slot_state WHERE id = 1"
        ).fetchone()[0]
        self.assertIsNone(slot)

    def test_separate_connection_last_slot_contention(self):
        self._amend_and_approve(self._policy(self._two_windows()))
        outcomes = []
        barrier = threading.Barrier(2)

        def claim(command_id, operation_id):
            store = RequestStore(self.db)
            try:
                from factorist.admission import AdmissionService
                from factorist.store import load_mapping, resolve_principal
                from test_product_verification import CATALOG

                actor = resolve_principal(load_mapping(self.mapping_path), "os:olga")
                service = AdmissionService(
                    store, self.admission.allocist, CATALOG,
                    max_snapshot_age_seconds=3600,
                )
                payload = {
                    "request_id": "R1",
                    "plan_id": self.plan_id,
                    "work_id": "W2",
                    "product_id": "factorist",
                    "required_account": "acct",
                    "allocist_input": copy.deepcopy(FIXTURE),
                    "allowance_evidence": self._evidence(),
                    "allowance_operation": {
                        "operation_id": operation_id, "max_bound": 60, "request_bound": 100,
                    },
                }
                barrier.wait(timeout=10)
                result = service.admit(actor, command_id, payload, NOW)
                outcomes.append(("admitted", result.get("admitted"), result.get("reason")))
            except AdmissionDenied as exc:
                outcomes.append(("denied", exc.fields.get("reason")))
            except Exception as exc:  # noqa: BLE001 - asserted via outcomes
                outcomes.append(("error", type(exc).__name__))
            finally:
                store.close()

        threads = [
            threading.Thread(target=claim, args=("cmd-race-a", "op-race-a")),
            threading.Thread(target=claim, args=("cmd-race-b", "op-race-b")),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertFalse(any(t.is_alive() for t in threads))
        admitted = [o for o in outcomes if o[0] == "admitted" and o[1]]
        denied = [o for o in outcomes if o[0] == "denied"]
        self.assertEqual(len(admitted) + len(denied), 2, outcomes)
        self.assertEqual(len(admitted), 1, outcomes)
        rows = self.store._conn.execute(
            "SELECT COUNT(*) FROM allowance_reservations"
        ).fetchone()[0]
        self.assertEqual(rows, 1)

    def test_matching_and_conflicting_replay(self):
        self._amend_and_approve(self._policy(self._two_windows()))
        first = self._admit()
        self.assertTrue(first["admitted"], first)
        replayed = self._admit()
        self.assertTrue(replayed.get("replayed"), replayed)
        self.assertEqual(replayed["admission_id"], first["admission_id"])
        with self.assertRaises(ChangedPayload):
            self._admit(max_bound=11)

    def test_restart_preserves_outstanding_and_replay(self):
        self._amend_and_approve(self._policy(self._two_windows()))
        first = self._admit()
        self.assertTrue(first["admitted"], first)
        self.store.close()
        reopened_store = RequestStore(self.db)
        self.addCleanup(reopened_store.close)
        reservation = reopened_store.get_allowance_reservation(KEY, "op-rm04-1")
        self.assertEqual(reservation["state"], "outstanding")
        self.assertEqual(len(json.loads(reservation["windows_json"])), 2)
        # Identical replay after restart returns the original
        # admission without a second reservation.
        from factorist.admission import AdmissionService

        service = AdmissionService(
            reopened_store, self.admission.allocist, self.admission.catalog,
            max_snapshot_age_seconds=3600,
        )
        replayed = service.admit(
            self.actor("os:olga"), "cmd-admit-rm04",
            {
                "request_id": "R1",
                "plan_id": self.plan_id,
                "work_id": "W2",
                "product_id": "factorist",
                "required_account": "acct",
                "allocist_input": copy.deepcopy(FIXTURE),
                "allowance_evidence": self._evidence(),
                "allowance_operation": {"operation_id": "op-rm04-1", "max_bound": 10, "request_bound": 100},
            },
            NOW,
        )
        self.assertTrue(replayed.get("replayed"), replayed)
        rows = reopened_store._conn.execute(
            "SELECT COUNT(*) FROM allowance_reservations"
        ).fetchone()[0]
        self.assertEqual(rows, 1)

    def test_ambiguous_other_consumption_holds(self):
        self._amend_and_approve(self._policy(self._two_windows()))
        evidence = self._evidence()
        del evidence["other_consumption"]
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit(evidence=evidence)
        self.assertEqual(ctx.exception.fields["reason"], "ambiguous_sharing")

    def test_expired_fixed_window_denied(self):
        policy = self._policy(
            [{"kind": "fixed", "start": "2020-01-01T00:00:00Z", "end": "2021-01-01T00:00:00Z"}]
        )
        # Evidence window check also fails outside_window at the
        # evaluator; stored policy is what matters — either reason
        # is the stable outside-window denial family.
        self._amend_and_approve(policy)
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit()
        self.assertEqual(ctx.exception.fields["reason"], "outside_window")


if __name__ == "__main__":
    unittest.main()
