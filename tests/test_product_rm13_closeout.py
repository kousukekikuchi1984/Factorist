"""P12-RM13 closeout: corrected lifecycle trace (offline, synthetic)."""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.handoff_mcp import HandoffMcpAdapter, StaticIdentityProvider  # noqa: E402
from factorist.store import AdmissionDenied, RequestStore  # noqa: E402
from test_product_handoff_approval import HandoffApprovalTest  # noqa: E402
from test_product_verification import NOW, patched_validator  # noqa: E402


class RM13CloseoutLifecycleTest(HandoffApprovalTest):
    def _register_source(self):
        doc = json.loads(self.mapping_path.read_text(encoding="utf-8"))
        for entry in doc["principals"]:
            if entry["external_id"] == "os:owner":
                entry["operations"] = sorted(set(entry["operations"] + ["register_source"]))
        self.mapping_path.write_text(json.dumps(doc), encoding="utf-8")
        self.store.register_source(
            self.actor("os:owner"),
            "cmd-src-rm13",
            {
                "source_id": "manifest-rule",
                "product_id": "factorist",
                "scope_type": "product",
                "locator": "file:rule-v1.txt",
                "digest": "1" * 64,
                "authority_class": "mandatory",
                "custodian": "workspace-maintainers",
                "supersedes_revision": 0,
            },
            NOW,
        )

    def _expire_implementation_rights(self):
        doc = json.loads(self.mapping_path.read_text(encoding="utf-8"))
        for p in doc["principals"]:
            if p["principal_id"] in {"rhea", "olga"}:
                p["expires_at"] = "2025-01-01T00:00:00Z"
        self.mapping_path.write_text(json.dumps(doc), encoding="utf-8")

    def test_lifecycle_deny_before_grant_then_scoped_answers_then_deny_after_eval(self):
        self._register_source()
        outcome = self.execute({"scripts/validate_manifest.py": patched_validator()})
        self.assertEqual(outcome["state"], "completed", outcome)
        verification = self.verify(outcome["attempt_id"])
        accepted = self.acceptance.accept_and_sync(
            self.actor("os:rhea"), "cmd-accept-rm13", outcome["attempt_id"], verification["verification_id"], NOW
        )
        self.assertTrue(accepted["acceptance_id"])

        snapshot = self.handoff.build_snapshot(
            self.actor("os:olga"), {"request_id": "R1", "work_id": "W1"}, NOW
        )

        # Expire implementation rights before separate owner handoff approval.
        self._expire_implementation_rights()
        # Confirm implementation principal is actually expired (separation is real).
        from factorist.store import GrantExpired, authorize, resolve_principal, load_mapping
        mapping = load_mapping(self.mapping_path)
        expired_actor = resolve_principal(mapping, "os:olga")
        with self.assertRaises(GrantExpired):
            authorize(expired_actor, "record_work_pass", "factorist", NOW)
        # Owner approval is separate and still possible (owner not expired).
        approval = self.handoff.decide_snapshot(
            self.actor("os:owner"),
            "cmd-approve-rm13",
            {
                "snapshot_id": snapshot["snapshot_id"],
                "digest": snapshot["digest"],
                "recipient_principal_id": "reader",
                "expected_version": 0,
                "decision": "approved",
            },
            NOW,
            "Separate owner handoff approval after implementation rights expired",
        )
        self.assertEqual(approval["decision"], "approved")

        # Denial before grant.
        adapter = HandoffMcpAdapter(self.store, StaticIdentityProvider(self.actor("os:reader")), now_fn=lambda: NOW)
        denied = adapter.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "read_handoff_snapshot", "arguments": {"snapshot_id": snapshot["snapshot_id"]}}})
        self.assertEqual(denied["error"]["data"]["reason"], "handoff_access_denied")

        # Grant then answer both original trial questions with scoped citations.
        self.handoff.issue_grant(
            self.actor("os:owner"),
            "cmd-grant-rm13",
            {
                "snapshot_id": snapshot["snapshot_id"],
                "digest": snapshot["digest"],
                "recipient_principal_id": "reader",
                "expires_at": "2026-01-01T23:00:00Z",
            },
            NOW,
        )
        ok = adapter.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "read_handoff_snapshot", "arguments": {"snapshot_id": snapshot["snapshot_id"]}}})
        payload = json.loads(ok["result"]["content"][0]["text"])
        facts = {f["question_scope"]: f for f in payload["scoped_facts"]}
        rev = facts["revision_identity"]
        ship = facts["shipment_status"]
        # Q1: cannot pin 12-char revision; full identity required; display prefix only.
        self.assertTrue(rev["display_only"])
        self.assertNotEqual(rev["display_prefix_12"], rev["full_identity_digest"])
        self.assertEqual(rev["citation"]["snapshot_digest"], payload["digest"])
        # Q2: accepted artifact recorded, not shipped/release.
        self.assertTrue(ship["acceptance_recorded"])
        self.assertFalse(ship["release_recorded"])
        self.assertFalse(ship["shipped_claim_supported"])
        self.assertEqual(ship["citation"]["snapshot_digest"], payload["digest"])

        # Deny after evaluation completion.
        self.handoff.decide_snapshot(
            self.actor("os:owner"),
            "cmd-complete-rm13",
            {
                "snapshot_id": snapshot["snapshot_id"],
                "digest": snapshot["digest"],
                "recipient_principal_id": "reader",
                "expected_version": 1,
                "decision": "evaluation_complete",
            },
            NOW,
            "Evaluation complete",
        )
        denied2 = adapter.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "read_handoff_snapshot", "arguments": {"snapshot_id": snapshot["snapshot_id"]}}})
        self.assertEqual(denied2["error"]["data"]["reason"], "evaluation_complete")

        # Deny after expiry (same grant, clock past 24h ceiling).
        expired_adapter = HandoffMcpAdapter(self.store, StaticIdentityProvider(self.actor("os:reader")), now_fn=lambda: "2026-01-02T00:00:00Z")
        denied3 = expired_adapter.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "read_handoff_snapshot", "arguments": {"snapshot_id": snapshot["snapshot_id"]}}})
        self.assertEqual(denied3["error"]["data"]["reason"], "grant_expired")
