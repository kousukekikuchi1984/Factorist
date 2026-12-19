"""P12-RM01-F: explicit allowance authorization for legacy plans.

Offline, synthetic only. New plans must declare an approved allowance
policy or an explicit exemption at creation/amendment; admission and
dispatch deny legacy rows (neither) even when caller documents agree.
Historical rows stay readable; reapproval via a fresh authorized
revision restores admission. Denials create no reservation/send.
"""

import copy
import hashlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.store import AdmissionDenied, InvalidPayload, RequestStore  # noqa: E402
from test_product_verification import FIXTURE, NOW, VerificationTestCase, patched_validator  # noqa: E402


class LegacyAllowanceTest(VerificationTestCase):
    def setUp(self):
        super().setUp()
        self._rev = 0
        # Free the single slot from prepare's W1 admission.
        first = self.execute({"scripts/validate_manifest.py": patched_validator()})
        self.assertEqual(first["state"], "completed", first)
        self.execution.reconcile(
            self.actor("os:olga"), "cmd-reconcile-w1-prelude-rm01f",
            first["attempt_id"], "accept_outcome", NOW,
        )

    def _semantic(self, **extra):
        semantic = {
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
        }
        semantic.update(extra)
        return semantic

    def _amend_and_approve(self, **extra):
        self._rev += 1
        n = self._rev
        amended = self.approvals.amend_plan(
            self.actor("os:carol"), f"cmd-amend-rm01f-{n}",
            {"plan_id": self.plan_id, **self._semantic(**extra)}, NOW,
        )
        plan_id = amended["plan_id"]
        self.plan_id = plan_id
        self.approvals.approve_requirement(
            self.actor("os:paula"), f"cmd-req-rm01f-{n}", plan_id, NOW
        )
        self.approvals.approve_plan(
            self.actor("os:leo"), f"cmd-planok-rm01f-{n}", plan_id, NOW
        )
        self.approvals.approve_run(
            self.actor("os:olga"), f"cmd-run-w1-rm01f-{n}", plan_id, "W1", NOW
        )
        self.approvals.record_work_pass(
            self.actor("os:olga"), f"cmd-pass-w1-rm01f-{n}", plan_id, "W1", NOW
        )
        self.approvals.approve_run(
            self.actor("os:olga"), f"cmd-run-w2-rm01f-{n}", plan_id, "W2", NOW
        )
        return plan_id

    def _legacyify(self, plan_id):
        # Simulate a migrated pre-RM01-F row: plans are immutable in
        # product paths, so tamper via a raw connection (same pattern
        # as tampered-authority tests).
        import sqlite3

        raw = sqlite3.connect(self.db)
        raw.execute("DROP TRIGGER IF EXISTS plans_no_update")
        raw.execute(
            "UPDATE plans SET allowance_policy_json=NULL, "
            "allowance_policy_digest=NULL, allowance_exempt=0 WHERE plan_id=?",
            (plan_id,),
        )
        raw.commit()
        raw.close()

    def _admit_payload(self, plan_id, **extra):
        payload = {
            "request_id": "R1",
            "plan_id": plan_id,
            "work_id": "W2",
            "product_id": "factorist",
            "allocist_input": copy.deepcopy(FIXTURE),
            "required_account": "acct",
        }
        payload.update(extra)
        return payload

    def _reservation_count(self):
        return self.store._conn.execute(
            "SELECT COUNT(*) FROM allowance_reservations"
        ).fetchone()[0]

    def test_create_plan_requires_explicit_authorization(self):
        with self.assertRaises(InvalidPayload):
            self.approvals.create_plan(
                self.actor("os:carol"), "cmd-plan-rm01f-omit", self._semantic(), NOW
            )
        with self.assertRaises(InvalidPayload):
            self.approvals.create_plan(
                self.actor("os:carol"), "cmd-plan-rm01f-false",
                self._semantic(allowance_exempt=False), NOW,
            )
        with self.assertRaises(InvalidPayload):
            self.approvals.create_plan(
                self.actor("os:carol"), "cmd-plan-rm01f-both",
                self._semantic(allowance_exempt=True, allowance_policy={"mode": "windowed"}),
                NOW,
            )

    def test_store_create_plan_partial_terms_denied(self):
        from factorist.approvals import compute_plan_digests

        digests = compute_plan_digests(self._semantic(allowance_exempt=True))
        payload = {
            "request_id": "R1",
            "product_id": "factorist",
            "mode": "supervised",
            "requirements_digest": digests["requirements_digest"],
            "criteria_digest": digests["criteria_digest"],
            "target_digest": digests["target_digest"],
            "budget_digest": digests["budget_digest"],
            "plan_digest": digests["plan_digest"],
            "work_items": [{"work_id": "W1", "title": "Direct", "depends_on": []}],
        }
        with self.assertRaises(InvalidPayload):
            self.store.create_plan(self.actor("os:carol"), "cmd-direct-rm01f", payload, NOW)
        # Partial/conflicting terms also fail closed at the store boundary.
        import json as _json

        partials = [
            {"allowance_policy_json": _json.dumps({"mode": "windowed"})},
            {"allowance_policy_digest": "a" * 64},
            {
                "allowance_policy_json": _json.dumps({"mode": "windowed"}),
                "allowance_policy_digest": "a" * 64,
                "allowance_exempt": 1,
            },
            {"allowance_exempt": 2},
            {"allowance_exempt": "yes"},
        ]
        for i, extra in enumerate(partials):
            with self.subTest(partial=i):
                with self.assertRaises(InvalidPayload):
                    self.store.create_plan(
                        self.actor("os:carol"), f"cmd-direct-rm01f-partial-{i}",
                        {**payload, **extra}, NOW,
                    )

    def test_amend_omit_on_legacy_base_denied(self):
        plan_id = self._amend_and_approve(allowance_exempt=True)
        self._legacyify(plan_id)
        with self.assertRaises(InvalidPayload):
            self.approvals.amend_plan(
                self.actor("os:carol"), "cmd-amend-rm01f-omit-legacy",
                {"plan_id": plan_id, **self._semantic()}, NOW,
            )

    def test_legacy_admission_denied_even_with_payload_policy(self):
        plan_id = self._amend_and_approve(allowance_exempt=True)
        self._legacyify(plan_id)
        # Historical row remains readable.
        shown = self.approvals.get_plan(self.actor("os:olga"), plan_id, NOW)
        self.assertIsNone(shown["allowance_policy"])
        self.assertFalse(shown["allowance_exempt"])
        before_allocist = self.admission.allocist.calls
        before_reservations = self._reservation_count()
        # Caller-supplied policy/evidence/operation cannot substitute.
        from factorist.approvals import compute_plan_digests

        budget_digest = compute_plan_digests(
            self._semantic(allowance_exempt=True)
        )["budget_digest"]
        policy = {
            "mode": "windowed",
            "allowance_key": "allowance:synthetic-shared-001",
            "sharing": "shared",
            "scope_id": "scope:factorist",
            "unit": "request",
            "denominator": 100,
            "currency": "USD",
            "window": {
                "kind": "fixed",
                "start": "2025-01-01T00:00:00Z",
                "end": "2030-01-01T00:00:00Z",
            },
            "enforcement": "provider_enforced",
            "evidence_source": "provider_entitlement",
            "fallback_unbounded": False,
            "budget_revision_digest": budget_digest,
        }
        evidence = {
            "status": "measured", "value": 0, "unit": "request",
            "coverage": "whole_attempt", "source_kind": "provider_entitlement",
            "observed_at": "2025-12-31T00:00:00Z", "expires_at": "2027-01-01T00:00:00Z",
            "other_consumption": 0,
        }
        operation = {"operation_id": "op-rm01f-legacy", "max_bound": 10, "request_bound": 1}
        with self.assertRaises(AdmissionDenied) as ctx:
            self.admission.admit(
                self.actor("os:olga"), "cmd-admit-rm01f-legacy",
                self._admit_payload(
                    plan_id, allowance_policy=policy,
                    allowance_evidence=evidence, allowance_operation=operation,
                ),
                NOW,
            )
        self.assertEqual(ctx.exception.fields["reason"], "allowance_authorization_missing")
        self.assertEqual(self.admission.allocist.calls, before_allocist)
        self.assertEqual(self._reservation_count(), before_reservations)
        slot = self.store._conn.execute(
            "SELECT admission_id FROM slot_state WHERE id=1"
        ).fetchone()
        self.assertIsNone(slot["admission_id"])

    def test_prepared_legacy_admission_dispatch_denied_after_restart(self):
        plan_id = self._amend_and_approve(allowance_exempt=True)
        admitted = self.admission.admit(
            self.actor("os:olga"), "cmd-admit-rm01f-prepared",
            self._admit_payload(plan_id), NOW,
        )
        self.assertTrue(admitted["admitted"], admitted)
        self._legacyify(plan_id)
        # Restart: reopen the store on the same DB file.
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        gate = reopened.allowance_dispatch_gate(
            self.actor("os:olga"), admitted["admission_id"], now=NOW
        )
        self.assertEqual(gate["outcome"], "deny")
        self.assertEqual(gate["reason"], "allowance_authorization_missing")
        before_calls = self.fake.calls
        outcome = self.execution.execute(
            self.actor("os:olga"), "cmd-exec-rm01f-legacy",
            {
                "admission_id": admitted["admission_id"],
                "plan_id": plan_id,
                "work_id": "W2",
                "product_id": "factorist",
                "selector": "demo/m",
                "expected_base_commit": self.base_commit,
                "target": {
                    "repo": "factorist",
                    "base_commit": self.base_commit,
                    "allowed_paths": ["scripts/validate_manifest.py"],
                },
                "allowed_paths": ["scripts/validate_manifest.py"],
                "freshness_evidence": {
                    "evaluated_at": FIXTURE["evaluated_at"],
                    "availability": FIXTURE["state"]["resources"]["A"]["availability"],
                    "discovery": FIXTURE["state"]["resources"]["A"]["discovery"],
                },
            },
            NOW,
        )
        # P12-RM01-F B1: held no-launch attempt (reconcilable), no send.
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("allowance_authorization_missing", outcome["hold_reasons"])
        self.assertEqual(outcome["launches"], 0)
        self.assertEqual(outcome["internal_calls"], 0)
        self.assertEqual(self.fake.calls, before_calls)
        # Verified never-started reconciliation frees the slot exactly once.
        draft = self.execution.inspect_attempt_draft(
            self.actor("os:olga"), outcome["attempt_id"], NOW
        )
        self.execution.request_stop(
            self.actor("os:olga"), "cmd-stop-rm01f", outcome["attempt_id"], NOW
        )
        self.execution.confirm_containment(
            self.actor("os:olga"), "cmd-contain-rm01f", outcome["attempt_id"], True, NOW
        )
        self.execution.record_inspection(
            self.actor("os:olga"), "cmd-inspect-rm01f", outcome["attempt_id"],
            {**draft["inspection"], "launches": 0, "external_effects_checked": True},
            NOW,
        )
        reconciled = self.execution.reconcile(
            self.actor("os:olga"), "cmd-reconcile-rm01f",
            outcome["attempt_id"], "never_started", NOW,
        )
        self.assertEqual(reconciled["disposition"], "never_started")
        slot = self.store._conn.execute(
            "SELECT admission_id FROM slot_state WHERE id=1"
        ).fetchone()
        self.assertIsNone(slot["admission_id"])

    def test_valid_reapproval_restores_admission(self):
        plan_id = self._amend_and_approve(allowance_exempt=True)
        self._legacyify(plan_id)
        with self.assertRaises(AdmissionDenied):
            self.admission.admit(
                self.actor("os:olga"), "cmd-admit-rm01f-before-reapprove",
                self._admit_payload(plan_id), NOW,
            )
        # Fresh authorized revision explicitly exempting allowance.
        new_plan_id = self._amend_and_approve(allowance_exempt=True)
        admitted = self.admission.admit(
            self.actor("os:olga"), "cmd-admit-rm01f-reapproved",
            self._admit_payload(new_plan_id), NOW,
        )
        self.assertTrue(admitted["admitted"], admitted)
