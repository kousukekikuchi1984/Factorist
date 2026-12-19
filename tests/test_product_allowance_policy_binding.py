"""P12-RM01: allowance policy bound to the approved plan revision.

Offline product tests over synthetic principals only. The
canonical policy (windows, sharing, thresholds, units,
evidence source, enforcement, fallback, monetary currency)
is persisted on the plan revision at approval time; admission
must use the stored terms, reject edits under the same budget
digest, reject omitted evidence, reject unbounded fallback
and self-asserted evidence provenance, and admit only after a
genuinely reapproved revision changes the limit.
"""

import copy
import hashlib
import json
import sqlite3
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.approvals import ApprovalService, compute_plan_digests  # noqa: E402
from factorist.store import AdmissionDenied, ChangedPayload, InvalidPayload  # noqa: E402
from test_product_verification import FIXTURE, NOW, VerificationTestCase, patched_validator  # noqa: E402


class AllowancePolicyBindingTest(VerificationTestCase):
    def setUp(self):
        super().setUp()
        self._rev_counter = 0
        # Free the single admission slot held by the harness W1
        # admission: execute it once and reconcile the outcome.
        first = self.execute({"scripts/validate_manifest.py": patched_validator()})
        self.assertEqual(first["state"], "completed", first)
        self.execution.reconcile(
            self.actor("os:olga"), "cmd-reconcile-w1-prelude-rm01",
            first["attempt_id"], "accept_outcome", NOW,
        )

    def _semantic(self, allowance_policy=None, allowance_exempt=False):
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
        if allowance_policy is not None:
            semantic["allowance_policy"] = allowance_policy
        if allowance_exempt:
            semantic["allowance_exempt"] = True
        return semantic

    def _policy(self, denominator):
        # Budget digest is a pure function of the semantic budget,
        # so the policy can be bound before the revision exists.
        budget_digest = compute_plan_digests(self._semantic())["budget_digest"]
        return {
            "mode": "windowed",
            "allowance_key": "allowance:synthetic-shared-001",
            "sharing": "shared",
            "scope_id": "scope:factorist",
            "unit": "request",
            "denominator": denominator,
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

    def _evidence(self, **overrides):
        evidence = {
            "status": "measured",
            "value": 0,
            "unit": "request",
            "coverage": "whole_attempt",
            "source_kind": "provider_entitlement",
            "observed_at": "2025-12-31T00:00:00Z",
            "expires_at": "2027-01-01T00:00:00Z",
            "other_consumption": 0,
        }
        evidence.update(overrides)
        return evidence

    def _amend_and_approve(self, denominator=None, exempt=False):
        self._rev_counter += 1
        n = self._rev_counter
        semantic = self._semantic(
            allowance_policy=self._policy(denominator) if denominator is not None else None,
            allowance_exempt=exempt,
        )
        amended = self.approvals.amend_plan(
            self.actor("os:carol"), f"cmd-amend-rm01-{n}",
            {"plan_id": self.plan_id, **semantic}, NOW,
        )
        plan_id = amended["plan_id"]
        # Each amendment re-targets self.plan_id for the next amend.
        self.plan_id = plan_id
        self.approvals.approve_requirement(
            self.actor("os:paula"), f"cmd-req-rm01-{n}", plan_id, NOW
        )
        self.approvals.approve_plan(
            self.actor("os:leo"), f"cmd-planok-rm01-{n}", plan_id, NOW
        )
        self.approvals.approve_run(
            self.actor("os:olga"), f"cmd-run-w1-rm01-{n}", plan_id, "W1", NOW
        )
        self.approvals.record_work_pass(
            self.actor("os:olga"), f"cmd-pass-w1-rm01-{n}", plan_id, "W1", NOW
        )
        self.approvals.approve_run(
            self.actor("os:olga"), f"cmd-run-w2-rm01-{n}", plan_id, "W2", NOW
        )
        return plan_id

    def _admit_w2(self, command_id="cmd-admit-rm01", policy="stored", evidence="good", max_bound=10):
        plan = self.approvals.get_plan(
            self.actor("os:olga"), self.plan_id, NOW
        )
        payload = {
            "request_id": "R1",
            "plan_id": self.plan_id,
            "work_id": "W2",
            "product_id": "factorist",
            "required_account": "acct",
            "allocist_input": copy.deepcopy(FIXTURE),
        }
        if policy == "stored":
            payload["allowance_policy"] = plan["allowance_policy"]
        elif policy not in (None, "omit"):
            payload["allowance_policy"] = policy
        if evidence == "good":
            payload["allowance_evidence"] = self._evidence()
        elif isinstance(evidence, dict):
            payload["allowance_evidence"] = evidence
        payload["allowance_operation"] = {
            "operation_id": "op-rm01-1",
            "max_bound": max_bound,
            "request_bound": 100,
        }
        return self.admission.admit(self.actor("os:olga"), command_id, payload, NOW)

    def _reservation_count(self):
        return self.store._conn.execute(
            "SELECT COUNT(*) FROM allowance_reservations"
        ).fetchone()[0]

    def test_bound10_rejected_under_limit5_then_admitted_after_reapproval(self):
        self._amend_and_approve(denominator=5)
        plan = self.approvals.get_plan(self.actor("os:olga"), self.plan_id, NOW)
        self.assertIsNotNone(plan["allowance_policy"])
        self.assertEqual(plan["allowance_policy"]["denominator"], 5)
        self.assertEqual(len(plan["allowance_policy_digest"]), 64)
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit_w2()
        self.assertEqual(ctx.exception.fields["reason"], "insufficient_capacity")
        self.assertEqual(self._reservation_count(), 0)
        self.assertEqual(self.fake.calls, 1)  # prelude only

        # Genuinely reapproved revision with limit 20 (same budget
        # digest) admits the same bound under the stored policy,
        # even when the payload omits the policy entirely.
        self._amend_and_approve(denominator=20)
        admitted = self._admit_w2(command_id="cmd-admit-rm01-20", policy="omit")
        self.assertTrue(admitted["admitted"], admitted)
        self.assertEqual(self._reservation_count(), 1)

    def test_limit_edit_under_same_budget_digest_rejected(self):
        self._amend_and_approve(denominator=5)
        edited = self._policy(20)  # same budget_revision_digest
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit_w2(policy=edited)
        self.assertEqual(ctx.exception.fields["reason"], "policy_revision_mismatch")
        self.assertEqual(self._reservation_count(), 0)
        self.assertEqual(self.fake.calls, 1)

    def test_omitted_evidence_dispatch_denied(self):
        self._amend_and_approve(denominator=20)
        # Payload omits policy entirely; stored policy makes
        # evidence mandatory, so the dispatch-equivalent is denied.
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit_w2(command_id="cmd-admit-noev", policy="omit", evidence="omit")
        self.assertEqual(ctx.exception.fields["reason"], "allowance_evidence_missing")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit_w2(command_id="cmd-admit-noev2", policy="stored", evidence="omit")
        self.assertEqual(ctx.exception.fields["reason"], "allowance_evidence_missing")
        self.assertEqual(self._reservation_count(), 0)
        self.assertEqual(self.fake.calls, 1)

    def test_self_asserted_provenance_rejected(self):
        self._amend_and_approve(denominator=20)
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit_w2(evidence=self._evidence(source_kind="worker_usage"))
        self.assertEqual(ctx.exception.fields["reason"], "unsupported_source")
        self.assertEqual(self._reservation_count(), 0)

    def test_unbounded_fallback_policy_rejected_at_plan_creation(self):
        policy = self._policy(20)
        policy["fallback_unbounded"] = True
        with self.assertRaises(InvalidPayload):
            self.approvals.amend_plan(
                self.actor("os:carol"), "cmd-amend-fallback",
                {"plan_id": self.plan_id, **self._semantic(allowance_policy=policy)}, NOW,
            )

    def test_exempt_plan_admits_without_policy_and_rejects_payload_policy(self):
        self._amend_and_approve(exempt=True)
        admitted = self.admission.admit(
            self.actor("os:olga"),
            "cmd-admit-exempt",
            {
                "request_id": "R1",
                "plan_id": self.plan_id,
                "work_id": "W2",
                "product_id": "factorist",
                "required_account": "acct",
                "allocist_input": copy.deepcopy(FIXTURE),
            },
            NOW,
        )
        self.assertTrue(admitted["admitted"], admitted)
        with self.assertRaises(AdmissionDenied) as ctx:
            self.admission.admit(
                self.actor("os:olga"),
                "cmd-admit-exempt-conflict",
                {
                    "request_id": "R1",
                    "plan_id": self.plan_id,
                    "work_id": "W1",
                    "product_id": "factorist",
                    "required_account": "acct",
                    "allocist_input": copy.deepcopy(FIXTURE),
                    "allowance_policy": self._policy(20),
                },
                NOW,
            )
        self.assertEqual(ctx.exception.fields["reason"], "allowance_exempt_conflict")

    def test_amend_replay_and_conflicting_replay(self):
        policy = self._policy(20)
        semantic = {"plan_id": self.plan_id, **self._semantic(allowance_policy=policy)}
        first = self.approvals.amend_plan(
            self.actor("os:carol"), "cmd-amend-replay-rm01", semantic, NOW
        )
        replayed = self.approvals.amend_plan(
            self.actor("os:carol"), "cmd-amend-replay-rm01", semantic, NOW
        )
        self.assertTrue(replayed["replayed"])
        self.assertEqual(replayed["plan_id"], first["plan_id"])
        changed = self._semantic(allowance_policy=self._policy(7))
        with self.assertRaises(ChangedPayload):
            self.approvals.amend_plan(
                self.actor("os:carol"), "cmd-amend-replay-rm01",
                {"plan_id": self.plan_id, **changed}, NOW,
            )

    def test_amend_omitting_allowance_inherits_policy_under_same_budget(self):
        first_plan = self._amend_and_approve(denominator=5)
        first = self.approvals.get_plan(self.actor("os:olga"), first_plan, NOW)
        # Amend again without declaring policy or exemption: the
        # stored terms carry over while the budget is unchanged.
        self._rev_counter += 1
        n = self._rev_counter
        amended = self.approvals.amend_plan(
            self.actor("os:carol"), f"cmd-amend-inherit-{n}",
            {"plan_id": first_plan, **self._semantic()}, NOW,
        )
        inherited = self.approvals.get_plan(self.actor("os:olga"), amended["plan_id"], NOW)
        self.assertEqual(
            inherited["allowance_policy_digest"], first["allowance_policy_digest"]
        )
        self.assertEqual(inherited["allowance_policy"]["denominator"], 5)
        # The inherited revision's plan_digest equals the digest
        # approvals computes for the same declared terms (shared
        # plan_digest_material helper pins the coupling).
        declared_semantic = self._semantic(allowance_policy=self._policy(5))
        # P12-RM02-F: base revision carries a trusted route binding;
        # the inherited revision carries it into the digest too.
        declared_semantic["route_authority"] = {
            "approved_account": "acct",
            "permitted_bindings": [{"resource": "A", "selector": "demo/m"}],
        }
        declared = compute_plan_digests({"plan_id": first_plan, **declared_semantic})
        self.assertEqual(inherited["plan_digest"], declared["plan_digest"])

    def test_amend_omitting_allowance_under_changed_budget_rejected(self):
        first_plan = self._amend_and_approve(denominator=5)
        changed = self._semantic()
        changed["budget"] = {"cap": "50", "currency": "USD"}
        with self.assertRaises(InvalidPayload):
            self.approvals.amend_plan(
                self.actor("os:carol"), "cmd-amend-drop-policy",
                {"plan_id": first_plan, **changed}, NOW,
            )

    def test_exempt_plan_rejects_allowance_evidence_payload(self):
        self._amend_and_approve(exempt=True)
        with self.assertRaises(AdmissionDenied) as ctx:
            self.admission.admit(
                self.actor("os:olga"),
                "cmd-admit-exempt-evidence",
                {
                    "request_id": "R1",
                    "plan_id": self.plan_id,
                    "work_id": "W2",
                    "product_id": "factorist",
                    "required_account": "acct",
                    "allocist_input": copy.deepcopy(FIXTURE),
                    "allowance_evidence": self._evidence(),
                },
                NOW,
            )
        self.assertEqual(ctx.exception.fields["reason"], "allowance_exempt_conflict")

    def test_tampered_stored_policy_denied_at_admission(self):
        self._amend_and_approve(denominator=20)
        # Simulate a store row whose contents no longer match its
        # digest (DROP TRIGGER is database-wide; this test's temp
        # DB is discarded afterwards): admission re-normalization
        # must deny cleanly with policy_revision_mismatch, never
        # KeyError.
        raw = sqlite3.connect(self.db)
        raw.execute("DROP TRIGGER plans_no_update")
        row = raw.execute(
            "SELECT allowance_policy_json FROM plans WHERE plan_id = ?",
            (self.plan_id,),
        ).fetchone()
        policy = json.loads(row[0])
        policy["denominator"] = 500
        raw.execute(
            "UPDATE plans SET allowance_policy_json = ? WHERE plan_id = ?",
            (json.dumps(policy, sort_keys=True), self.plan_id),
        )
        raw.commit()
        raw.close()
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit_w2(policy="omit")
        self.assertEqual(ctx.exception.fields["reason"], "policy_revision_mismatch")
        self.assertEqual(self._reservation_count(), 0)

    def test_policy_and_exempt_are_mutually_exclusive_at_plan_creation(self):
        with self.assertRaises(InvalidPayload):
            self.approvals.amend_plan(
                self.actor("os:carol"), "cmd-amend-both",
                {
                    "plan_id": self.plan_id,
                    **self._semantic(
                        allowance_policy=self._policy(20), allowance_exempt=True
                    ),
                },
                NOW,
            )


if __name__ == "__main__":
    unittest.main()
