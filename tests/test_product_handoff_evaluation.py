"""P12-RM11: handoff evaluation expiry separated from artifact acceptance.

Offline, synthetic only. Evaluation completion is an explicit owner
decision for the named reader and exact snapshot; artifact acceptance
and implementation-grant expiry do not end read access.
"""

import json
import sqlite3
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.handoff import HandoffService  # noqa: E402
from factorist.store import AdmissionDenied, RequestStore  # noqa: E402
from test_product_handoff_approval import HandoffApprovalTest  # noqa: E402
from test_product_verification import NOW, patched_validator  # noqa: E402

ISSUED = "2026-01-01T00:00:00Z"  # == NOW
AT_24H = "2026-01-02T00:00:00Z"
AFTER_25H = "2026-01-02T01:00:00Z"


class HandoffEvaluationExpiryTest(HandoffApprovalTest):
    def _snapshot_unaccepted(self):
        outcome = self.execute({"scripts/validate_manifest.py": patched_validator()})
        self.assertEqual(outcome["state"], "completed", outcome)
        verification = self.verify(outcome["attempt_id"])
        snapshot = self.handoff.build_snapshot(
            self.actor("os:olga"), {"request_id": "R1", "work_id": "W1"}, ISSUED
        )
        approval = self.handoff.decide_snapshot(
            self.actor("os:owner"),
            "cmd-rm11-approve",
            {
                "snapshot_id": snapshot["snapshot_id"],
                "digest": snapshot["digest"],
                "recipient_principal_id": "reader",
                "expected_version": 0,
                "decision": "approved",
            },
            ISSUED,
            "Approved for evaluation handoff",
        )
        return outcome, verification, snapshot, approval

    def _issue(self, snapshot, command_id="cmd-rm11-grant", expires="2026-01-01T23:00:00Z", now=ISSUED):
        return self.handoff.issue_grant(
            self.actor("os:owner"),
            command_id,
            {
                "snapshot_id": snapshot["snapshot_id"],
                "digest": snapshot["digest"],
                "recipient_principal_id": "reader",
                "expires_at": expires,
            },
            now,
        )

    def _complete_eval(self, snapshot, command_id="cmd-rm11-complete", expected_version=1):
        return self.handoff.decide_snapshot(
            self.actor("os:owner"),
            command_id,
            {
                "snapshot_id": snapshot["snapshot_id"],
                "digest": snapshot["digest"],
                "recipient_principal_id": "reader",
                "expected_version": expected_version,
                "decision": "evaluation_complete",
            },
            ISSUED,
            "Evaluation completed for named reader",
        )

    def _expire_implementation_rights(self):
        # Expire implementation actors' mapping grants (synthetic).
        # This must not affect a separately approved read grant.
        doc = json.loads(self.mapping_path.read_text(encoding="utf-8"))
        for p in doc["principals"]:
            if p["principal_id"] in {"rhea", "olga"}:
                p["expires_at"] = "2025-01-01T00:00:00Z"
        self.mapping_path.write_text(json.dumps(doc), encoding="utf-8")

    def test_legacy_overlong_grant_denied_on_read_by_max_lifetime(self):
        _o, _v, snapshot, _a = self._snapshot_unaccepted()
        grant = self._issue(snapshot, command_id="cmd-rm11-legacy", expires="2026-01-01T23:00:00Z")
        # Simulate a pre-RM11 overlong stored expiry on an existing row.
        raw = sqlite3.connect(self.db)
        raw.execute("DROP TRIGGER IF EXISTS handoff_grants_no_update")
        raw.execute(
            "UPDATE handoff_grants SET expires_at = ? WHERE grant_row_id = ?",
            ("2026-01-03T00:00:00Z", grant["grant_row_id"]),
        )
        raw.commit(); raw.close()
        # Before 24h allowed.
        read = self.handoff.read_granted(self.actor("os:reader"), snapshot["snapshot_id"], "2026-01-01T23:59:59Z")
        self.assertEqual(read["snapshot_id"], snapshot["snapshot_id"])
        # At 24h denied even though stored expires_at is +48h.
        with self.assertRaises(AdmissionDenied) as ctx:
            self.handoff.read_granted(self.actor("os:reader"), snapshot["snapshot_id"], "2026-01-02T00:00:00Z")
        self.assertEqual(ctx.exception.fields["reason"], "grant_expired")

    def test_24h_ceiling_rejected_and_exact_boundary_denied(self):
        _o, _v, snapshot, _a = self._snapshot_unaccepted()
        # Overlong (>24h) rejected explicitly.
        with self.assertRaises(AdmissionDenied) as ctx:
            self._issue(snapshot, command_id="cmd-rm11-overlong", expires=AFTER_25H)
        self.assertEqual(ctx.exception.fields["reason"], "handoff_expiry_exceeds_max_lifetime")
        # Exactly 24h is allowed (ceiling).
        grant = self._issue(snapshot, command_id="cmd-rm11-24h", expires=AT_24H)
        self.assertEqual(grant["expires_at"].replace(".000000Z","Z"), AT_24H)
        # Read before expiry allowed.
        read = self.handoff.read_granted(self.actor("os:reader"), snapshot["snapshot_id"], "2026-01-01T23:59:59Z")
        self.assertEqual(read["snapshot_id"], snapshot["snapshot_id"])
        # Exactly at expiry denied.
        with self.assertRaises(AdmissionDenied) as ctx:
            self.handoff.read_granted(self.actor("os:reader"), snapshot["snapshot_id"], AT_24H)
        self.assertEqual(ctx.exception.fields["reason"], "grant_expired")
        # After 25h denied.
        with self.assertRaises(AdmissionDenied) as ctx:
            self.handoff.read_granted(self.actor("os:reader"), snapshot["snapshot_id"], AFTER_25H)
        self.assertEqual(ctx.exception.fields["reason"], "grant_expired")

    def test_accepted_artifact_and_expired_implementation_rights_still_readable_until_evaluation_ends(self):
        outcome, verification, snapshot, _a = self._snapshot_unaccepted()
        grant = self._issue(snapshot)
        # Accept the artifact.
        self.acceptance.accept_and_sync(
            self.actor("os:rhea"),
            "cmd-rm11-accept",
            outcome["attempt_id"],
            verification["verification_id"],
            NOW,
        )
        # Expire implementation rights (worker/owner implementation mappings).
        self._expire_implementation_rights()
        # Separately approved read grant still works.
        read = self.handoff.read_granted(self.actor("os:reader"), snapshot["snapshot_id"], "2026-01-01T12:00:00Z")
        self.assertEqual(read["grant_row_id"], grant["grant_row_id"])
        # Evaluation completion ends it.
        self._complete_eval(snapshot)
        with self.assertRaises(AdmissionDenied) as ctx:
            self.handoff.read_granted(self.actor("os:reader"), snapshot["snapshot_id"], "2026-01-01T12:00:00Z")
        self.assertEqual(ctx.exception.fields["reason"], "evaluation_complete")

    def test_revocation_reassignment_and_fresh_auth_required(self):
        _o, _v, snapshot, _a = self._snapshot_unaccepted()
        grant = self._issue(snapshot)
        # Revocation ends access.
        self.handoff.revoke_grant(
            self.actor("os:owner"), "cmd-rm11-revoke",
            {"grant_row_id": grant["grant_row_id"]}, ISSUED, "revoked for reassignment",
        )
        with self.assertRaises(AdmissionDenied) as ctx:
            self.handoff.read_granted(self.actor("os:reader"), snapshot["snapshot_id"], "2026-01-01T01:00:00Z")
        self.assertEqual(ctx.exception.fields["reason"], "grant_revoked")
        # Regrant without fresh decision denied.
        with self.assertRaises(AdmissionDenied) as ctx:
            self._issue(snapshot, command_id="cmd-rm11-regrant-stale")
        self.assertEqual(ctx.exception.fields["reason"], "fresh_authorization_required")
        # Fresh owner decision (reassignment to same reader) allows regrant.
        self.handoff.decide_snapshot(
            self.actor("os:owner"),
            "cmd-rm11-reapprove",
            {
                "snapshot_id": snapshot["snapshot_id"],
                "digest": snapshot["digest"],
                "recipient_principal_id": "reader",
                "expected_version": 1,
                "decision": "approved",
            },
            ISSUED,
            "Reassigned/reapproved after review",
        )
        grant2 = self._issue(snapshot, command_id="cmd-rm11-grant2")
        read = self.handoff.read_granted(self.actor("os:reader"), snapshot["snapshot_id"], "2026-01-01T01:00:00Z")
        self.assertEqual(read["grant_row_id"], grant2["grant_row_id"])

    def test_race_stale_replay_restart_payload_free_audit(self):
        _o, _v, snapshot, _a = self._snapshot_unaccepted()
        grant = self._issue(snapshot)
        # Concurrent revoke/read race: final state must be denied.
        barrier = threading.Barrier(2)

        def do_revoke():
            store = RequestStore(self.db)
            try:
                barrier.wait(timeout=10)
                HandoffService(store).revoke_grant(
                    self.actor("os:owner"), "cmd-rm11-race-revoke",
                    {"grant_row_id": grant["grant_row_id"]}, ISSUED, "race revoke",
                )
            finally:
                store.close()

        def do_read():
            store = RequestStore(self.db)
            try:
                barrier.wait(timeout=10)
                try:
                    HandoffService(store).read_granted(
                        self.actor("os:reader"), snapshot["snapshot_id"], "2026-01-01T01:00:00Z"
                    )
                except AdmissionDenied:
                    pass
            finally:
                store.close()

        t1, t2 = threading.Thread(target=do_revoke), threading.Thread(target=do_read)
        t1.start(); t2.start(); t1.join(30); t2.join(30)
        with self.assertRaises(AdmissionDenied) as ctx:
            self.handoff.read_granted(self.actor("os:reader"), snapshot["snapshot_id"], "2026-01-01T01:00:00Z")
        self.assertEqual(ctx.exception.fields["reason"], "grant_revoked")

        # Restart preserves denial.
        reopened = RequestStore(self.db)
        try:
            service = HandoffService(reopened)
            with self.assertRaises(AdmissionDenied) as ctx:
                service.read_granted(self.actor("os:reader"), snapshot["snapshot_id"], "2026-01-01T01:00:00Z")
            self.assertEqual(ctx.exception.fields["reason"], "grant_revoked")
            # Stale replay: same command id with different payload is rejected.
            with self.assertRaises(Exception):
                service.issue_grant(
                    self.actor("os:owner"), "cmd-rm11-grant",
                    {"snapshot_id": snapshot["snapshot_id"], "digest": snapshot["digest"],
                     "recipient_principal_id": "reader", "expires_at": "2026-01-01T12:00:00Z"},
                    ISSUED,
                )
            # Payload-free audit: audit rows carry no snapshot content.
            rows = reopened._conn.execute(
                "SELECT command_id, external_id, principal_id, code FROM audit"
            ).fetchall()
            for row in rows:
                blob = " ".join(str(row[k] or "") for k in ("command_id","external_id","principal_id","code"))
                self.assertNotIn("Keep the manifest validator stable", blob)
                self.assertNotIn("hello.txt", blob)
        finally:
            reopened.close()
