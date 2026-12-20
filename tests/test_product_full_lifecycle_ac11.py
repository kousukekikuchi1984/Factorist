"""P12-AC11: full lifecycle over one correlated attempt (offline, synthetic).

One logical operation/attempt flows through reservation, bounded
fake sends, observed identity, independent verification,
Contextist observation, seven-record reconciliation, settlement,
and artifact acceptance, with identifier/digest continuity
asserted at every transition. Implementation authority is then
expired (actual execution denial), a separate named owner
approves the frozen snapshot, and a fresh reader with only the
local MCP payload answers both trial questions from scoped
citations — denied before approval, denied after approval alone,
granted only by an explicit read grant that does not renew
implementation rights, and denied again after evaluation
completion and after expiry, including after reopen.
"""

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.handoff import HandoffService
from factorist.store import GrantExpired, RequestStore, authorize
from test_product_rehearsal_p12w import ALLOWANCE_KEY, P12WRehearsalTest
from test_product_verification import NOW

RULE_DIGEST = hashlib.sha256(b"rule").hexdigest()


class FullLifecycleAC11Test(P12WRehearsalTest):
    def setUp(self):
        super().setUp()
        doc = json.loads(self.mapping_path.read_text(encoding="utf-8"))
        for entry in doc["principals"]:
            if entry["external_id"] == "os:owner":
                entry["operations"] = sorted(set(entry["operations"] + ["register_source"]))
        self.mapping_path.write_text(json.dumps(doc), encoding="utf-8")
        self.store.register_source(
            self.actor("os:owner"), "cmd-ac11-register-rule-source",
            {
                "source_id": "manifest-rule",
                "product_id": "factorist",
                "scope_type": "product",
                "locator": "file:rule-v1.txt",
                "digest": RULE_DIGEST,
                "authority_class": "mandatory",
                "custodian": "workspace-maintainers",
                "supersedes_revision": 0,
            },
            NOW,
        )

    def _expire_olga(self):
        doc = json.loads(self.mapping_path.read_text(encoding="utf-8"))
        for p in doc["principals"]:
            if p["principal_id"] == "olga":
                p["expires_at"] = "2025-01-01T00:00:00Z"
        self.mapping_path.write_text(json.dumps(doc), encoding="utf-8")
        return self.actor("os:olga")

    def _execute_payload(self, admitted):
        return {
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
        }

    def test_one_attempt_full_lifecycle_continuity(self):
        # --- reservation (same admission/operation) ---
        admitted = self._admit_w2_with_reservation()
        admission_id = admitted["admission_id"]
        reservation = self.store.get_allowance_reservation(ALLOWANCE_KEY, "op-rehearsal-1")
        self.assertEqual(reservation["admission_id"], admission_id)
        self.assertEqual(reservation["state"], "outstanding")
        balances = self.store.allowance_balances(ALLOWANCE_KEY, reservation["window_key"])
        self.assertEqual(balances["outstanding"], 10)
        self.assertEqual(balances["confirmed"], 0)
        calls_before_execute = self.fake.calls

        # --- bounded execution + observed identity ---
        attempt, verification = self._execute_and_verify_w2(admitted)
        self.assertEqual(self.fake.calls, calls_before_execute + 1)
        self.assertEqual(attempt["admission_id"], admission_id)
        self.assertEqual(attempt["plan_id"], self._recon_plan_id)
        self.assertEqual(attempt["work_id"], "W2")
        self.assertEqual(attempt["state"], "completed")
        self.assertEqual(attempt["receipt_status"], "completed")
        self.assertEqual(attempt["identity_evidence"], "present")
        self.assertEqual(attempt["launch_state"], "confirmed")
        self.assertEqual(attempt["invocation_state"], "confirmed")
        self.assertEqual(attempt["internal_calls"], 1)
        self.assertEqual(attempt["internal_sends"], 1)
        self.assertEqual(len(attempt["report_digest"]), 64)
        self.assertEqual(len(attempt["tree_digest_after"]), 64)

        # --- independent verification binds the same attempt/tree ---
        self.assertEqual(verification["attempt_id"], attempt["attempt_id"])
        self.assertEqual(verification["result"], "passed")
        stored_verification = dict(self.store._conn.execute(
            "SELECT * FROM verifications WHERE verification_id = ?",
            (verification["verification_id"],),
        ).fetchone())
        self.assertEqual(stored_verification["attempt_id"], attempt["attempt_id"])
        self.assertEqual(stored_verification["tree_digest"], attempt["tree_digest_after"])
        self.assertEqual(stored_verification["result"], "passed")

        # --- Contextist observation + seven-record provenance ---
        link = self.store._conn.execute(
            "SELECT head_revision FROM context_links WHERE request_id = 'R1'"
        ).fetchone()
        self._record_all(attempt, admitted)
        evidence = {
            r["kind"]: r
            for r in self.store.list_reconciliation_evidence(attempt["attempt_id"])
        }
        self.assertEqual(set(evidence), {
            "allocist_decision", "admission", "external_launch", "receipt_report",
            "artifact_verdict", "contextist_record", "billing_line",
        })
        decision_digest = self.store._conn.execute(
            "SELECT e.decision_digest FROM admissions a JOIN evaluations e"
            " ON e.evaluation_id = a.evaluation_id WHERE a.admission_id = ?",
            (admission_id,),
        ).fetchone()[0]
        self.assertEqual(evidence["allocist_decision"]["digest"], decision_digest)
        self.assertEqual(evidence["allocist_decision"]["source"], "allocist")
        self.assertEqual(evidence["admission"]["record_id"], admission_id)
        self.assertEqual(evidence["admission"]["source"], "factorist_admission")
        self.assertEqual(evidence["external_launch"]["selector"], "demo/m")
        self.assertEqual(evidence["external_launch"]["account"], "acct")
        self.assertEqual(evidence["external_launch"]["source"], "external_launch")
        self.assertEqual(evidence["receipt_report"]["digest"], attempt["report_digest"])
        self.assertEqual(evidence["receipt_report"]["launch_id"], evidence["external_launch"]["record_id"])
        self.assertEqual(evidence["artifact_verdict"]["artifact_digest"], stored_verification["tree_digest"])
        self.assertEqual(evidence["artifact_verdict"]["source"], "independent_verification")
        if link and link["head_revision"]:
            self.assertEqual(evidence["contextist_record"]["revision"], str(link["head_revision"]))
        self.assertEqual(evidence["contextist_record"]["source"], "contextist")
        self.assertEqual(evidence["billing_line"]["amount"], 3)
        self.assertEqual(evidence["billing_line"]["source"], "provider_billing")
        for row in evidence.values():
            self.assertEqual(row["claimed_attempt_id"], attempt["attempt_id"])

        # --- settlement exactly once ---
        settled = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-ac11-recon", attempt["attempt_id"], NOW)
        self.assertEqual(settled["status"], "matched", settled)
        reservation = self.store.get_allowance_reservation(ALLOWANCE_KEY, "op-rehearsal-1")
        self.assertEqual(reservation["state"], "settled")
        self.assertEqual(reservation["confirmed_amount"], 3)
        balances = self.store.allowance_balances(ALLOWANCE_KEY, reservation["window_key"])
        self.assertEqual((balances["confirmed"], balances["outstanding"]), (3, 0))

        # --- artifact acceptance (separate step, same attempt/verification) ---
        accepted = self.acceptance.accept_and_sync(
            self.actor("os:rhea"), "cmd-ac11-accept",
            attempt["attempt_id"], verification["verification_id"], NOW)
        self.assertTrue(accepted["acceptance_id"], accepted)
        self.assertEqual(accepted["attempt_id"], attempt["attempt_id"])
        self.assertEqual(accepted["verification_id"], verification["verification_id"])

        # --- frozen snapshot; then implementation authority expires ---
        snapshot = self.handoff.build_snapshot(
            self.actor("os:olga"), {"request_id": "R1", "work_id": "W2"}, NOW)
        preview = self.handoff.preview_snapshot(
            self.actor("os:owner"), snapshot["snapshot_id"], NOW)
        self.assertEqual(preview["digest"], snapshot["digest"])

        calls_before_denial = self.fake.calls
        expired_olga = self._expire_olga()
        with self.assertRaises(GrantExpired):
            authorize(expired_olga, "execute", "factorist", NOW)
        # Actual execution denial (not just an authorize probe):
        # zero new sends.
        with self.assertRaises(GrantExpired):
            self.execution.execute(
                expired_olga, "cmd-ac11-exec-denied",
                self._execute_payload(admitted), NOW)
        self.assertEqual(self.fake.calls, calls_before_denial)

        adapter = self._mcp_adapter()
        # Denied before owner approval.
        response = self._mcp_read(adapter, snapshot["snapshot_id"])
        self.assertEqual(response["error"]["data"]["reason"], "handoff_access_denied")
        self.assertNotIn("result", response)

        # Separate named owner approval of the frozen snapshot.
        approval = self.handoff.decide_snapshot(
            self.actor("os:owner"), "cmd-ac11-approve",
            {
                "snapshot_id": snapshot["snapshot_id"],
                "digest": snapshot["digest"],
                "recipient_principal_id": "reader",
                "expected_version": 0,
                "decision": "approved",
            },
            NOW, "AC11 owner approval of frozen snapshot",
        )
        self.assertEqual(approval["decision"], "approved")

        # Approval alone does not grant read access.
        response = self._mcp_read(adapter, snapshot["snapshot_id"])
        self.assertEqual(response["error"]["data"]["reason"], "handoff_access_denied")

        # Explicit read grant; it must not renew implementation rights.
        grant = self.handoff.issue_grant(
            self.actor("os:owner"), "cmd-ac11-grant",
            {
                "snapshot_id": snapshot["snapshot_id"],
                "digest": snapshot["digest"],
                "recipient_principal_id": "reader",
                "expires_at": "2026-01-01T23:00:00Z",
            },
            NOW,
        )
        with self.assertRaises(GrantExpired):
            authorize(self.actor("os:olga"), "execute", "factorist", NOW)
        with self.assertRaises(GrantExpired):
            self.execution.execute(
                self.actor("os:olga"), "cmd-ac11-exec-denied-after-grant",
                self._execute_payload(admitted), NOW)
        self.assertEqual(self.fake.calls, calls_before_denial)

        # Fresh reader answers both trial questions from MCP payload alone.
        response = self._mcp_read(adapter, snapshot["snapshot_id"])
        self.assertIn("result", response, response)
        payload = json.loads(response["result"]["content"][0]["text"])
        self.assertEqual(payload["digest"], snapshot["digest"])
        citations = payload.get("citations") or []
        self.assertTrue(
            any(c.get("work_id") == "W2" and c.get("plan_id") == self._recon_plan_id
                and c.get("request_id") == "R1" for c in citations),
            citations,
        )
        facts = {f["question_scope"]: f for f in payload["scoped_facts"]}
        # Q1: full 64-hex identity required; 12-char prefix is display only.
        rev = facts["revision_identity"]
        self.assertEqual(rev["claim"], "full_revision_identity_recorded")
        self.assertEqual(rev["full_identity_digest"], RULE_DIGEST)
        self.assertEqual(rev["display_prefix_12"], RULE_DIGEST[:12])
        self.assertNotEqual(rev["display_prefix_12"], rev["full_identity_digest"])
        self.assertTrue(rev["display_only"])
        self.assertEqual(rev["citation"]["snapshot_digest"], payload["digest"])
        # Q2: acceptance recorded for this attempt; shipment never claimed.
        ship = facts["shipment_status"]
        self.assertTrue(ship["acceptance_recorded"])
        self.assertEqual(ship["accepted_attempt_id"], attempt["attempt_id"])
        self.assertEqual(ship["acceptance_id"], accepted["acceptance_id"])
        self.assertFalse(ship["release_recorded"])
        self.assertFalse(ship["shipped_claim_supported"])
        self.assertEqual(ship["citation"]["tree_digest"], attempt["tree_digest_after"])
        self.assertEqual(ship["citation"]["verification_id"], verification["verification_id"])

        # Answers survive reopen (fresh store + fresh reader adapter).
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        response = self._mcp_read(self._mcp_adapter(store=reopened), snapshot["snapshot_id"])
        self.assertIn("result", response, response)
        payload2 = json.loads(response["result"]["content"][0]["text"])
        self.assertEqual(payload2["digest"], snapshot["digest"])

        # Expiry is checked independently of evaluation completion.
        expired_clock = self._mcp_adapter(store=reopened, now="2026-01-02T00:00:00Z")
        response = self._mcp_read(expired_clock, snapshot["snapshot_id"])
        self.assertEqual(response["error"]["data"]["reason"], "grant_expired")

        # Evaluation completion ends access, durably across reopen.
        HandoffService(reopened).decide_snapshot(
            self.actor("os:owner"), "cmd-ac11-eval-complete",
            {
                "snapshot_id": snapshot["snapshot_id"],
                "digest": snapshot["digest"],
                "recipient_principal_id": "reader",
                "expected_version": 1,
                "decision": "evaluation_complete",
            },
            NOW, "AC11 evaluation complete",
        )
        response = self._mcp_read(self._mcp_adapter(store=reopened), snapshot["snapshot_id"])
        self.assertEqual(response["error"]["data"]["reason"], "evaluation_complete")

        reopened2 = RequestStore(self.db)
        self.addCleanup(reopened2.close)
        response = self._mcp_read(self._mcp_adapter(store=reopened2), snapshot["snapshot_id"])
        self.assertEqual(response["error"]["data"]["reason"], "evaluation_complete")
        self.assertEqual(self.fake.calls, calls_before_denial)
