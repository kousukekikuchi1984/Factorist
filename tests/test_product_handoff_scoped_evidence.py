"""P12-RM12: scoped evidence for original continuity questions.

Offline, synthetic only. A fresh reader uses only the granted local
MCP response (no chat, no DB, no repo access) to answer:
  Q1: Can I now pin a 12-character revision?
  Q2: Has the change shipped?
Answers are checked against an independent synthetic oracle.
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.handoff_mcp import HandoffMcpAdapter, StaticIdentityProvider  # noqa: E402
from test_product_handoff_approval import HandoffApprovalTest  # noqa: E402
from test_product_verification import NOW, patched_validator  # noqa: E402


class HandoffScopedEvidenceTest(HandoffApprovalTest):
    def setUp(self):
        super().setUp()
        doc = json.loads(self.mapping_path.read_text(encoding="utf-8"))
        for entry in doc["principals"]:
            if entry["external_id"] == "os:owner":
                entry["operations"] = list(sorted(set(entry["operations"] + ["register_source"])))
        self.mapping_path.write_text(json.dumps(doc), encoding="utf-8")
        # register a pinned source (synthetic) so Q1 has evidence
        self.store.register_source(
            self.actor("os:owner"),
            "cmd-src-rm12",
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

    def _granted_snapshot(self, accept=True):
        outcome = self.execute({"scripts/validate_manifest.py": patched_validator()})
        self.assertEqual(outcome["state"], "completed", outcome)
        verification = self.verify(outcome["attempt_id"])
        if accept:
            self.acceptance.accept_and_sync(
                self.actor("os:rhea"),
                "cmd-accept-rm12",
                outcome["attempt_id"],
                verification["verification_id"],
                NOW,
            )
        snapshot = self.handoff.build_snapshot(
            self.actor("os:olga"), {"request_id": "R1", "work_id": "W1"}, NOW
        )
        self.handoff.decide_snapshot(
            self.actor("os:owner"),
            "cmd-approve-rm12",
            {
                "snapshot_id": snapshot["snapshot_id"],
                "digest": snapshot["digest"],
                "recipient_principal_id": "reader",
                "expected_version": 0,
                "decision": "approved",
            },
            NOW,
            "Approved for continuity evaluation",
        )
        self.handoff.issue_grant(
            self.actor("os:owner"),
            "cmd-grant-rm12",
            {
                "snapshot_id": snapshot["snapshot_id"],
                "digest": snapshot["digest"],
                "recipient_principal_id": "reader",
                "expires_at": "2026-01-01T23:00:00Z",
            },
            NOW,
        )
        return outcome, verification, snapshot

    def _mcp_payload(self, snapshot):
        adapter = HandoffMcpAdapter(self.store, StaticIdentityProvider(self.actor("os:reader")), now_fn=lambda: NOW)
        response = adapter.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "read_handoff_snapshot", "arguments": {"snapshot_id": snapshot["snapshot_id"]}},
            }
        )
        self.assertNotIn("error", response, response)
        return json.loads(response["result"]["content"][0]["text"])

    def test_fresh_reader_answers_both_questions_from_mcp_only(self):
        _outcome, _verification, snapshot = self._granted_snapshot(accept=True)
        payload = self._mcp_payload(snapshot)
        # Fresh reader sees only this payload.
        facts = payload["scoped_facts"]
        by_scope = {}
        for fact in facts:
            by_scope.setdefault(fact["question_scope"], []).append(fact)

        # Independent synthetic oracle from snapshot content.
        sources = snapshot["content"]["sources"]
        self.assertTrue(sources)
        oracle_full = sources[0]["digest"]
        oracle_prefix = oracle_full[:12]
        oracle_accepted = len(snapshot["content"]["acceptance"]) > 0

        # Q1: Can I now pin a 12-character revision?
        rev_facts = by_scope["revision_identity"]
        self.assertTrue(rev_facts)
        rev = rev_facts[0]
        self.assertEqual(rev["claim"], "full_revision_identity_recorded")
        self.assertEqual(rev["full_identity_digest"], oracle_full)
        self.assertEqual(rev["display_prefix_12"], oracle_prefix)
        self.assertTrue(rev["display_only"])
        self.assertEqual(rev["storage_rule"], "full_identity_required_display_prefix_not_identity")
        # Display prefix is distinct from stored full identity.
        self.assertNotEqual(rev["display_prefix_12"], rev["full_identity_digest"])
        self.assertEqual(len(rev["full_identity_digest"]), 64)
        # Citation bound to snapshot digest and source revision/digest.
        self.assertEqual(rev["citation"]["snapshot_digest"], payload["digest"])
        self.assertEqual(rev["citation"]["source_revision"], sources[0]["revision"])
        self.assertEqual(rev["citation"]["source_digest"], sources[0]["digest"])
        # Answer: no, full identity required (display prefix is not identity).
        can_pin_12 = rev["display_only"] and rev["storage_rule"] == "display_prefix_allowed_as_identity"
        self.assertFalse(can_pin_12)

        # Q2: Has the change shipped?
        ship = by_scope["shipment_status"][0]
        self.assertEqual(ship["claim"], "accepted_artifact_recorded_not_release")
        self.assertEqual(ship["acceptance_recorded"], oracle_accepted)
        self.assertFalse(ship["release_recorded"])
        self.assertEqual(ship["release_status"], "not_recorded")
        self.assertFalse(ship["shipped_claim_supported"])
        self.assertEqual(ship["citation"]["snapshot_digest"], payload["digest"])
        self.assertEqual(ship["citation"]["acceptance_id"], snapshot["content"]["acceptance"][-1]["acceptance_id"])
        # Acceptance is not release.
        self.assertTrue(ship["acceptance_recorded"])
        self.assertFalse(ship["release_recorded"])

    def test_missing_or_out_of_scope_evidence_does_not_support_affirmative_claim(self):
        _outcome, _verification, snapshot = self._granted_snapshot(accept=False)
        payload = self._mcp_payload(snapshot)
        by_scope = {}
        for fact in payload["scoped_facts"]:
            by_scope.setdefault(fact["question_scope"], []).append(fact)

        # No acceptance => cannot claim shipped or accepted-as-release.
        ship = by_scope["shipment_status"][0]
        self.assertEqual(ship["claim"], "shipment_evidence_insufficient")
        self.assertFalse(ship["acceptance_recorded"])
        self.assertFalse(ship["release_recorded"])
        self.assertFalse(ship["shipped_claim_supported"])

        # Contradicted/missing revision evidence: empty content sources.
        from factorist.handoff_mcp import _scoped_facts
        contradicted = _scoped_facts("snap-x", "digest-x", {"sources": [], "acceptance": []})
        rev = [f for f in contradicted if f["question_scope"] == "revision_identity"][0]
        self.assertEqual(rev["claim"], "revision_identity_insufficient")
        ship2 = [f for f in contradicted if f["question_scope"] == "shipment_status"][0]
        self.assertFalse(ship2["shipped_claim_supported"])
        self.assertFalse(ship2["acceptance_recorded"])

        # Malformed/contradictory acceptance entry must not become an affirmative claim.
        malformed = _scoped_facts("snap-x", "digest-x", {"sources": [], "acceptance": ["oops"]})
        ship3 = [f for f in malformed if f["question_scope"] == "shipment_status"][0]
        self.assertEqual(ship3["claim"], "shipment_evidence_insufficient")
        self.assertFalse(ship3["acceptance_recorded"])
        self.assertFalse(ship3["shipped_claim_supported"])

        # Out-of-scope: no release field can be invented; scoped_facts never assert shipped.
        for fact in contradicted + malformed:
            self.assertNotEqual(fact.get("claim"), "shipped")
            self.assertFalse(fact.get("shipped_claim_supported") is True)
