"""P12-AC07: observation policy across plan and execution stages.

Table-driven offline regressions. Synthetic evidence only.

Stages exercised per binding row:
- creation: ``create_plan`` on a fresh request (see
  ``test_creation_stage_authority_cells``);
- amendment: ``amend_plan`` on the fixture plan, including the
  documented omitted-authority inheritance on amend;
- replay: identical replay and conflicting replay
  (``ChangedPayload``) at amendment and approval boundaries;
- execution: pre-launch ``identity_proof_unsupported`` hold, or
  selector-only completion when the inherited authority does not
  constrain ``provider``.

A genuinely missing route authority (new plan created without
one) is denied at admission with ``route_authority_missing``;
execution is unreachable for that cell.
"""

import copy
import hashlib
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.execution import ExecutionService
from factorist.identity import evaluate_identity
from factorist.store import AdmissionDenied, ChangedPayload, InvalidPayload, RequestStore
from test_product_verification import FIXTURE, NOW, patched_validator
from test_product_route_authority import RouteAuthorityTest


# Fixture authority created in VerificationTestCase.prepare: no
# provider constraint, so provider observation is not required.
INHERITED_AUTHORITY = {
    "approved_account": "acct",
    "permitted_bindings": [{"resource": "A", "selector": "demo/m"}],
}

# Amendment-stage rows: (name, authority_or_None, stage_expected, execution_expected)
BINDING_MATRIX = [
    ("omitted_inherits", None, "inherit", "completed_inherited"),
    ("empty_bindings", {"approved_account": "acct", "permitted_bindings": []}, "invalid", "unreachable"),
    ("partial_provider_only", {"approved_account": "acct", "permitted_bindings": [{"provider": "vendor"}]}, "ok", "held_unsupported"),
    ("complete_binding", {"approved_account": "acct", "permitted_bindings": [{"resource": "A", "agent": "agent1", "provider": "vendor", "model": "m", "selector": "demo/m", "profile": "isolated", "adapter_version": "2.13.0"}]}, "ok", "held_unsupported"),
]


class ObservationPolicyMatrixTest(RouteAuthorityTest):
    def _semantic_for(self, authority, request_id="R1"):
        semantic = {
            "request_id": request_id, "product_id": "factorist", "mode": "supervised",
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

    def _stored_authority(self, plan_id):
        return self.store.get_plan(self.actor("os:olga"), plan_id, NOW)["route_authority"]

    def _run_binding_row(self, name, authority, stage_expected, execution_expected):
        if stage_expected == "invalid":
            with self.assertRaises(InvalidPayload):
                self._amend(authority, f"cmd-ac07-{name}-amend")
            # unreachable: invalid authority cannot be stored, so
            # replay/execution cells are N/A for this row.
            return

        created = self._amend(authority, f"cmd-ac07-{name}-amend")
        plan_id = created["plan_id"]

        expected_stored = INHERITED_AUTHORITY if authority is None else authority
        self.assertEqual(self._stored_authority(plan_id), expected_stored)

        # Conflicting replay at amendment boundary (same command id,
        # changed payload) must be denied, never silently applied.
        other = {"approved_account": "acct", "permitted_bindings": [{"provider": "other-vendor"}]}
        if authority != other:
            with self.assertRaises(ChangedPayload):
                self.approvals.amend_plan(
                    self.actor("os:carol"), f"cmd-ac07-{name}-amend",
                    {"plan_id": self.plan_id, **self._semantic_for(other)}, NOW,
                )

        # Amendment with new command id (same semantic) accepted.
        self.plan_id = plan_id
        amended = self._amend(authority, f"cmd-ac07-{name}-amend2")
        self.assertTrue(amended["plan_id"])
        self.plan_id = amended["plan_id"]
        self.assertEqual(self._stored_authority(self.plan_id), expected_stored)

        self._approve_for_execution(self.plan_id, name)
        # Conflicting replay of an approval command must be denied.
        with self.assertRaises(ChangedPayload):
            self.approvals.approve_run(self.actor("os:olga"), f"cmd-ac07-run1-{name}", self.plan_id, "W2", NOW)

        outcome, before = self._execute_w2(self.plan_id, name)
        if execution_expected == "held_unsupported":
            self.assertEqual(outcome["state"], "held", (name, outcome))
            self.assertEqual(outcome["hold_reasons"], ["identity_proof_unsupported", "unsupported_provider_observation"])
            self.assertEqual(outcome["launches"], 0)
            self.assertEqual(outcome["internal_calls"], 0)
            self.assertEqual(outcome["internal_sends"], 0)
            self.assertEqual(self.fake.calls, before)
            attempt = self.store.find_attempt_by_work(self.plan_id, "W2")
            self.assertEqual(attempt["state"], "held")
            self.assertEqual(attempt["launch_state"], "none")
            self.assertEqual(attempt["invocation_state"], "none")
            self.assertIsNone(attempt["receipt_status"])
        elif execution_expected == "completed_inherited":
            # Inherited fixture authority constrains resource/selector
            # only: provider observation not required, pinned report
            # proves selector identity, execution completes once.
            self.assertEqual(outcome["state"], "completed", (name, outcome))
            self.assertEqual(outcome["launches"], 1)
            self.assertEqual(self.fake.calls, before + 1)
            self.assertEqual(outcome["receipt_status"], "completed")
            self.assertEqual(outcome["identity_evidence"], "present")
            attempt = self.store.find_attempt_by_work(self.plan_id, "W2")
            self.assertEqual(attempt["state"], "completed")
            self.assertEqual(attempt["receipt_status"], "completed")
            self.assertEqual(attempt["identity_evidence"], "present")
        else:
            self.fail(execution_expected)

    def test_binding_matrix_omitted_inherits(self):
        self._run_binding_row(*BINDING_MATRIX[0])

    def test_binding_matrix_empty_bindings(self):
        self._run_binding_row(*BINDING_MATRIX[1])

    def test_binding_matrix_partial(self):
        self._run_binding_row(*BINDING_MATRIX[2])

    def test_binding_matrix_complete(self):
        self._run_binding_row(*BINDING_MATRIX[3])

    def test_creation_stage_authority_cells(self):
        # Creation stage (create_plan on a fresh request) is the
        # earliest reachable boundary for these invalid states.
        cases = [
            ("missing", None, "ok"),
            ("empty_bindings", {"approved_account": "acct", "permitted_bindings": []}, "invalid"),
            ("missing_account", {"permitted_bindings": [{"provider": "vendor"}]}, "invalid"),
            ("empty_binding", {"approved_account": "acct", "permitted_bindings": [{}]}, "invalid"),
            ("unknown_top", {"approved_account": "acct", "permitted_bindings": [{"provider": "vendor"}], "required_observations": []}, "invalid"),
            ("unknown_binding_field", {"approved_account": "acct", "permitted_bindings": [{"provider": "vendor", "surprise": "x"}]}, "invalid"),
            ("nonstring_binding", {"approved_account": "acct", "permitted_bindings": [{"provider": 123}]}, "invalid"),
            ("partial", {"approved_account": "acct", "permitted_bindings": [{"provider": "vendor"}]}, "ok"),
            ("complete", self._authority(), "ok"),
        ]
        for name, authority, expected in cases:
            with self.subTest(case=name, stage="creation"):
                request_id = f"RAC07{name}"
                self.store.create_request(
                    self.actor("os:carol"), f"cmd-ac07-create-req-{name}",
                    {"request_id": request_id, "product_id": "factorist", "title": f"AC07 {name}"}, NOW,
                )
                semantic = self._semantic_for(authority, request_id=request_id)
                semantic["allowance_exempt"] = True
                if expected == "invalid":
                    with self.assertRaises(InvalidPayload):
                        self.approvals.create_plan(self.actor("os:carol"), f"cmd-ac07-create-{name}", semantic, NOW)
                    continue
                created = self.approvals.create_plan(self.actor("os:carol"), f"cmd-ac07-create-{name}", semantic, NOW)
                self.assertEqual(self._stored_authority(created["plan_id"]), authority)
                # Identical replay returns the same plan.
                replayed = self.approvals.create_plan(self.actor("os:carol"), f"cmd-ac07-create-{name}", semantic, NOW)
                self.assertEqual(replayed["plan_id"], created["plan_id"])
                # Conflicting replay (same command id, changed authority) denied.
                other = {"approved_account": "acct", "permitted_bindings": [{"provider": "other-vendor"}]}
                if authority != other:
                    bad = self._semantic_for(other, request_id=request_id)
                    bad["allowance_exempt"] = True
                    with self.assertRaises(ChangedPayload):
                        self.approvals.create_plan(self.actor("os:carol"), f"cmd-ac07-create-{name}", bad, NOW)

    def test_missing_authority_new_plan_denied_at_admission(self):
        # Genuinely missing authority: created without route_authority,
        # approved, then admission denies route_authority_missing.
        # Execution is unreachable for this cell (no admission).
        request_id = "RAC07missingauth"
        self.store.create_request(
            self.actor("os:carol"), "cmd-ac07-missing-req",
            {"request_id": request_id, "product_id": "factorist", "title": "AC07 missing authority"}, NOW,
        )
        semantic = self._semantic_for(None, request_id=request_id)
        semantic["allowance_exempt"] = True
        created = self.approvals.create_plan(self.actor("os:carol"), "cmd-ac07-missing-create", semantic, NOW)
        plan_id = created["plan_id"]
        self.assertIsNone(self._stored_authority(plan_id))
        self.approvals.approve_requirement(self.actor("os:paula"), "cmd-ac07-missing-reqok", plan_id, NOW)
        self.approvals.approve_plan(self.actor("os:leo"), "cmd-ac07-missing-planok", plan_id, NOW)
        self.approvals.approve_run(self.actor("os:olga"), "cmd-ac07-missing-run1", plan_id, "W1", NOW)
        self.approvals.record_work_pass(self.actor("os:olga"), "cmd-ac07-missing-pass1", plan_id, "W1", NOW)
        self.approvals.approve_run(self.actor("os:olga"), "cmd-ac07-missing-run2", plan_id, "W2", NOW)

        before_calls = self.fake.calls
        before_intents = self.store._conn.execute("SELECT COUNT(*) FROM dispatch_intents").fetchone()[0]
        with self.assertRaises(AdmissionDenied) as ctx:
            self.admission.admit(self.actor("os:olga"), "cmd-ac07-missing-admit", {
                "request_id": request_id, "plan_id": plan_id, "work_id": "W2", "product_id": "factorist",
                "required_account": "acct", "allocist_input": copy.deepcopy(FIXTURE),
            }, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "route_authority_missing")
        self.assertEqual(self.fake.calls, before_calls)
        self.assertEqual(self.store._conn.execute("SELECT COUNT(*) FROM dispatch_intents").fetchone()[0], before_intents)
        self.assertIsNone(self.store.find_attempt_by_work(plan_id, "W2"))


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
            ("unavailable_pinned_adapter", dict(report), policy_provider, None, "insufficient_evidence", [], ["provider_observation_unsupported_by_adapter"]),
            ("missing_required_supported_adapter", dict(report), policy_provider, {"provider_observation": True}, "insufficient_evidence", [], ["provider_observation_missing"]),
            ("incompatible_namespace", {**report, "provider_observation": {"value": "vendor", "namespace": "selector"}}, policy_provider, {"provider_observation": True}, "insufficient_evidence", [], ["incompatible_namespace"]),
            ("confirmed_substitution_provider_mismatch", {**report, "provider_observation": {"value": "other", "namespace": "provider"}}, policy_provider, {"provider_observation": True}, "identity_violation", ["provider_mismatch"], []),
            ("attempted_override_ignored", dict(report), {**policy_provider, "required_observations": []}, {"provider_observation": False}, "insufficient_evidence", [], ["provider_observation_unsupported_by_adapter"]),
        ]
        for name, rpt, policy, caps, expected_verdict, expect_violations, expect_missing in cases:
            with self.subTest(name=name):
                original = copy.deepcopy(rpt)
                verdict, violations, missing = evaluate_identity(
                    {"selector": selector, "provider": "vendor", "account": "acct"},
                    rpt, "completed", route_policy=policy, adapter_capabilities=caps,
                )
                self.assertEqual(verdict, expected_verdict)
                self.assertEqual(violations, expect_violations)
                self.assertEqual(missing, expect_missing)
                # Evaluator never mutates the original report evidence.
                self.assertEqual(rpt, original)


class ObservationPolicyExecutionHoldTest(RouteAuthorityTest):
    def _execute_w2_outcome(self, suffix):
        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        return self.execution.execute(self.actor("os:olga"), f"cmd-ac07-exec-{suffix}", {
            "admission_id": self._admitted["admission_id"], "plan_id": self.plan_id, "work_id": "W2", "product_id": "factorist",
            "selector": "demo/m", "expected_base_commit": self.base_commit,
            "target": {"repo": "factorist", "base_commit": self.base_commit, "allowed_paths": ["scripts/validate_manifest.py"]},
            "allowed_paths": ["scripts/validate_manifest.py"],
            "freshness_evidence": {"evaluated_at": FIXTURE["evaluated_at"], "availability": FIXTURE["state"]["resources"]["A"]["availability"], "discovery": FIXTURE["state"]["resources"]["A"]["discovery"]},
        }, NOW)

    def test_no_unauthorized_launch_no_auto_accept_retry_durable_hold(self):
        authority = self._authority()
        self._amend_and_approve(authority)
        self._admitted = self._admit("cmd-ac07-admit-hold", omit_account=True)
        self.assertTrue(self._admitted["admitted"], self._admitted)
        before = self.fake.calls
        outcome = self._execute_w2_outcome("hold")
        self.assertEqual(outcome["state"], "held")
        self.assertEqual(outcome["hold_reasons"], ["identity_proof_unsupported", "unsupported_provider_observation"])
        self.assertEqual(outcome["launches"], 0)
        self.assertEqual(outcome["internal_calls"], 0)
        self.assertEqual(outcome["internal_sends"], 0)
        self.assertEqual(self.fake.calls, before)
        # Pre-launch provenance: no receipt/report was ever produced.
        self.assertIsNone(outcome["receipt_status"])
        self.assertIsNone(outcome["receipt_digest"])
        self.assertIsNone(outcome["report_ref"])
        self.assertIsNone(outcome["report_digest"])
        self.assertEqual(outcome["identity_evidence"], "missing")
        self.assertEqual(outcome["launch_state"], "none")
        self.assertEqual(outcome["invocation_state"], "none")

        attempt_id = outcome["attempt_id"]
        attempt = self.store.find_attempt_by_work(self.plan_id, "W2")
        self.assertEqual(attempt["state"], "held")
        self.assertEqual(attempt["launch_state"], "none")
        self.assertIsNone(attempt["receipt_digest"])
        self.assertIsNone(attempt["report_ref"])
        self.assertEqual(attempt["internal_calls"], 0)
        self.assertEqual(attempt["internal_sends"], 0)

        # Durable across a restarted service: still held, reconcilable
        # only via explicit never-started inspection, no relaunch and
        # no automatic acceptance/retry.
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        restarted = ExecutionService(
            reopened, self.fake, self.target, self.adapter_path,
            Path(self.tmp.name) / "workspaces-ac07-restart",
            max_snapshot_age_seconds=3600, synthetic_clock=True,
        )
        self.assertEqual(reopened.find_attempt_by_work(self.plan_id, "W2")["state"], "held")
        draft = restarted.inspect_attempt_draft(self.actor("os:olga"), attempt_id, NOW)
        restarted.request_stop(self.actor("os:olga"), "cmd-ac07-stop-hold", attempt_id, NOW)
        restarted.confirm_containment(self.actor("os:olga"), "cmd-ac07-contain-hold", attempt_id, True, NOW)
        restarted.record_inspection(
            self.actor("os:olga"), "cmd-ac07-inspect-hold", attempt_id,
            {**draft["inspection"], "launches": 0, "external_effects_checked": True}, NOW,
        )
        reconciled = restarted.reconcile(self.actor("os:olga"), "cmd-ac07-reconcile-hold", attempt_id, "never_started", NOW)
        self.assertEqual(reconciled["disposition"], "never_started")
        self.assertEqual(self.fake.calls, before)

    def test_post_execution_identity_hold_preserves_provenance(self):
        # Selector-only authority (no provider constraint): execution
        # launches, report is present but insufficient, attempt holds
        # while original receipt/report provenance is preserved.
        self._amend_and_approve(INHERITED_AUTHORITY)
        self._admitted = self._admit("cmd-ac07-admit-prov")
        self.assertTrue(self._admitted["admitted"], self._admitted)
        report = {"exit_code": 0}
        self.fake.report = copy.deepcopy(report)
        before = self.fake.calls
        outcome = self._execute_w2_outcome("prov")
        self.assertEqual(outcome["state"], "held")
        self.assertEqual(
            outcome["hold_reasons"],
            ["missing_identity_evidence", "requested_missing", "selected_before_missing", "selected_after_missing"],
        )
        self.assertEqual(outcome["launches"], 1)
        self.assertEqual(self.fake.calls, before + 1)
        # Original outcome/provenance preserved on the held attempt.
        self.assertEqual(outcome["receipt_status"], "completed")
        self.assertEqual(outcome["identity_evidence"], "present")
        self.assertIsNotNone(outcome["receipt_digest"])
        self.assertEqual(len(outcome["receipt_digest"]), 64)
        self.assertTrue(outcome["report_ref"].endswith("report.json"))
        self.assertEqual(len(outcome["report_digest"]), 64)
        self.assertEqual(outcome["launch_state"], "confirmed")
        self.assertEqual(outcome["invocation_state"], "confirmed")
        # Report evidence itself was not mutated by evaluation/hold.
        self.assertEqual(self.fake.report, report)
        attempt = self.store.find_attempt_by_work(self.plan_id, "W2")
        self.assertEqual(attempt["state"], "held")
        self.assertEqual(attempt["receipt_status"], "completed")
        self.assertEqual(attempt["receipt_digest"], outcome["receipt_digest"])
        self.assertEqual(attempt["report_ref"], outcome["report_ref"])
        self.assertEqual(attempt["report_digest"], outcome["report_digest"])
        self.assertEqual(attempt["identity_evidence"], "present")
