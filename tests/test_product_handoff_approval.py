"""P12-T: owner approval of exact handoff snapshots (offline tests)."""

import hashlib
import json
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.handoff import HandoffService  # noqa: E402
from factorist.store import AdmissionDenied, ChangedPayload  # noqa: E402
from test_product_verification import NOW, VerificationTestCase, patched_validator  # noqa: E402


class HandoffApprovalTest(VerificationTestCase):
    def setUp(self):
        super().setUp()
        # Add a dedicated owner principal and give olga (a work
        # participant) the approve_handoff operation so the
        # self-approval guard is exercised against a participant
        # who otherwise holds the authority operation.
        doc = json.loads(self.mapping_path.read_text(encoding="utf-8"))
        for entry in doc["principals"]:
            if entry["external_id"] in ("os:olga", "os:vera", "os:carol") and "approve_handoff" not in entry["operations"]:
                entry["operations"].append("approve_handoff")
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

    def _snapshot(self):
        outcome = self.execute({"scripts/validate_manifest.py": patched_validator()})
        self.assertEqual(outcome["state"], "completed", outcome)
        verification = self.verify(outcome["attempt_id"])
        accepted = self.acceptance.accept_and_sync(
            self.actor("os:rhea"),
            "cmd-accept-t",
            outcome["attempt_id"],
            verification["verification_id"],
            NOW,
        )
        self.assertTrue(accepted["acceptance_id"], accepted)
        return self.handoff.build_snapshot(
            self.actor("os:olga"), {"request_id": "R1", "work_id": "W1"}, NOW
        )

    def _decide(self, snapshot, command_id="cmd-handoff-approve", actor=None, decision="approved", recipient="reader", expected_version=0, digest=None, reason="Reviewed for handoff"):
        return self.handoff.decide_snapshot(
            actor or self.actor("os:owner"),
            command_id,
            {
                "snapshot_id": snapshot["snapshot_id"],
                "digest": digest if digest is not None else snapshot["digest"],
                "recipient_principal_id": recipient,
                "expected_version": expected_version,
                "decision": decision,
            },
            NOW,
            reason,
        )

    def test_owner_preview_and_approve_binds_exact_snapshot(self):
        snapshot = self._snapshot()
        preview = self.handoff.preview_snapshot(
            self.actor("os:owner"), snapshot["snapshot_id"], NOW
        )
        self.assertEqual(preview["digest"], snapshot["digest"])
        self.assertEqual(preview["expected_version"], 0)
        decision = self._decide(snapshot)
        self.assertEqual(decision["decision"], "approved")
        self.assertEqual(decision["recipient_principal_id"], "reader")
        latest = self.store.latest_handoff_decision(self.actor("os:owner"), snapshot["snapshot_id"], NOW)
        self.assertEqual(latest["decision"], "approved")
        self.assertEqual(latest["approver_id"], "owner")
        # Approval alone creates no access grant state.
        tables = {
            row[0]
            for row in self.store._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        self.assertNotIn("handoff_grants", tables)

    def test_non_owner_preview_denied(self):
        snapshot = self._snapshot()
        from factorist.store import Forbidden

        with self.assertRaises(Forbidden):
            self.handoff.preview_snapshot(
                self.actor("os:reader"), snapshot["snapshot_id"], NOW
            )

    def test_digest_mismatch_and_stale_version_denied(self):
        snapshot = self._snapshot()
        with self.assertRaises(AdmissionDenied) as ctx:
            self._decide(snapshot, digest="0" * 64)
        self.assertEqual(ctx.exception.fields["reason"], "handoff_digest_mismatch")
        approved = self._decide(snapshot)
        self.assertEqual(approved["decision"], "approved")
        # Stale preview: expected_version 0 no longer current.
        with self.assertRaises(AdmissionDenied) as ctx:
            self._decide(snapshot, command_id="cmd-handoff-stale")
        self.assertEqual(ctx.exception.fields["reason"], "stale_version")

    def test_self_approval_by_participant_denied(self):
        snapshot = self._snapshot()
        # Olga created the snapshot and launched/verified work;
        # even holding approve_handoff she cannot approve it.
        with self.assertRaises(AdmissionDenied) as ctx:
            self._decide(snapshot, actor=self.actor("os:olga"))
        self.assertEqual(ctx.exception.fields["reason"], "self_approval")
        # Approving a handoff to oneself is also self-approval.
        with self.assertRaises(AdmissionDenied) as ctx:
            self._decide(snapshot, command_id="cmd-handoff-self", recipient="owner")
        self.assertEqual(ctx.exception.fields["reason"], "self_approval")

    def test_replay_and_conflicting_replay(self):
        snapshot = self._snapshot()
        first = self._decide(snapshot)
        replay = self._decide(snapshot)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["approval_id"], first["approval_id"])
        rows = self.store._conn.execute(
            "SELECT COUNT(*) FROM handoff_approvals"
        ).fetchone()[0]
        self.assertEqual(rows, 1)
        with self.assertRaises(ChangedPayload):
            self._decide(snapshot, decision="rejected")

    def test_rejection_supersedes_and_requires_fresh_version(self):
        snapshot = self._snapshot()
        self._decide(snapshot)
        rejected = self._decide(
            snapshot, command_id="cmd-handoff-reject", decision="rejected",
            expected_version=1, reason="Scope too broad",
        )
        self.assertEqual(rejected["decision"], "rejected")
        latest = self.store.latest_handoff_decision(self.actor("os:owner"), snapshot["snapshot_id"], NOW)
        self.assertEqual(latest["decision"], "rejected")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._decide(snapshot, command_id="cmd-handoff-stale-2", expected_version=1)
        self.assertEqual(ctx.exception.fields["reason"], "stale_version")

    def test_verifier_and_plan_creator_participants_cannot_approve(self):
        snapshot = self._snapshot()
        for external in ("os:vera", "os:carol"):
            with self.subTest(actor=external):
                with self.assertRaises(AdmissionDenied) as ctx:
                    self._decide(
                        snapshot,
                        command_id=f"cmd-handoff-participant-{external}",
                        actor=self.actor(external),
                    )
                self.assertEqual(ctx.exception.fields["reason"], "self_approval")

    def test_tampered_snapshot_digest_rejected_at_create(self):
        snapshot = self._snapshot()
        tampered = json.loads(json.dumps(snapshot["content"]))
        tampered["work"]["title"] = "Tampered title"
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.create_handoff_snapshot(
                self.actor("os:olga"), tampered, snapshot["digest"], NOW
            )
        self.assertEqual(ctx.exception.fields["reason"], "snapshot_digest_mismatch")

    def test_revoked_actor_replay_denied_before_replay(self):
        snapshot = self._snapshot()
        first = self._decide(snapshot)
        self.assertEqual(first["decision"], "approved")
        doc = json.loads(self.mapping_path.read_text(encoding="utf-8"))
        for entry in doc["principals"]:
            if entry["external_id"] == "os:owner":
                entry["revoked"] = True
        self.mapping_path.write_text(json.dumps(doc), encoding="utf-8")
        from factorist.store import GrantRevoked

        with self.assertRaises(GrantRevoked):
            self._decide(snapshot)

    def test_reason_required(self):
        snapshot = self._snapshot()
        with self.assertRaises(AdmissionDenied) as ctx:
            self._decide(snapshot, reason=" ")
        self.assertEqual(ctx.exception.fields["reason"], "handoff_reason_missing")

    def test_concurrent_decisions_one_wins(self):
        snapshot = self._snapshot()
        self._digest = snapshot["digest"]
        self._snapshot_id = snapshot["snapshot_id"]
        outcomes = []
        barrier = threading.Barrier(2)

        def decide(command_id, recipient):
            from factorist.handoff import HandoffService as _HS
            from factorist.store import RequestStore, load_mapping, resolve_principal

            store = RequestStore(self.db)
            service = _HS(store)
            actor = resolve_principal(load_mapping(self.mapping_path), "os:owner")
            payload = {
                "snapshot_id": self._snapshot_id,
                "digest": self._digest,
                "recipient_principal_id": recipient,
                "expected_version": 0,
                "decision": "approved",
            }
            barrier.wait(timeout=10)
            try:
                result = service.decide_snapshot(actor, command_id, payload, NOW, "Race review")
                outcomes.append(("ok", result["approval_id"]))
            except Exception as exc:  # noqa: BLE001 - asserted below
                outcomes.append(("denied", getattr(exc, "fields", {}).get("reason")))
            finally:
                store.close()

        threads = [
            threading.Thread(target=decide, args=("cmd-race-a", "reader")),
            threading.Thread(target=decide, args=("cmd-race-b", "reader")),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertFalse(any(t.is_alive() for t in threads))
        wins = [o for o in outcomes if o[0] == "ok"]
        losses = [o for o in outcomes if o[0] == "denied"]
        self.assertEqual(len(wins), 1, outcomes)
        self.assertEqual(len(losses), 1, outcomes)
        self.assertEqual(losses[0][1], "stale_version", outcomes)
        rows = self.store._conn.execute(
            "SELECT COUNT(*) FROM handoff_approvals"
        ).fetchone()[0]
        self.assertEqual(rows, 1)


if __name__ == "__main__":
    unittest.main()
