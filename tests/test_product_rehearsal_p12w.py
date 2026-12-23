"""P12-W: synthetic end-to-end rehearsal across P12-L..V (offline).

Positive trace: admission with allowance reservation -> bounded
operation -> evidence validation -> seven-record settlement ->
independent acceptance -> handoff snapshot -> owner approval ->
read grant -> MCP read answering the two continuity questions
from scoped citations alone, durable across restart.

Negative traces assert actual fake-sender launch counts and
durable state: missing authority, stale evidence, quota
exhaustion, model substitution, unmatched charges, changed
snapshot, and revoked/expired access. Fictional ids only; the
existing P11 rehearsal remains intact and untouched.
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

from factorist.acceptance import AcceptanceService  # noqa: E402
from factorist.admission import AdmissionService  # noqa: E402
from factorist.handoff import HandoffService  # noqa: E402
from factorist.handoff_mcp import HandoffMcpAdapter, StaticIdentityProvider  # noqa: E402
from factorist.store import (  # noqa: E402
    AdmissionDenied,
    Forbidden,
    PrerequisiteMissing,
    RequestStore,
)
from test_product_verification import CATALOG, FIXTURE, NOW, VerificationTestCase, patched_validator  # noqa: E402

WINDOW = {"start": 1767220000, "end": 1767230000}
STARTED = 1767225000
ENDED = 1767225500
REPORTED = 1767225550
ALLOWANCE_KEY = "allowance:synthetic-shared-001"


class P12WRehearsalTest(VerificationTestCase):
    def setUp(self):
        super().setUp()
        doc = json.loads(self.mapping_path.read_text(encoding="utf-8"))
        for principal_id, external, ops in (
            ("owner", "os:owner", ["read_request", "approve_handoff"]),
            ("reader", "os:reader", ["read_request"]),
        ):
            doc["principals"].append(
                {
                    "external_id": external,
                    "principal_id": principal_id,
                    "kind": "human",
                    "grant_id": f"grant-{principal_id}",
                    "operations": ops,
                    "products": ["factorist"],
                    "expires_at": "2030-01-01T00:00:00Z",
                    "revoked": False,
                }
            )
        # Olga must hold approve_handoff so participant self-approval
        # is exercised against the authority operation itself.
        for entry in doc["principals"]:
            if entry["external_id"] == "os:olga" and "approve_handoff" not in entry["operations"]:
                entry["operations"].append("approve_handoff")
        self.mapping_path.write_text(json.dumps(doc), encoding="utf-8")
        self.handoff = HandoffService(self.store)

    # -- copied rehearsal prelude (cf. P12-R tests) ----------------------

    def _admit_w2_with_reservation(self, max_bound=10):
        first = self.execute({"scripts/validate_manifest.py": patched_validator()})
        self.assertEqual(first["state"], "completed", first)
        self.execution.reconcile(
            self.actor("os:olga"), "cmd-reconcile-w1-prelude",
            first["attempt_id"], "accept_outcome", NOW,
        )
        self._w1_attempt = first
        amended = self.approvals.amend_plan(
            self.actor("os:carol"),
            "cmd-plan-amend-w2-rehearsal",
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
                    "allowance_key": ALLOWANCE_KEY,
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
            self.actor("os:paula"), "cmd-req-w2-rehearsal", new_plan_id, NOW
        )
        self.approvals.approve_plan(
            self.actor("os:leo"), "cmd-planok-w2-rehearsal", new_plan_id, NOW
        )
        self.approvals.approve_run(
            self.actor("os:olga"), "cmd-run-w1-rev2-rehearsal", new_plan_id, "W1", NOW
        )
        self.approvals.record_work_pass(
            self.actor("os:olga"), "cmd-pass-w1-rehearsal", new_plan_id, "W1", NOW
        )
        self.approvals.approve_run(
            self.actor("os:olga"), "cmd-run-w2-rehearsal", new_plan_id, "W2", NOW
        )
        policy = {
            "mode": "windowed",
            "allowance_key": ALLOWANCE_KEY,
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
            "expires_at": "2026-01-01T23:00:00Z",  # P12-RM11: within 24h synthetic ceiling
            "other_consumption": 0,
        }
        admitted = self.admission.admit(
            self.actor("os:olga"),
            "cmd-admit-w2-rehearsal",
            {
                "request_id": "R1",
                "plan_id": new_plan_id,
                "work_id": "W2",
                "product_id": "factorist",
                "required_account": "acct",
                "allocist_input": copy.deepcopy(FIXTURE),
                "allowance_policy": policy,
                "allowance_evidence": evidence,
                "allowance_operation": {
                    "operation_id": "op-rehearsal-1",
                    "max_bound": max_bound,
                    "request_bound": 100,
                },
            },
            NOW,
        )
        self.assertTrue(admitted["admitted"], admitted)
        self._recon_plan_id = new_plan_id
        return admitted

    def _execute_and_verify_w2(self, admitted):
        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        outcome = self.execution.execute(
            self.actor("os:olga"),
            "cmd-exec-w2-rehearsal",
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
            internal_sink=getattr(self, "_endpoint", None),
        )
        self.assertEqual(outcome["state"], "completed", outcome)
        verification = self.verify(outcome["attempt_id"])
        self.assertEqual(verification["result"], "passed", verification)
        return outcome, verification

    def _record_all(self, attempt, admission, skip_kinds=()):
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
            {"kind": "artifact_verdict", "record_id": "verdict:synthetic-001", "artifact_digest": attempt["tree_digest_after"], "source": "independent_verification"},
            {"kind": "contextist_record", "record_id": "contextist:synthetic-001", "revision": (str(link["head_revision"]) if link and link["head_revision"] else "ctx-syn-7"), "source": "contextist"},
            {"kind": "billing_line", "record_id": "billing:synthetic-001", "account": "acct", "model": "m", "amount": 3, "currency": "USD", "unit": "request", "status": "measured", "usage_scope": "whole_attempt", "window_start": WINDOW["start"], "window_end": WINDOW["end"], "reported_at": REPORTED, "source": "provider_billing"},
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

    def _mcp_adapter(self, store=None, principal="os:reader", now=NOW):
        return HandoffMcpAdapter(
            store or self.store,
            StaticIdentityProvider(self.actor(principal)),
            now_fn=lambda: now,
        )

    def _mcp_read(self, adapter, snapshot_id):
        return adapter.handle(
            {
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {
                    "name": "read_handoff_snapshot",
                    "arguments": {"snapshot_id": snapshot_id},
                },
            }
        )

    # -- positive rehearsal ----------------------------------------------

    def test_full_rehearsal_admission_to_mcp_continuity(self):
        # Admission (with reservation) -> bounded operation -> verify.
        admitted = self._admit_w2_with_reservation()
        self.assertEqual(self.fake.calls, 1)  # prelude W1 launch only
        attempt, verification = self._execute_and_verify_w2(admitted)
        self.assertEqual(self.fake.calls, 2)
        self.assertEqual(attempt["identity_evidence"], "present")

        # Settlement: seven-record reconciliation matched exactly once.
        self._record_all(attempt, admitted)
        result = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-recon-billing-rehearsal", attempt["attempt_id"], NOW
        )
        self.assertEqual(result["status"], "matched", result)
        self.assertTrue(result["settled_reservation"])
        reservation = self.store.get_allowance_reservation(ALLOWANCE_KEY, "op-rehearsal-1")
        self.assertEqual(reservation["state"], "settled")
        self.assertEqual(reservation["confirmed_amount"], 3)
        # Settlement is exactly-once: a replayed reconciliation
        # reports already-settled and balances do not double count.
        replay = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-recon-billing-rehearsal-2", attempt["attempt_id"], NOW
        )
        self.assertEqual(replay["status"], "matched")
        self.assertTrue(replay.get("already_settled"))
        balances = self.store.allowance_balances(ALLOWANCE_KEY, reservation["window_key"])
        self.assertEqual(balances["confirmed"], 3)
        self.assertEqual(balances["outstanding"], 0)

        # Snapshot -> owner approval -> read grant. (Handoff reads
        # happen before independent acceptance: completion ends
        # reader access by design, so acceptance seals the flow
        # at the end.)
        snapshot = self.handoff.build_snapshot(
            self.actor("os:olga"), {"request_id": "R1", "work_id": "W2"}, NOW
        )
        preview = self.handoff.preview_snapshot(
            self.actor("os:owner"), snapshot["snapshot_id"], NOW
        )
        self.assertEqual(preview["digest"], snapshot["digest"])
        self.handoff.decide_snapshot(
            self.actor("os:owner"),
            "cmd-handoff-approve-rehearsal",
            {
                "snapshot_id": snapshot["snapshot_id"],
                "digest": snapshot["digest"],
                "recipient_principal_id": "reader",
                "expected_version": 0,
                "decision": "approved",
            },
            NOW,
            "Rehearsal handoff to replacement reader",
        )
        grant = self.handoff.issue_grant(
            self.actor("os:owner"),
            "cmd-grant-rehearsal",
            {
                "snapshot_id": snapshot["snapshot_id"],
                "digest": snapshot["digest"],
                "recipient_principal_id": "reader",
                "expires_at": "2026-01-01T23:00:00Z",  # P12-RM11: within 24h synthetic ceiling
            },
            NOW,
        )

        # New reader answers the two continuity questions from the
        # MCP payload alone (no previous chat): scoped citations
        # supply work/plan identity; frozen content supplies the
        # verification outcome and tree digest.
        response = self._mcp_read(self._mcp_adapter(), snapshot["snapshot_id"])
        self.assertIn("result", response, response)
        payload = json.loads(response["result"]["content"][0]["text"])
        self.assertEqual(payload["digest"], preview["digest"])
        citation = payload["citations"][0]
        answer_q1 = (
            f"work={citation['work_id']} plan={citation['plan_id']} "
            f"request={citation['request_id']}"
        )
        self.assertIn("work=W2", answer_q1)
        self.assertIn(f"plan={self._recon_plan_id}", answer_q1)
        self.assertIn("request=R1", answer_q1)
        verdict = next(
            v for v in payload["content"]["verification"]
            if v["verification_id"] == verification["verification_id"]
        )
        answer_q2 = f"result={verdict['result']} tree={verdict['tree_digest']}"
        self.assertEqual(verdict["result"], "passed")
        self.assertEqual(verdict["tree_digest"], attempt["tree_digest_after"])
        self.assertIn(attempt["tree_digest_after"], answer_q2)

        # Durable across restart: reopened store serves the same
        # grant, digest, and settled reservation.
        self.store.close()
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        self.assertEqual(
            reopened.get_allowance_reservation(ALLOWANCE_KEY, "op-rehearsal-1")["state"],
            "settled",
        )
        response = self._mcp_read(
            self._mcp_adapter(store=reopened), snapshot["snapshot_id"]
        )
        self.assertIn("result", response, response)
        payload = json.loads(response["result"]["content"][0]["text"])
        self.assertEqual(payload["digest"], preview["digest"])

        # Expiry (fake clock) and revocation both end access.
        expired = self._mcp_adapter(store=reopened, now="2027-06-01T00:00:00Z")
        response = self._mcp_read(expired, snapshot["snapshot_id"])
        self.assertEqual(response["error"]["data"]["reason"], "grant_expired")
        HandoffService(reopened).revoke_grant(
            self.actor("os:owner"),
            "cmd-revoke-rehearsal",
            {"grant_row_id": grant["grant_row_id"]},
            NOW,
            "Rehearsal revocation check",
        )
        response = self._mcp_read(
            self._mcp_adapter(store=reopened), snapshot["snapshot_id"]
        )
        self.assertEqual(response["error"]["data"]["reason"], "grant_revoked")

        self.assertEqual(self.fake.calls, 2)

        # Independent acceptance seals the rehearsal (matched
        # reconciliation guard satisfied); it does not depend on
        # the now-ended handoff grant.
        accepted = AcceptanceService(reopened, self.sync_adapter).accept_and_sync(
            self.actor("os:rhea"),
            "cmd-accept-rehearsal",
            attempt["attempt_id"],
            verification["verification_id"],
            NOW,
        )
        self.assertTrue(accepted["acceptance_id"], accepted)

        # Post-completion access is denied even under a fresh
        # approval and grant: completion ends reader access.
        handoff_reopened = HandoffService(reopened)
        handoff_reopened.decide_snapshot(
            self.actor("os:owner"),
            "cmd-handoff-post-accept",
            {
                "snapshot_id": snapshot["snapshot_id"],
                "digest": snapshot["digest"],
                "recipient_principal_id": "reader",
                "expected_version": 1,
                "decision": "approved",
            },
            NOW,
            "Post-completion access attempt",
        )
        handoff_reopened.issue_grant(
            self.actor("os:owner"),
            "cmd-grant-post-accept",
            {
                "snapshot_id": snapshot["snapshot_id"],
                "digest": snapshot["digest"],
                "recipient_principal_id": "reader",
                "expires_at": "2026-01-01T23:00:00Z",  # P12-RM11: within 24h synthetic ceiling
            },
            NOW,
        )
        # P12-RM11 (#107): artifact acceptance does NOT end handoff
        # read access. (Old behavior: acceptance => evaluation_complete
        # denial.) New behavior: a separate owner evaluation-complete
        # decision is required.
        response = self._mcp_read(
            self._mcp_adapter(store=reopened), snapshot["snapshot_id"]
        )
        self.assertEqual(response["result"]["content"][0]["type"], "text")
        handoff_reopened.decide_snapshot(
            self.actor("os:owner"),
            "cmd-handoff-eval-complete-rehearsal",
            {
                "snapshot_id": snapshot["snapshot_id"],
                "digest": snapshot["digest"],
                "recipient_principal_id": "reader",
                "expected_version": 2,
                "decision": "evaluation_complete",
            },
            NOW,
            "Evaluation completed after accepted artifact handoff",
        )
        response = self._mcp_read(
            self._mcp_adapter(store=reopened), snapshot["snapshot_id"]
        )
        self.assertEqual(response["error"]["data"]["reason"], "evaluation_complete")

    # -- negative traces ---------------------------------------------------

    def test_missing_authority_traces_launch_nothing_extra(self):
        outcome = self.execute({"scripts/validate_manifest.py": patched_validator()})
        self.assertEqual(outcome["state"], "completed", outcome)
        self.assertEqual(self.fake.calls, 1)
        snapshot = self.handoff.build_snapshot(
            self.actor("os:olga"), {"request_id": "R1", "work_id": "W1"}, NOW
        )
        # Non-owner preview is forbidden.
        with self.assertRaises(Forbidden):
            self.handoff.preview_snapshot(
                self.actor("os:reader"), snapshot["snapshot_id"], NOW
            )
        # Participant (snapshot creator) cannot self-approve even
        # while holding the approve_handoff operation.
        with self.assertRaises(AdmissionDenied) as ctx:
            self.handoff.decide_snapshot(
                self.actor("os:olga"),
                "cmd-handoff-self-rehearsal",
                {
                    "snapshot_id": snapshot["snapshot_id"],
                    "digest": snapshot["digest"],
                    "recipient_principal_id": "reader",
                    "expected_version": 0,
                    "decision": "approved",
                },
                NOW,
                "Participant self-approval attempt",
            )
        self.assertEqual(ctx.exception.fields["reason"], "self_approval")
        # Reader without approval/grant gets nothing via MCP.
        response = self._mcp_read(self._mcp_adapter(), snapshot["snapshot_id"])
        self.assertEqual(response["error"]["data"]["reason"], "handoff_access_denied")
        self.assertNotIn("result", response)
        self.assertEqual(self.fake.calls, 1)

    def test_stale_evidence_denied_without_launch(self):
        service = AdmissionService(
            self.store, self.admission.allocist, CATALOG, max_snapshot_age_seconds=10
        )
        outcome = service.admit(
            self.actor("os:olga"),
            "cmd-stale-rehearsal",
            {
                "request_id": "R1",
                "plan_id": self.plan_id,
                "work_id": "W2",
                "product_id": "factorist",
                "allocist_input": copy.deepcopy(FIXTURE),
                "required_account": "acct",
            },
            NOW,
        )
        self.assertFalse(outcome["admitted"], outcome)
        self.assertEqual(outcome["reason"], "stale_snapshot")
        self.assertEqual(self.fake.calls, 0)
        self.assertIsNone(self.store.find_admission_by_work(self.plan_id, "W2"))

    def test_quota_exhaustion_denied_before_launch(self):
        # max_bound 200 exceeds the window denominator 100: the
        # reservation gate denies before any routing or launch.
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit_w2_with_reservation(max_bound=200)
        self.assertEqual(ctx.exception.fields["reason"], "insufficient_capacity")
        # Only the prelude launch happened; W2 never launched and
        # no reservation row was persisted for the denied operation.
        self.assertEqual(self.fake.calls, 1)
        rows = self.store._conn.execute(
            "SELECT COUNT(*) FROM allowance_reservations WHERE operation_id = 'op-rehearsal-1'"
        ).fetchone()[0]
        self.assertEqual(rows, 0)

    def test_model_substitution_held(self):
        self.fake.report = {
            "model_selection": {
                "requested": "demo/m",
                "selected_after": "demo/other",
                "compliance": "unverified",
            },
            "exit_code": 0,
        }
        outcome = self.execute({"scripts/validate_manifest.py": patched_validator()})
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("model_substitution", outcome["hold_reasons"])
        self.assertEqual(self.fake.calls, 1)

    def test_unmatched_charges_block_settlement_and_acceptance(self):
        admitted = self._admit_w2_with_reservation()
        attempt, verification = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted, skip_kinds=("billing_line",))
        result = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-recon-unmatched", attempt["attempt_id"], NOW
        )
        self.assertEqual(result["status"], "unresolved")
        self.assertIn("missing_record:billing_line", result["reasons"])
        reservation = self.store.get_allowance_reservation(ALLOWANCE_KEY, "op-rehearsal-1")
        self.assertEqual(reservation["state"], "outstanding")
        with self.assertRaises(PrerequisiteMissing):
            self.acceptance.accept(
                self.actor("os:rhea"),
                "cmd-accept-unmatched",
                attempt["attempt_id"],
                verification["verification_id"],
                NOW,
            )
        self.assertEqual(self.fake.calls, 2)

    def test_changed_snapshot_denied_at_create_and_approval(self):
        outcome = self.execute({"scripts/validate_manifest.py": patched_validator()})
        self.assertEqual(outcome["state"], "completed", outcome)
        snapshot = self.handoff.build_snapshot(
            self.actor("os:olga"), {"request_id": "R1", "work_id": "W1"}, NOW
        )
        tampered = json.loads(json.dumps(snapshot["content"]))
        tampered["work"]["title"] = "Tampered title"
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.create_handoff_snapshot(
                self.actor("os:olga"), tampered, snapshot["digest"], NOW
            )
        self.assertEqual(ctx.exception.fields["reason"], "snapshot_digest_mismatch")
        with self.assertRaises(AdmissionDenied) as ctx:
            self.handoff.decide_snapshot(
                self.actor("os:owner"),
                "cmd-handoff-tamper-rehearsal",
                {
                    "snapshot_id": snapshot["snapshot_id"],
                    "digest": "0" * 64,
                    "recipient_principal_id": "reader",
                    "expected_version": 0,
                    "decision": "approved",
                },
                NOW,
                "Tampered digest approval attempt",
            )
        self.assertEqual(ctx.exception.fields["reason"], "handoff_digest_mismatch")
        self.assertEqual(self.fake.calls, 1)


if __name__ == "__main__":
    unittest.main()
