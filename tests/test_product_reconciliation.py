"""P12-R: seven-record billing reconciliation (offline product tests).

Exercises store.record_reconciliation_evidence /
evaluate_reconciliation and ExecutionService.reconcile_billing_evidence
over synthetic evidence bundles. Fictional ids only.
"""

import hashlib
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.store import AdmissionDenied  # noqa: E402
from test_product_verification import NOW, VerificationTestCase, patched_validator  # noqa: E402

WINDOW = {"start": 1767220000, "end": 1767230000}
STARTED = 1767225000
ENDED = 1767225500
REPORTED = 1767225550


class BillingReconciliationTest(VerificationTestCase):
    def _admit_w2_with_reservation(self):
        # Free the single slot: execute + reconcile the harness's
        # rev1 W1 admission before amending the plan.
        first = self.execute({"scripts/validate_manifest.py": patched_validator()})
        self.assertEqual(first["state"], "completed", first)
        self.execution.reconcile(
            self.actor("os:olga"), "cmd-reconcile-w1-prelude",
            first["attempt_id"], "accept_outcome", NOW,
        )
        self._w1_attempt = first
        amended = self.approvals.amend_plan(
            self.actor("os:carol"),
            "cmd-plan-amend-w2-recon",
            {
                "plan_id": self.plan_id,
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
                "allowance_policy": {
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
                        self.actor("os:olga"), self.plan_id, NOW
                    )["budget_digest"],
                },
                "work_items": [
                    {"work_id": "W1", "title": "Implement", "depends_on": []},
                    {"work_id": "W2", "title": "Follow-up", "depends_on": ["W1"]},
                ],
            },
            NOW,
        )
        new_plan_id = amended["plan_id"]
        self.approvals.approve_requirement(
            self.actor("os:paula"), "cmd-req-w2-recon", new_plan_id, NOW
        )
        self.approvals.approve_plan(
            self.actor("os:leo"), "cmd-planok-w2-recon", new_plan_id, NOW
        )
        self.approvals.approve_run(
            self.actor("os:olga"), "cmd-run-w1-rev2-recon", new_plan_id, "W1", NOW
        )
        self.approvals.record_work_pass(
            self.actor("os:olga"), "cmd-pass-w1-recon", new_plan_id, "W1", NOW
        )
        self.approvals.approve_run(
            self.actor("os:olga"), "cmd-run-w2-recon", new_plan_id, "W2", NOW
        )
        policy = {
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
                self.actor("os:olga"), new_plan_id, NOW
            )["budget_digest"],
        }
        evidence = {
            "status": "measured",
            "value": 1,
            "unit": "request",
            "coverage": "whole_attempt",
            "source_kind": "provider_entitlement",
            "observed_at": "2025-12-31T00:00:00Z",
            "expires_at": "2027-01-01T00:00:00Z",
            "other_consumption": 0,
        }
        admitted = self.admission.admit(
            self.actor("os:olga"),
            "cmd-admit-w2-recon",
            {
                "request_id": "R1",
                "plan_id": new_plan_id,
                "work_id": "W2",
                "product_id": "factorist",
                "required_account": "acct",
                "allocist_input": self._fixture(),
                "allowance_policy": policy,
                "allowance_evidence": evidence,
                "allowance_operation": {
                    "operation_id": "op-recon-1",
                    "max_bound": 10,
                    "request_bound": 100,
                },
            },
            NOW,
        )
        self.assertTrue(admitted["admitted"], admitted)
        self._recon_plan_id = new_plan_id
        return admitted

    def _fixture(self):
        import json

        return json.loads(
            (ROOT / "tests/fixtures/allocist-selected.input.json").read_text(encoding="utf-8")
        )

    def _execute_and_verify_w2(self, admitted, do_verify=True):
        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        outcome = self.execution.execute(
            self.actor("os:olga"),
            "cmd-exec-w2-recon",
            {
                "admission_id": admitted["admission_id"],
                "plan_id": self._recon_plan_id,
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
                    "evaluated_at": 1767225000,
                    "availability": {"expires_at": 1767228600, "value": "ready"},
                    "discovery": {"expires_at": 1767228600},
                },
            },
            NOW,
        )
        self.assertEqual(outcome["state"], "completed", outcome)
        if not do_verify:
            return outcome, None
        verification = self.verify(outcome["attempt_id"])
        self.assertEqual(verification["result"], "passed", verification)
        return outcome, verification

    def _record_all(self, attempt, admission, billing_amount=3, reported_at=REPORTED, artifact_digest=None, skip_kinds=()):
        actor = self.actor("os:olga")
        attempt_id = attempt["attempt_id"]
        admission_row = self.store._conn.execute(
            "SELECT e.decision_digest AS decision_digest FROM admissions a"
            " JOIN evaluations e ON e.evaluation_id = a.evaluation_id"
            " WHERE a.admission_id = ?",
            (admission["admission_id"],),
        ).fetchone()
        link = self.store._conn.execute(
            "SELECT head_revision FROM context_links WHERE request_id = 'R1'"
        ).fetchone()
        records = [
            {"kind": "allocist_decision", "record_id": "decision:synthetic-001", "digest": admission_row["decision_digest"], "source": "allocist"},
            {"kind": "admission", "record_id": admission["admission_id"], "source": "factorist_admission"},
            {"kind": "external_launch", "record_id": "launch:synthetic-001", "selector": "demo/m", "account": "acct", "started_at": STARTED, "ended_at": ENDED, "source": "external_launch"},
            {"kind": "receipt_report", "record_id": "receipt:synthetic-001", "digest": attempt["report_digest"], "launch_id": "launch:synthetic-001", "status": "completed", "source": "delegist_receipt"},
            {"kind": "artifact_verdict", "record_id": "verdict:synthetic-001", "artifact_digest": artifact_digest or attempt["tree_digest_after"], "source": "independent_verification"},
            {"kind": "contextist_record", "record_id": "contextist:synthetic-001", "revision": (str(link["head_revision"]) if link and link["head_revision"] else "ctx-syn-7"), "source": "contextist"},
            {"kind": "billing_line", "record_id": "billing:synthetic-001", "account": "acct", "model": "m", "amount": billing_amount, "currency": "USD", "unit": "request", "status": "measured", "usage_scope": "whole_attempt", "window_start": WINDOW["start"], "window_end": WINDOW["end"], "reported_at": reported_at, "source": "provider_billing"},
        ]
        for record in records:
            if record["kind"] in ("external_launch", "billing_line") and record["kind"] not in skip_kinds:
                self.preload_external_fact(record, attempt_id)
        for i, record in enumerate(records):
            if record["kind"] in skip_kinds:
                continue
            self.store.record_reconciliation_evidence(
                actor, f"cmd-ev-{i}-{record['kind']}", {"attempt_id": attempt_id, "claimed_attempt_id": attempt_id, **record}, NOW
            )
        return records

    def test_matched_reconciliation_settles_exactly_once(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted)
        result = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-recon-billing", attempt["attempt_id"], NOW
        )
        self.assertEqual(result["status"], "matched", result)
        self.assertTrue(result["settled_reservation"])
        reservation = self.store.get_allowance_reservation(
            "allowance:synthetic-shared-001", "op-recon-1"
        )
        self.assertEqual(reservation["state"], "settled")
        self.assertEqual(reservation["confirmed_amount"], 3)
        # Replay: same evidence, settled exactly once, no double count.
        replay = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-recon-billing-2", attempt["attempt_id"], NOW
        )
        self.assertEqual(replay["status"], "matched")
        self.assertTrue(replay.get("already_settled"))
        balances = self.store.allowance_balances(
            "allowance:synthetic-shared-001", reservation["window_key"]
        )
        self.assertEqual(balances["confirmed"], 3)
        self.assertEqual(balances["outstanding"], 0)
        # Final acceptance is the separate step after reconciliation.
        accepted = self.acceptance.accept_and_sync(
            self.actor("os:rhea"),
            "cmd-accept-recon",
            attempt["attempt_id"],
            _verification["verification_id"],
            NOW,
        )
        self.assertTrue(accepted["acceptance_id"], accepted)
        # Idempotent acceptance replay stays replayed even if later
        # evidence would make the latest reconciliation unresolved:
        # the existing-acceptance return precedes the billing guard.
        self.store.record_reconciliation_evidence(
            self.actor("os:olga"),
            "cmd-ev-extra-billing",
            {
                "attempt_id": attempt["attempt_id"],
                "kind": "billing_line",
                "record_id": "billing:synthetic-002",
                "account": "acct",
                "model": "m",
                "amount": 1,
                "currency": "USD",
                "unit": "request",
                "status": "measured",
                "usage_scope": "whole_attempt",
                "window_start": WINDOW["start"],
                "window_end": WINDOW["end"],
                "reported_at": REPORTED,
                "source": "provider_billing",
            },
            NOW,
        )
        replayed_acceptance = self.acceptance.accept_and_sync(
            self.actor("os:rhea"),
            "cmd-accept-recon-retry",
            attempt["attempt_id"],
            _verification["verification_id"],
            NOW,
        )
        self.assertTrue(replayed_acceptance["replayed"], replayed_acceptance)

    def test_missing_billing_preserves_reservation(self):
        admitted = self._admit_w2_with_reservation()
        attempt, verification = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted, skip_kinds=("billing_line",))
        result = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-recon-missing", attempt["attempt_id"], NOW
        )
        self.assertEqual(result["status"], "unresolved")
        self.assertIn("missing_record:billing_line", result["reasons"])
        self.assertTrue(result["block_work"])
        reservation = self.store.get_allowance_reservation(
            "allowance:synthetic-shared-001", "op-recon-1"
        )
        self.assertEqual(reservation["state"], "outstanding")
        # Acceptance is refused until reconciliation matches.
        from factorist.store import PrerequisiteMissing

        with self.assertRaises(PrerequisiteMissing):
            self.acceptance.accept(
                self.actor("os:rhea"),
                "cmd-accept-before-recon",
                attempt["attempt_id"],
                verification["verification_id"],
                NOW,
            )

    def test_evidence_replay_conflict_and_held_collection(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted, do_verify=False)
        # Evidence may be collected before verification exists.
        self.store.record_reconciliation_evidence(
            self.actor("os:olga"),
            "cmd-ev-held-launch",
            {
                "attempt_id": attempt["attempt_id"],
                "kind": "external_launch",
                "record_id": "launch:synthetic-001",
                "selector": "demo/m",
                "account": "acct",
                "started_at": STARTED,
                "ended_at": ENDED,
                "source": "external_launch",
            },
            NOW,
        )
        evaluation = self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertEqual(evaluation["status"], "unresolved")
        self.assertIn("missing_record:billing_line", evaluation["reasons"])
        # Same record id with different content conflicts, not replays.
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.record_reconciliation_evidence(
                self.actor("os:olga"),
                "cmd-ev-held-conflict",
                {
                    "attempt_id": attempt["attempt_id"],
                    "kind": "external_launch",
                    "record_id": "launch:synthetic-001",
                    "selector": "demo/other",
                    "account": "acct",
                    "started_at": STARTED,
                    "ended_at": ENDED,
                    "source": "external_launch",
                },
                NOW,
            )
        self.assertEqual(ctx.exception.fields["reason"], "evidence_conflict")

    def test_delayed_billing_unresolved_then_matched(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted, reported_at=1767229000)
        early = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-recon-early", attempt["attempt_id"], NOW
        )
        self.assertEqual(early["status"], "unresolved")
        self.assertIn("billing_delayed", early["reasons"])
        reservation = self.store.get_allowance_reservation(
            "allowance:synthetic-shared-001", "op-recon-1"
        )
        self.assertEqual(reservation["state"], "outstanding")
        later = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-recon-late", attempt["attempt_id"],
            "2026-01-01T01:00:00Z",
        )
        self.assertEqual(later["status"], "matched", later)

    def test_measured_zero_billing_matches_and_settles_zero(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted, billing_amount=0)
        result = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-recon-zero", attempt["attempt_id"], NOW
        )
        self.assertEqual(result["status"], "matched", result)
        reservation = self.store.get_allowance_reservation(
            "allowance:synthetic-shared-001", "op-recon-1"
        )
        self.assertEqual(reservation["confirmed_amount"], 0)

    def test_mismatched_artifact_blocks_settlement(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted, artifact_digest="sha256:synthetic-wrong")
        result = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-recon-wrong", attempt["attempt_id"], NOW
        )
        self.assertEqual(result["status"], "unresolved")
        self.assertIn("verdict_artifact_mismatch", result["reasons"])
        reservation = self.store.get_allowance_reservation(
            "allowance:synthetic-shared-001", "op-recon-1"
        )
        self.assertEqual(reservation["state"], "outstanding")

    def test_cross_attempt_record_reuse_denied_at_record_time(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted)
        other_attempt = self._w1_attempt
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.record_reconciliation_evidence(
                self.actor("os:olga"),
                "cmd-ev-cross",
                {
                    "attempt_id": other_attempt["attempt_id"],
                    "kind": "billing_line",
                    "record_id": "billing:synthetic-001",
                    "amount": 3,
                    "source": "provider_billing",
                },
                NOW,
            )
        self.assertEqual(ctx.exception.fields["reason"], "cross_attempt_reuse")

    def test_omitted_join_fields_fail_closed(self):
        # B1 regression: minimal launch/receipt records must not
        # skip selector/account/digest/launch/status joins.
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        actor = self.actor("os:olga")
        self.store.record_reconciliation_evidence(
            actor, "cmd-ev-min-launch",
            {"attempt_id": attempt["attempt_id"], "kind": "external_launch",
             "record_id": "launch:synthetic-min", "started_at": STARTED, "ended_at": ENDED, "source": "external_launch"},
            NOW,
        )
        self.store.record_reconciliation_evidence(
            actor, "cmd-ev-min-receipt",
            {"attempt_id": attempt["attempt_id"], "kind": "receipt_report",
             "record_id": "receipt:synthetic-min", "source": "delegist_receipt"},
            NOW,
        )
        result = self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertEqual(result["status"], "unresolved")
        for reason in (
            "launch_selector_mismatch",
            "launch_account_mismatch",
            "receipt_digest_mismatch",
            "receipt_launch_mismatch",
            "receipt_not_completed",
        ):
            self.assertIn(reason, result["reasons"], reason)

    def test_latest_verification_selected_numerically(self):
        # B2 regression: verification-100 (wrong digest) is later
        # than verification-9 and the real verification; string
        # ordering would wrongly pick verification-9.
        admitted = self._admit_w2_with_reservation()
        attempt, verification = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted)
        criteria_digest = self.store._conn.execute(
            "SELECT criteria_digest FROM verifications WHERE verification_id = ?",
            (verification["verification_id"],),
        ).fetchone()[0]
        self.store._conn.execute(
            "INSERT INTO verifications (verification_id, attempt_id, request_id,"
            " plan_id, work_id, product_id, tree_digest, patch_digest,"
            " criteria_digest, oracle_version, result, checks_json, verified_by,"
            " grant_id, created_at) VALUES ('verification-9', ?, ?, ?, ?, ?,"
            " 'sha256:synthetic-wrong', 'sha256:synthetic-wrong', ?, 'v1',"
            " 'passed', '[]', 'vera', 'grant-vera', ?)",
            (
                attempt["attempt_id"], attempt["request_id"], attempt["plan_id"],
                attempt["work_id"], attempt["product_id"],
                criteria_digest, NOW,
            ),
        )
        self.store._conn.commit()
        result = self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertEqual(result["status"], "matched", result)
        self.store._conn.execute(
            "INSERT INTO verifications (verification_id, attempt_id, request_id,"
            " plan_id, work_id, product_id, tree_digest, patch_digest,"
            " criteria_digest, oracle_version, result, checks_json, verified_by,"
            " grant_id, created_at) VALUES ('verification-100', ?, ?, ?, ?, ?,"
            " 'sha256:synthetic-wrong', 'sha256:synthetic-wrong', ?, 'v1',"
            " 'passed', '[]', 'vera', 'grant-vera', ?)",
            (
                attempt["attempt_id"], attempt["request_id"], attempt["plan_id"],
                attempt["work_id"], attempt["product_id"],
                criteria_digest, NOW,
            ),
        )
        self.store._conn.commit()
        result = self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertEqual(result["status"], "unresolved")
        self.assertIn("verdict_artifact_mismatch", result["reasons"])

    def test_omitted_billing_unit_incompatible_with_reservation(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted, skip_kinds=("billing_line",))
        self.store.record_reconciliation_evidence(
            self.actor("os:olga"),
            "cmd-ev-billing-nounit",
            {
                "attempt_id": attempt["attempt_id"],
                "kind": "billing_line",
                "record_id": "billing:synthetic-001",
                "account": "acct",
                "model": "m",
                "amount": 3,
                "currency": "USD",
                "status": "measured",
                "usage_scope": "whole_attempt",
                "window_start": WINDOW["start"],
                "window_end": WINDOW["end"],
                "reported_at": REPORTED,
                "source": "provider_billing",
            },
            NOW,
        )
        result = self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertEqual(result["status"], "unresolved")
        self.assertIn("unit_incompatible", result["reasons"])

    def test_raw_evidence_forbidden(self):
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.record_reconciliation_evidence(
                self.actor("os:olga"),
                "cmd-ev-raw",
                {
                    "attempt_id": attempt["attempt_id"],
                    "kind": "billing_line",
                    "record_id": "billing:synthetic-002",
                    "raw": "secret-body",
                },
                NOW,
            )
        self.assertEqual(ctx.exception.fields["reason"], "evidence_raw_forbidden")


if __name__ == "__main__":
    unittest.main()
