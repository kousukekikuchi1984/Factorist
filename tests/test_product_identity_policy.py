"""P12-RM07: unsupported identity-proof routes rejected before launch.

Offline, synthetic only. When trusted route policy (route authority)
requires provider/account observations the pinned adapter cannot
produce, execution holds the prepared attempt before sender invocation
with identity_proof_unsupported and zero internal calls.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.store import InvalidPayload, PrerequisiteMissing, RequestStore, validate_route_authority  # noqa: E402
from test_product_verification import FIXTURE, NOW, patched_validator  # noqa: E402
from test_product_route_authority import RouteAuthorityTest  # noqa: E402


class IdentityPolicyPrelaunchTest(RouteAuthorityTest):
    def test_route_authority_execution_rejected_before_sender(self):
        authority = self._authority()
        self._amend_and_approve(authority)
        admitted = self._admit("cmd-rm07-admit", omit_account=True)
        self.assertTrue(admitted["admitted"], admitted)
        before_calls = self.fake.calls
        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        outcome = self.execution.execute(
            self.actor("os:olga"),
            "cmd-rm07-exec",
            {
                "admission_id": admitted["admission_id"],
                "plan_id": self.plan_id,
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
        self.assertEqual(outcome["state"], "held")
        self.assertIn("identity_proof_unsupported", outcome["hold_reasons"])
        # P12-RM02-F narrowing: the full test binding constrains
        # provider but not the account field (approved_account is
        # dispatch-checked separately), so only provider proof is
        # required-but-unsupported here.
        self.assertIn("unsupported_provider_observation", outcome["hold_reasons"])
        self.assertNotIn("unsupported_account_observation", outcome["hold_reasons"])
        self.assertEqual(outcome["launches"], 0)
        self.assertEqual(outcome["internal_calls"], 0)
        self.assertEqual(self.fake.calls, before_calls)
        attempt = self.store.find_attempt_by_work(self.plan_id, "W2")
        self.assertIsNotNone(attempt)
        self.assertEqual(attempt["state"], "held")

    def _held_identity_attempt(self, suffix):
        authority = self._authority()
        self._amend_and_approve(authority)
        admitted = self._admit(f"cmd-rm07f-admit-{suffix}", omit_account=True)
        self.assertTrue(admitted["admitted"], admitted)
        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        outcome = self.execution.execute(
            self.actor("os:olga"), f"cmd-rm07f-exec-{suffix}",
            {
                "admission_id": admitted["admission_id"],
                "plan_id": self.plan_id,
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
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("identity_proof_unsupported", outcome["hold_reasons"])
        return outcome

    def test_required_observations_override_rejected_at_amend(self):
        # P12-RM07-F: unvalidated policy surface is rejected, never
        # honored — including a weakening override.
        bad = {**self._authority(), "required_observations": []}
        with self.assertRaises(InvalidPayload):
            validate_route_authority(bad)
        bad2 = {**self._authority(), "surprise": True}
        with self.assertRaises(InvalidPayload):
            validate_route_authority(bad2)
        with self.assertRaises(InvalidPayload):
            self._amend_and_approve(bad)

    def test_override_ignored_by_evaluator(self):
        # Even if an unvalidated policy dict reaches the evaluator,
        # a weakening required_observations=[] cannot drop the
        # binding-derived provider requirement.
        from factorist.identity import evaluate_identity

        report = {
            "status": "completed",
            "model_selection": {
                "requested": "demo/m", "selected_before": "demo/m",
                "selected_after": "demo/m", "compliance": "compliant",
                "first_effective_mismatch": False,
            },
        }
        verdict, violations, missing = evaluate_identity(
            {"selector": "demo/m", "provider": "vendor", "account": "acct"},
            report, "completed",
            route_policy={
                "permitted_bindings": [{"provider": "vendor"}],
                "required_observations": [],
            },
        )
        self.assertEqual(verdict, "insufficient_evidence")
        self.assertIn("provider_observation_unsupported_by_adapter", missing)

    def test_identity_hold_reconciles_never_started_after_restart(self):
        outcome = self._held_identity_attempt("restart")
        attempt_id = outcome["attempt_id"]
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        from factorist.execution import ExecutionService

        restarted = ExecutionService(
            reopened, self.fake, self.target, self.adapter_path,
            Path(self.tmp.name) / "workspaces-restart-rm07f",
            max_snapshot_age_seconds=3600, synthetic_clock=True,
        )
        draft = restarted.inspect_attempt_draft(self.actor("os:olga"), attempt_id, NOW)
        restarted.request_stop(self.actor("os:olga"), "cmd-stop-rm07f", attempt_id, NOW)
        restarted.confirm_containment(
            self.actor("os:olga"), "cmd-contain-rm07f", attempt_id, True, NOW
        )
        restarted.record_inspection(
            self.actor("os:olga"), "cmd-inspect-rm07f", attempt_id,
            {**draft["inspection"], "launches": 0, "external_effects_checked": True},
            NOW,
        )
        reconciled = restarted.reconcile(
            self.actor("os:olga"), "cmd-reconcile-rm07f", attempt_id, "never_started", NOW
        )
        self.assertEqual(reconciled["disposition"], "never_started")

    def test_contradictory_marker_blocks_identity_hold_reconcile(self):
        outcome = self._held_identity_attempt("marker")
        attempt_id = outcome["attempt_id"]
        self.store.record_sender_invocation(self.actor("os:olga"), attempt_id, 1, NOW)
        draft = self.execution.inspect_attempt_draft(self.actor("os:olga"), attempt_id, NOW)
        self.execution.request_stop(self.actor("os:olga"), "cmd-stop-rm07fm", attempt_id, NOW)
        self.execution.confirm_containment(
            self.actor("os:olga"), "cmd-contain-rm07fm", attempt_id, True, NOW
        )
        with self.assertRaises(PrerequisiteMissing) as ctx:
            self.execution.record_inspection(
                self.actor("os:olga"), "cmd-inspect-rm07fm", attempt_id,
                {**draft["inspection"], "launches": 0, "external_effects_checked": True},
                NOW,
            )
        self.assertEqual(
            ctx.exception.fields.get("missing"), "sender_evidence_contradicts_no_start"
        )
