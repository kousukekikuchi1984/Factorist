"""P12-RM02: account/route authority resolved from the approved plan.

Offline tests over synthetic principals only. When the approved
plan revision carries route authority, admission resolves the
approved account and permitted bindings from that stored
authority exclusively: changing the account consistently in
payload required_account, the resource document, and the
binding still denies (`unapproved_account`), independent
mismatches deny with stable reasons, and denials reserve
nothing and launch nothing.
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

from factorist.store import AdmissionDenied, InvalidPayload  # noqa: E402
from test_product_verification import FIXTURE, NOW, VerificationTestCase, patched_validator  # noqa: E402


class RouteAuthorityTest(VerificationTestCase):
    def setUp(self):
        super().setUp()
        self._rev_counter = 0
        first = self.execute({"scripts/validate_manifest.py": patched_validator()})
        self.assertEqual(first["state"], "completed", first)
        self.execution.reconcile(
            self.actor("os:olga"), "cmd-reconcile-w1-prelude-rm02",
            first["attempt_id"], "accept_outcome", NOW,
        )

    def _semantic(self, route_authority):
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
            "route_authority": route_authority,
        }

    def _authority(self, account="acct", bindings=None):
        return {
            "approved_account": account,
            "permitted_bindings": bindings
            if bindings is not None
            else [
                {
                    "resource": "A",
                    "agent": "agent1",
                    "provider": "vendor",
                    "model": "m",
                    "selector": "demo/m",
                    "profile": "isolated",
                    "adapter_version": "2.13.0",
                }
            ],
        }

    def _amend_and_approve(self, authority):
        self._rev_counter += 1
        n = self._rev_counter
        amended = self.approvals.amend_plan(
            self.actor("os:carol"), f"cmd-amend-rm02-{n}",
            {"plan_id": self.plan_id, **self._semantic(authority)}, NOW,
        )
        plan_id = amended["plan_id"]
        self.plan_id = plan_id
        self.approvals.approve_requirement(
            self.actor("os:paula"), f"cmd-req-rm02-{n}", plan_id, NOW
        )
        self.approvals.approve_plan(
            self.actor("os:leo"), f"cmd-planok-rm02-{n}", plan_id, NOW
        )
        self.approvals.approve_run(
            self.actor("os:olga"), f"cmd-run-w1-rm02-{n}", plan_id, "W1", NOW
        )
        self.approvals.record_work_pass(
            self.actor("os:olga"), f"cmd-pass-w1-rm02-{n}", plan_id, "W1", NOW
        )
        self.approvals.approve_run(
            self.actor("os:olga"), f"cmd-run-w2-rm02-{n}", plan_id, "W2", NOW
        )
        return plan_id

    def _payload(self, account="acct", mutate_input=None, omit_account=False):
        allocist_input = copy.deepcopy(FIXTURE)
        if mutate_input is not None:
            mutate_input(allocist_input)
        payload = {
            "request_id": "R1",
            "plan_id": self.plan_id,
            "work_id": "W2",
            "product_id": "factorist",
            "allocist_input": allocist_input,
        }
        if not omit_account:
            payload["required_account"] = account
        return payload

    def _admit(self, command_id="cmd-admit-rm02", **kwargs):
        outcome = self.admission.admit(
            self.actor("os:olga"), command_id, self._payload(**kwargs), NOW
        )
        return outcome

    def _assert_no_new_admission(self, before_calls, before_intents):
        self.assertEqual(self.fake.calls, before_calls)
        intents = self.store._conn.execute(
            "SELECT COUNT(*) FROM dispatch_intents"
        ).fetchone()[0]
        self.assertEqual(intents, before_intents)

    def _counts(self):
        return self.fake.calls, self.store._conn.execute(
            "SELECT COUNT(*) FROM dispatch_intents"
        ).fetchone()[0]

    def test_positive_control_admits_from_stored_authority(self):
        self._amend_and_approve(self._authority())
        outcome = self._admit(omit_account=True)
        self.assertTrue(outcome["admitted"], outcome)
        admission = self.store.get_admission(
            self.actor("os:olga"), outcome["admission_id"], NOW
        )
        self.assertEqual(admission["resource"], "A")

    def test_consistent_account_change_in_all_inputs_denied(self):
        self._amend_and_approve(self._authority(account="acct"))
        before = self._counts()

        def change_account(doc):
            doc["resources"]["A"]["account"] = "other-acct"

        # Payload says other-acct; stored authority says acct.
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit(account="other-acct", mutate_input=change_account)
        self.assertEqual(ctx.exception.fields["reason"], "unapproved_account")
        self._assert_no_new_admission(*before)

    def test_omitted_required_account_uses_stored_authority(self):
        self._amend_and_approve(self._authority())
        # Legacy plans deny omitted account (approved_account_missing);
        # stored authority plans resolve it from approval instead.
        outcome = self._admit(command_id="cmd-admit-omit-acct", omit_account=True)
        self.assertTrue(outcome["admitted"], outcome)

    def test_binding_not_permitted_denied(self):
        authority = self._authority(
            bindings=[
                {
                    "resource": "A",
                    "agent": "agent1",
                    "provider": "vendor",
                    "model": "other-model",
                    "selector": "demo/m",
                    "profile": "isolated",
                    "adapter_version": "2.13.0",
                }
            ]
        )
        self._amend_and_approve(authority)
        before = self._counts()
        outcome = self._admit()
        self.assertFalse(outcome["admitted"], outcome)
        self.assertEqual(outcome["reason"], "binding_not_permitted")
        self._assert_no_new_admission(*before)

    def test_independent_mismatches_stable_reasons(self):
        self._amend_and_approve(self._authority())
        before = self._counts()
        cases = [
            (
                "cmd-rm02-disc",
                lambda doc: doc["state"]["resources"]["A"]["discovery"]["value"].__setitem__(
                    "profile", "other-profile"
                ),
                "profile_mismatch",
            ),
            (
                "cmd-rm02-adapter",
                lambda doc: doc["state"]["resources"]["A"]["discovery"]["value"].__setitem__(
                    "adapter_version", "9.9.9"
                ),
                "adapter_version_mismatch",
            ),
        ]
        for command_id, mutate, reason in cases:
            with self.subTest(reason=reason):
                outcome = self._admit(command_id=command_id, mutate_input=mutate)
                self.assertFalse(outcome["admitted"], outcome)
                self.assertEqual(outcome["reason"], reason)
        self._assert_no_new_admission(*before)

    def test_tampered_stored_authority_denied(self):
        import sqlite3

        self._amend_and_approve(self._authority())
        raw = sqlite3.connect(self.db)
        raw.execute("DROP TRIGGER plans_no_update")
        row = raw.execute(
            "SELECT route_authority_json FROM plans WHERE plan_id = ?",
            (self.plan_id,),
        ).fetchone()
        authority = json.loads(row[0])
        authority["approved_account"] = "other-acct"
        raw.execute(
            "UPDATE plans SET route_authority_json = ? WHERE plan_id = ?",
            (json.dumps(authority, sort_keys=True), self.plan_id),
        )
        raw.commit()
        raw.close()
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit(omit_account=True)
        self.assertEqual(ctx.exception.fields["reason"], "route_authority_mismatch")

    def test_invalid_authority_rejected_at_plan_creation(self):
        with self.assertRaises(InvalidPayload):
            self.approvals.amend_plan(
                self.actor("os:carol"), "cmd-amend-bad-auth",
                {"plan_id": self.plan_id, **self._semantic({"approved_account": "acct"})},
                NOW,
            )
        with self.assertRaises(InvalidPayload):
            self.approvals.amend_plan(
                self.actor("os:carol"), "cmd-amend-bad-auth2",
                {
                    "plan_id": self.plan_id,
                    **self._semantic(
                        {"approved_account": "acct", "permitted_bindings": [{}]}
                    ),
                },
                NOW,
            )

    def test_stored_authority_negative_via_service_allocist_calls(self):
        # CLI admission needs a real Allocist binary + catalog
        # file (adapter_not_configured otherwise), which is the
        # existing P05 runner's territory; here the service path
        # pins the stored-authority resolution and counts the
        # Allocist calls and launches on both outcomes.
        self._amend_and_approve(self._authority())
        before = self._counts()
        # Payload account differing from stored authority denies
        # before routing with AdmissionDenied (no Allocist call).
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit(
                command_id="cmd-admit-svc-rm02",
                account="other-acct",
                mutate_input=lambda doc: doc["resources"]["A"].__setitem__(
                    "account", "other-acct"
                ),
            )
        self.assertEqual(ctx.exception.fields["reason"], "unapproved_account")
        # Denied before routing: no Allocist call, no dispatch
        # intent, and no Delegist launch.
        self.assertEqual(self.admission.allocist.calls, before[0])
        self.assertEqual(self.fake.calls, before[0])
        intents = self.store._conn.execute(
            "SELECT COUNT(*) FROM dispatch_intents"
        ).fetchone()[0]
        self.assertEqual(intents, before[1])


if __name__ == "__main__":
    unittest.main()
