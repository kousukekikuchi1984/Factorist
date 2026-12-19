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
