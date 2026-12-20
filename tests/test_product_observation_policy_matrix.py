"""P12-AC07: observation policy across plan and execution stages.

Table-driven offline regressions. Synthetic evidence only.
"""

import copy
import hashlib
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.identity import evaluate_identity, required_observations, unsupported_required_observations
from factorist.store import AdmissionDenied, ChangedPayload, InvalidPayload, PrerequisiteMissing, RequestStore
from test_product_verification import FIXTURE, NOW, patched_validator
from test_product_route_authority import RouteAuthorityTest


# Binding cases: (name, authority_or_None, creation_expected, execution_expected)
BINDING_MATRIX = [
    ("missing", None, "ok", "selector_only"),
    ("empty_bindings", {"approved_account": "acct", "permitted_bindings": []}, "invalid", "unreachable"),
    ("partial_provider_only", {"approved_account": "acct", "permitted_bindings": [{"provider": "vendor"}]}, "ok", "held_unsupported"),
    ("complete_binding", {"approved_account": "acct", "permitted_bindings": [{"resource": "A", "agent": "agent1", "provider": "vendor", "model": "m", "selector": "demo/m", "profile": "isolated", "adapter_version": "2.13.0"}]}, "ok", "held_unsupported"),
]


class ObservationPolicyMatrixTest(RouteAuthorityTest):
    def _semantic_for(self, authority):
        semantic = {
            "request_id": "R1", "product_id": "factorist", "mode": "supervised",
            "requirements": ["Compact display"],
            "specification_refs": [{"source_id": "manifest-rule", "revision": 1, "digest": hashlib.sha256(b"rule").hexdigest()}],
            "criteria": ["summary stable"],
            "target": {"repo": "factorist", "base_commit": self.base_commit, "allowed_paths": ["scripts/validate_manifest.py"]},
            "budget": {"cap": "25", "currency": "USD"},
            "work_items": [{"work_id": "W1", "title": "Implement", "depends_on": []}, {"work_id": "W2", "title": "Follow-up", "depends_on": ["W1"]}],
        }
        if authority is not None:
            semantic["route_authority"] = authority
        return semantic

    def _amend(self, authority, command_id):
        return self.approvals.amend_plan(self.actor("os:carol"), command_id, {"plan_id": self.plan_id, **self._semantic_for(authority)}, NOW)

    def _approve_for_execution(self, plan_id, suffix):
        self.plan_id = plan_id
        self.approvals.approve_requirement(self.actor("os:paula"), f"cmd-ac07-req-{suffix}", plan_id, NOW)
        self.approvals.approve_plan(self.actor("os:leo"), f"cmd-ac07-plan-{suffix}", plan_id, NOW)
        self.approvals.approve_run(self.actor("os:olga"), f"cmd-ac07-run1-{suffix}", plan_id, "W1", NOW)
        self.approvals.record_work_pass(self.actor("os:olga"), f"cmd-ac07-pass1-{suffix}", plan_id, "W1", NOW)
        self.approvals.approve_run(self.actor("os:olga"), f"cmd-ac07-run2-{suffix}", plan_id, "W2", NOW)

    def _execute_w2(self, plan_id, suffix):
        admitted = self.admission.admit(self.actor("os:olga"), f"cmd-ac07-admit-{suffix}", {
            "request_id": "R1", "plan_id": plan_id, "work_id": "W2", "product_id": "factorist",
            "required_account": "acct", "allocist_input": copy.deepcopy(FIXTURE),
        }, NOW)
        self.assertTrue(admitted["admitted"], admitted)
        before = self.fake.calls
        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        outcome = self.execution.execute(self.actor("os:olga"), f"cmd-ac07-exec-{suffix}", {
            "admission_id": admitted["admission_id"], "plan_id": plan_id, "work_id": "W2", "product_id": "factorist",
            "selector": "demo/m", "expected_base_commit": self.base_commit,
            "target": {"repo": "factorist", "base_commit": self.base_commit, "allowed_paths": ["scripts/validate_manifest.py"]},
            "allowed_paths": ["scripts/validate_manifest.py"],
            "freshness_evidence": {"evaluated_at": FIXTURE["evaluated_at"], "availability": FIXTURE["state"]["resources"]["A"]["availability"], "discovery": FIXTURE["state"]["resources"]["A"]["discovery"]},
        }, NOW)
        return outcome, before

    def _run_binding_row(self, name, authority, creation_expected, execution_expected):
        if creation_expected == "invalid":
            with self.assertRaises(InvalidPayload):
                self._amend(authority, f"cmd-ac07-{name}-create")
            # unreachable: invalid authority cannot be stored, so replay/execution cells are N/A.
            return

        created = self._amend(authority, f"cmd-ac07-{name}-create")
        plan_id = created["plan_id"]

        # conflicting replay at creation/amendment boundary (same command id, changed payload)
        # must not silently apply changed payload.
        other = {"approved_account": "acct", "permitted_bindings": [{"provider": "other-vendor"}]}
        if authority != other:
            with self.assertRaises(Exception) as ctx:
                self.approvals.amend_plan(self.actor("os:carol"), f"cmd-ac07-{name}-create", {"plan_id": self.plan_id, **self._semantic_for(other)}, NOW)
            self.assertNotEqual(getattr(ctx.exception, 'code', None), None)

        # amendment with new command id (same semantic) accepted deterministically.
        self.plan_id = plan_id
        amended = self._amend(authority, f"cmd-ac07-{name}-amend")
        self.assertTrue(amended["plan_id"])
        self.plan_id = amended["plan_id"]

        self._approve_for_execution(self.plan_id, name)
        # conflicting replay (same command id, different payload) must be denied
        with self.assertRaises(ChangedPayload):
            self.approvals.approve_run(self.actor("os:olga"), f"cmd-ac07-run1-{name}", plan_id, "W2", NOW)

        outcome, before = self._execute_w2(self.plan_id, name)
        if execution_expected == "held_unsupported":
            self.assertEqual(outcome["state"], "held", (name, outcome))
            self.assertIn("identity_proof_unsupported", outcome.get("hold_reasons", []))
            self.assertEqual(outcome.get("launches"), 0)
            self.assertEqual(self.fake.calls, before)
        elif execution_expected == "selector_only":
            # no authority: selector proof still evaluated; no automatic acceptance
            self.assertIn(outcome["state"], ("completed", "held", "failed"), (name, outcome))
            self.assertNotEqual(outcome.get("verdict"), "identity_confirmed_by_receipt_only")
        else:
            self.fail(execution_expected)

    def test_binding_matrix_missing(self):
        self._run_binding_row(*BINDING_MATRIX[0])

    def test_binding_matrix_empty_bindings(self):
        self._run_binding_row(*BINDING_MATRIX[1])

    def test_binding_matrix_partial(self):
        self._run_binding_row(*BINDING_MATRIX[2])

    def test_binding_matrix_complete(self):
        self._run_binding_row(*BINDING_MATRIX[3])


class ObservationEvaluationMatrixTest(unittest.TestCase):
    """Evaluator-level table: unavailable/supported/missing/mismatch/namespace cases."""

    def test_evaluator_cases(self):
        selector = "demo/m"
        report = {
            "status": "completed",
            "model_selection": {
                "requested": "demo/m",
                "selected_before": "demo/m",
                "selected_after": "demo/m",
                "compliance": "compliant",
                "first_effective_mismatch": False,
            },
        }
        policy_provider = {"permitted_bindings": [{"provider": "vendor"}]}
        cases = [
            ("supported_synthetic_confirmed", {**report, "provider_observation": {"value": "vendor", "namespace": "provider"}}, policy_provider, {"provider_observation": True}, "identity_confirmed", [], []),
            ("unavailable_pinned_adapter", dict(report), policy_provider, {"provider_observation": False, "account_observation": False}, "insufficient_evidence", [], ["provider_observation_unsupported_by_adapter"]),
            ("missing_required_supported_adapter", dict(report), policy_provider, {"provider_observation": True}, "insufficient_evidence", [], ["provider_observation_missing"]),
            ("incompatible_namespace", {**report, "provider_observation": {"value": "vendor", "namespace": "selector"}}, policy_provider, {"provider_observation": True}, "insufficient_evidence", [], ["incompatible_namespace"]),
            ("confirmed_substitution_provider_mismatch", {**report, "provider_observation": {"value": "other", "namespace": "provider"}}, policy_provider, {"provider_observation": True}, "identity_violation", ["provider_mismatch"], []),
            ("attempted_override_ignored", dict(report), {**policy_provider, "required_observations": []}, {"provider_observation": False}, "insufficient_evidence", [], ["provider_observation_unsupported_by_adapter"]),
        ]
        for name, rpt, policy, caps, expected_verdict, expect_violations, expect_missing in cases:
            with self.subTest(name=name):
                verdict, violations, missing = evaluate_identity(
                    {"selector": selector, "provider": "vendor", "account": "acct"},
                    rpt, "completed", route_policy=policy, adapter_capabilities=caps,
                )
                self.assertEqual(verdict, expected_verdict)
                for v in expect_violations:
                    self.assertIn(v, violations)
                for m in expect_missing:
                    self.assertIn(m, missing)

    def test_original_outcome_and_provenance_preserved_on_hold(self):
        # execution identity hold preserves original receipt/report provenance fields.
        # (covered end-to-end in IdentityPolicyPrelaunchTest; this asserts evaluator
        # does not turn missing proof into confirmation.)
        verdict, violations, missing = evaluate_identity(
            {"selector": "demo/m", "provider": "vendor", "account": "acct"},
            {"status": "completed", "model_selection": {"requested": "demo/m", "selected_before": "demo/m", "selected_after": "demo/m", "compliance": "compliant", "first_effective_mismatch": False}},
            "completed",
            route_policy={"permitted_bindings": [{"provider": "vendor"}]},
            adapter_capabilities={"provider_observation": False},
        )
        self.assertEqual(verdict, "insufficient_evidence")
        self.assertEqual(violations, [])
        self.assertIn("provider_observation_unsupported_by_adapter", missing)


class ObservationPolicyExecutionHoldTest(RouteAuthorityTest):
    def test_no_unauthorized_launch_no_auto_accept_retry_durable_hold(self):
        authority = self._authority()
        self._amend_and_approve(authority)
        admitted = self._admit("cmd-ac07-admit-hold", omit_account=True)
        self.assertTrue(admitted["admitted"], admitted)
        before = self.fake.calls
        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        outcome = self.execution.execute(self.actor("os:olga"), "cmd-ac07-exec-hold", {
            "admission_id": admitted["admission_id"], "plan_id": self.plan_id, "work_id": "W2", "product_id": "factorist",
            "selector": "demo/m", "expected_base_commit": self.base_commit,
            "target": {"repo": "factorist", "base_commit": self.base_commit, "allowed_paths": ["scripts/validate_manifest.py"]},
            "allowed_paths": ["scripts/validate_manifest.py"],
            "freshness_evidence": {"evaluated_at": FIXTURE["evaluated_at"], "availability": FIXTURE["state"]["resources"]["A"]["availability"], "discovery": FIXTURE["state"]["resources"]["A"]["discovery"]},
        }, NOW)
        self.assertEqual(outcome["state"], "held")
        self.assertIn("identity_proof_unsupported", outcome["hold_reasons"])
        self.assertEqual(outcome.get("launches"), 0)
        self.assertEqual(self.fake.calls, before)
        # no automatic acceptance/retry
        attempt = self.store.find_attempt_by_work(self.plan_id, "W2")
        self.assertEqual(attempt["state"], "held")
        # durable after restart
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        attempt2 = reopened.find_attempt_by_work(self.plan_id, "W2")
        self.assertEqual(attempt2["state"], "held")
