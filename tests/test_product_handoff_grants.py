"""P12-U: expiring, revocable handoff read grants (offline tests)."""

import json
import os
import subprocess
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.handoff import HandoffService  # noqa: E402
from factorist.store import AdmissionDenied, ChangedPayload, Forbidden, InvalidPayload  # noqa: E402
from test_product_verification import NOW, VerificationTestCase, patched_validator  # noqa: E402

EXPIRES = "2026-01-01T23:00:00Z"  # within 24h of NOW (P12-RM11)


class HandoffGrantTest(VerificationTestCase):
    def setUp(self):
        super().setUp()
        doc = json.loads(self.mapping_path.read_text(encoding="utf-8"))
        doc["principals"].append(
            {
                "external_id": "os:owner",
                "principal_id": "owner",
                "kind": "human",
                "grant_id": "grant-owner",
                "operations": ["read_request", "approve_handoff"],
                "products": ["factorist"],
                "expires_at": "2030-01-01T00:00:00Z",
                "revoked": False,
            }
        )
        doc["principals"].append(
            {
                "external_id": "os:reader",
                "principal_id": "reader",
                "kind": "human",
                "grant_id": "grant-reader",
                "operations": ["read_request"],
                "products": ["factorist"],
                "expires_at": "2030-01-01T00:00:00Z",
                "revoked": False,
            }
        )
        self.mapping_path.write_text(json.dumps(doc), encoding="utf-8")
        self.handoff = HandoffService(self.store)

    def _approved_snapshot(self, accept=True):
        outcome = self.execute({"scripts/validate_manifest.py": patched_validator()})
        self.assertEqual(outcome["state"], "completed", outcome)
        verification = self.verify(outcome["attempt_id"])
        snapshot = self.handoff.build_snapshot(
            self.actor("os:olga"), {"request_id": "R1", "work_id": "W1"}, NOW
        )
        if accept:
            self.acceptance.accept_and_sync(
                self.actor("os:rhea"),
                "cmd-accept-u",
                outcome["attempt_id"],
                verification["verification_id"],
                NOW,
            )
        approval = self.handoff.decide_snapshot(
            self.actor("os:owner"),
            "cmd-handoff-approve-u",
            {
                "snapshot_id": snapshot["snapshot_id"],
                "digest": snapshot["digest"],
                "recipient_principal_id": "reader",
                "expected_version": 0,
                "decision": "approved",
            },
            NOW,
            "Approved for replacement handoff",
        )
        return outcome, verification, snapshot, approval

    def _issue(self, snapshot, command_id="cmd-grant-1", expires=EXPIRES):
        return self.handoff.issue_grant(
            self.actor("os:owner"),
            command_id,
            {
                "snapshot_id": snapshot["snapshot_id"],
                "digest": snapshot["digest"],
                "recipient_principal_id": "reader",
                "expires_at": expires,
            },
            NOW,
        )

    def test_timeline_approval_alone_denies_then_grant_allows(self):
        # Snapshot built before acceptance completes the evaluation.
        _outcome, _verification, snapshot, _approval = self._approved_snapshot(accept=False)
        # Approval alone grants nothing.
        with self.assertRaises(AdmissionDenied) as ctx:
            self.handoff.read_granted(self.actor("os:reader"), snapshot["snapshot_id"], NOW)
        self.assertEqual(ctx.exception.fields["reason"], "handoff_access_denied")
        grant = self._issue(snapshot)
        self.assertEqual(grant["recipient_principal_id"], "reader")
        read = self.handoff.read_granted(
            self.actor("os:reader"), snapshot["snapshot_id"], NOW, offset=0, limit=1
        )
        self.assertEqual(read["digest"], snapshot["digest"])
        self.assertEqual(read["page"]["total"], 1)
        self.assertEqual(read["content"]["execution"][0]["attempt_id"], _outcome["attempt_id"])
        # A different principal has no grant for this snapshot.
        with self.assertRaises(AdmissionDenied) as ctx:
            self.handoff.read_granted(self.actor("os:rhea"), snapshot["snapshot_id"], NOW)
        self.assertEqual(ctx.exception.fields["reason"], "handoff_access_denied")

    def test_exact_expiry_denies(self):
        _o, _v, snapshot, _a = self._approved_snapshot(accept=False)
        # P12-RM11: grant must be within 24h ceiling; exact expiry still denies.
        self._issue(snapshot, expires="2026-01-01T12:00:00Z")
        with self.assertRaises(AdmissionDenied) as ctx:
            self.handoff.read_granted(
                self.actor("os:reader"), snapshot["snapshot_id"], "2026-01-01T12:00:00Z"
            )
        self.assertEqual(ctx.exception.fields["reason"], "grant_expired")

    def test_evaluation_completion_ends_access(self):
        # P12-RM11 (#107): evaluation completion is independent of
        # artifact acceptance. Old behavior: acceptance ended read
        # access (reason evaluation_complete). New behavior:
        # acceptance does NOT end read access; a separate owner
        # decision (evaluation_complete) for the named reader and
        # exact snapshot ends it.
        outcome, verification, snapshot, _approval = self._approved_snapshot(accept=False)
        self._issue(snapshot)
        read = self.handoff.read_granted(self.actor("os:reader"), snapshot["snapshot_id"], NOW)
        self.assertEqual(read["digest"], snapshot["digest"])
        # Artifact acceptance does not end handoff read access.
        self.acceptance.accept_and_sync(
            self.actor("os:rhea"),
            "cmd-accept-u-complete",
            outcome["attempt_id"],
            verification["verification_id"],
            NOW,
        )
        read_after_accept = self.handoff.read_granted(
            self.actor("os:reader"), snapshot["snapshot_id"], NOW
        )
        self.assertEqual(read_after_accept["digest"], snapshot["digest"])
        # Separate owner evaluation-complete decision ends access.
        self.handoff.decide_snapshot(
            self.actor("os:owner"),
            "cmd-handoff-eval-complete",
            {
                "snapshot_id": snapshot["snapshot_id"],
                "digest": snapshot["digest"],
                "recipient_principal_id": "reader",
                "expected_version": 1,
                "decision": "evaluation_complete",
            },
            NOW,
            "Evaluation finished; close reader access",
        )
        with self.assertRaises(AdmissionDenied) as ctx:
            self.handoff.read_granted(self.actor("os:reader"), snapshot["snapshot_id"], NOW)
        self.assertEqual(ctx.exception.fields["reason"], "evaluation_complete")

    def test_revocation_and_fresh_authorization_for_regrant(self):
        _o, _v, snapshot, _a = self._approved_snapshot(accept=False)
        grant = self._issue(snapshot)
        revoked = self.handoff.revoke_grant(
            self.actor("os:owner"),
            "cmd-revoke-1",
            {"grant_row_id": grant["grant_row_id"]},
            NOW,
            "Recipient changed",
        )
        self.assertIsNotNone(revoked["revoked_at"])
        with self.assertRaises(AdmissionDenied) as ctx:
            self.handoff.read_granted(self.actor("os:reader"), snapshot["snapshot_id"], NOW)
        self.assertEqual(ctx.exception.fields["reason"], "grant_revoked")
        # Same approval cannot regrant; a fresh owner decision is required.
        with self.assertRaises(AdmissionDenied) as ctx:
            self._issue(snapshot, command_id="cmd-grant-2")
        self.assertEqual(ctx.exception.fields["reason"], "fresh_authorization_required")
        self.handoff.decide_snapshot(
            self.actor("os:owner"),
            "cmd-handoff-reapprove",
            {
                "snapshot_id": snapshot["snapshot_id"],
                "digest": snapshot["digest"],
                "recipient_principal_id": "reader",
                "expected_version": 1,
                "decision": "approved",
            },
            NOW,
            "Re-approved after revocation review",
        )
        grant2 = self._issue(snapshot, command_id="cmd-grant-3")
        self.assertNotEqual(grant2["grant_row_id"], grant["grant_row_id"])
        read = self.handoff.read_granted(self.actor("os:reader"), snapshot["snapshot_id"], NOW)
        self.assertEqual(read["grant_row_id"], grant2["grant_row_id"])

    def test_superseding_rejection_kills_parent_authority(self):
        _o, _v, snapshot, _a = self._approved_snapshot(accept=False)
        self._issue(snapshot)
        self.handoff.decide_snapshot(
            self.actor("os:owner"),
            "cmd-handoff-reject-u",
            {
                "snapshot_id": snapshot["snapshot_id"],
                "digest": snapshot["digest"],
                "recipient_principal_id": "reader",
                "expected_version": 1,
                "decision": "rejected",
            },
            NOW,
            "Scope changed; do not disclose",
        )
        with self.assertRaises(AdmissionDenied) as ctx:
            self.handoff.read_granted(self.actor("os:reader"), snapshot["snapshot_id"], NOW)
        self.assertEqual(ctx.exception.fields["reason"], "parent_authority_lost")

    def test_restart_preserves_grant_and_pagination_rechecks(self):
        _o, _v, snapshot, _a = self._approved_snapshot(accept=False)
        grant = self._issue(snapshot)
        from factorist.store import RequestStore

        self.store.close()
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        service = HandoffService(reopened)
        read = service.read_granted(self.actor("os:reader"), snapshot["snapshot_id"], NOW)
        self.assertEqual(read["grant_row_id"], grant["grant_row_id"])
        # Revoke, then a paginated second page is denied too.
        service.revoke_grant(
            self.actor("os:owner"),
            "cmd-revoke-restart",
            {"grant_row_id": grant["grant_row_id"]},
            NOW,
            "Restart revocation check",
        )
        with self.assertRaises(AdmissionDenied) as ctx:
            service.read_granted(
                self.actor("os:reader"), snapshot["snapshot_id"], NOW, offset=1, limit=1
            )
        self.assertEqual(ctx.exception.fields["reason"], "grant_revoked")

    def test_concurrent_revoke_final_state_denied(self):
        _o, _v, snapshot, _a = self._approved_snapshot(accept=False)
        grant = self._issue(snapshot)
        barrier = threading.Barrier(2)
        outcomes = []

        def do_revoke():
            from factorist.store import RequestStore

            store = RequestStore(self.db)
            try:
                barrier.wait(timeout=10)
                HandoffService(store).revoke_grant(
                    self.actor("os:owner"),
                    "cmd-revoke-race",
                    {"grant_row_id": grant["grant_row_id"]},
                    NOW,
                    "Concurrent revocation",
                )
                outcomes.append("revoked")
            finally:
                store.close()

        def do_read():
            from factorist.store import RequestStore

            store = RequestStore(self.db)
            try:
                barrier.wait(timeout=10)
                result = HandoffService(store).read_granted(
                    self.actor("os:reader"), snapshot["snapshot_id"], NOW
                )
                outcomes.append(("read", result["digest"]))
            except AdmissionDenied as exc:
                outcomes.append(("denied", exc.fields["reason"]))
            finally:
                store.close()

        threads = [threading.Thread(target=do_revoke), threading.Thread(target=do_read)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertFalse(any(t.is_alive() for t in threads))
        # Final state is deterministically denied regardless of order.
        with self.assertRaises(AdmissionDenied) as ctx:
            self.handoff.read_granted(self.actor("os:reader"), snapshot["snapshot_id"], NOW)
        self.assertEqual(ctx.exception.fields["reason"], "grant_revoked")

    def test_invalid_expiry_and_ghost_recipient_denied(self):
        _o, _v, snapshot, _a = self._approved_snapshot(accept=False)
        with self.assertRaises(AdmissionDenied) as ctx:
            self._issue(snapshot, command_id="cmd-grant-badexpiry", expires="not-a-date")
        self.assertEqual(ctx.exception.fields["reason"], "handoff_expiry_invalid")
        with self.assertRaises(AdmissionDenied) as ctx:
            self.handoff.issue_grant(
                self.actor("os:owner"),
                "cmd-grant-ghost",
                {
                    "snapshot_id": snapshot["snapshot_id"],
                    "digest": snapshot["digest"],
                    "recipient_principal_id": "ghost-principal",
                    "expires_at": EXPIRES,
                },
                NOW,
                known_recipients={"reader", "owner"},
            )
        self.assertEqual(ctx.exception.fields["reason"], "handoff_recipient_unknown")

    def test_superseding_approval_allows_replacement_grant(self):
        _o, _v, snapshot, _a = self._approved_snapshot(accept=False)
        grant1 = self._issue(snapshot)
        self.handoff.decide_snapshot(
            self.actor("os:owner"),
            "cmd-handoff-reapprove-2",
            {
                "snapshot_id": snapshot["snapshot_id"],
                "digest": snapshot["digest"],
                "recipient_principal_id": "reader",
                "expected_version": 1,
                "decision": "approved",
            },
            NOW,
            "Re-approved; replacement grant authorized",
        )
        # Old grant's parent is superseded: reads deny...
        with self.assertRaises(AdmissionDenied) as ctx:
            self.handoff.read_granted(self.actor("os:reader"), snapshot["snapshot_id"], NOW)
        self.assertEqual(ctx.exception.fields["reason"], "parent_authority_lost")
        # ...but the newer approval can issue its replacement directly.
        grant2 = self._issue(snapshot, command_id="cmd-grant-replacement")
        self.assertNotEqual(grant2["grant_row_id"], grant1["grant_row_id"])
        read = self.handoff.read_granted(self.actor("os:reader"), snapshot["snapshot_id"], NOW)
        self.assertEqual(read["grant_row_id"], grant2["grant_row_id"])

    def test_double_revoke_is_idempotent_without_new_fact(self):
        _o, _v, snapshot, _a = self._approved_snapshot(accept=False)
        grant = self._issue(snapshot)
        self.handoff.revoke_grant(
            self.actor("os:owner"), "cmd-revoke-a",
            {"grant_row_id": grant["grant_row_id"]}, NOW, "First revocation",
        )
        def revoke_facts():
            return self.store._conn.execute(
                "SELECT COUNT(*) FROM facts WHERE kind = 'handoff_grant_revoked'"
            ).fetchone()[0]
        before = revoke_facts()
        again = self.handoff.revoke_grant(
            self.actor("os:owner"), "cmd-revoke-b",
            {"grant_row_id": grant["grant_row_id"]}, NOW, "Duplicate revocation",
        )
        self.assertTrue(again["replayed"])
        self.assertEqual(revoke_facts(), before)
        # The no-op revoke still binds its command id: reusing it
        # for a different grant is a changed payload, never a
        # silent second revocation.
        self.handoff.decide_snapshot(
            self.actor("os:owner"),
            "cmd-handoff-reapprove-double",
            {
                "snapshot_id": snapshot["snapshot_id"],
                "digest": snapshot["digest"],
                "recipient_principal_id": "reader",
                "expected_version": 1,
                "decision": "approved",
            },
            NOW,
            "Fresh approval after double-revoke check",
        )
        grant2 = self._issue(snapshot, command_id="cmd-grant-after-double")
        with self.assertRaises(ChangedPayload):
            self.handoff.revoke_grant(
                self.actor("os:owner"), "cmd-revoke-b",
                {"grant_row_id": grant2["grant_row_id"]}, NOW, "Reused command id",
            )
        read = self.handoff.read_granted(self.actor("os:reader"), snapshot["snapshot_id"], NOW)
        self.assertEqual(read["grant_row_id"], grant2["grant_row_id"])

    def test_offset_without_limit_slices_execution(self):
        _o, _v, snapshot, _a = self._approved_snapshot(accept=False)
        self._issue(snapshot)
        read = self.handoff.read_granted(
            self.actor("os:reader"), snapshot["snapshot_id"], NOW, offset=1
        )
        self.assertEqual(read["page"], {"offset": 1, "limit": None, "total": 1})
        self.assertEqual(read["content"]["execution"], [])

    def test_cli_read_handoff_snapshot_smoke(self):
        _o, _v, snapshot, _a = self._approved_snapshot(accept=False)
        self._issue(snapshot, expires="2026-01-01T12:00:00Z")

        def run_cli(*args):
            env = dict(os.environ)
            env["PYTHONPATH"] = str(ROOT / "src")
            return subprocess.run(
                [
                    sys.executable, "-m", "factorist",
                    "--db", str(self.db),
                    "--mapping", str(self.mapping_path),
                    *args,
                ],
                capture_output=True, text=True, env=env,
            )

        result = run_cli(
            "--external-id", "os:reader",
            "read-handoff-snapshot",
            "--snapshot-id", snapshot["snapshot_id"],
            "--now", NOW,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertTrue(payload["ok"], payload)
        self.assertEqual(payload["digest"], snapshot["digest"])

    def test_read_with_unparseable_clock_denies_cleanly(self):
        _o, _v, snapshot, _a = self._approved_snapshot(accept=False)
        self._issue(snapshot)
        with self.assertRaises(InvalidPayload):
            self.handoff.read_granted(
                self.actor("os:reader"), snapshot["snapshot_id"], "not-a-time"
            )

    def test_non_owner_cannot_issue_grant(self):
        _o, _v, snapshot, _a = self._approved_snapshot(accept=False)
        with self.assertRaises(Forbidden):
            self.handoff.issue_grant(
                self.actor("os:rhea"),
                "cmd-grant-nonowner",
                {
                    "snapshot_id": snapshot["snapshot_id"],
                    "digest": snapshot["digest"],
                    "recipient_principal_id": "reader",
                    "expires_at": EXPIRES,
                },
                NOW,
            )


if __name__ == "__main__":
    unittest.main()
