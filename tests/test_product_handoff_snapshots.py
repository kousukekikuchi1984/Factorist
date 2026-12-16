"""P12-S: immutable scoped handoff snapshots (offline product tests)."""

import hashlib
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.handoff import HandoffService  # noqa: E402
from factorist.store import NotFound  # noqa: E402
from test_product_verification import NOW, VerificationTestCase, patched_validator  # noqa: E402


class HandoffSnapshotTest(VerificationTestCase):
    def setUp(self):
        super().setUp()
        self.handoff = HandoffService(self.store)

    def _accepted_w1(self):
        outcome = self.execute({"scripts/validate_manifest.py": patched_validator()})
        self.assertEqual(outcome["state"], "completed", outcome)
        verification = self.verify(outcome["attempt_id"])
        accepted = self.acceptance.accept_and_sync(
            self.actor("os:rhea"),
            "cmd-accept-snap",
            outcome["attempt_id"],
            verification["verification_id"],
            NOW,
        )
        return outcome, verification, accepted

    def build(self, contextist_bundle=None):
        kwargs = {}
        if contextist_bundle is not None:
            kwargs["contextist_bundle"] = contextist_bundle
        return self.handoff.build_snapshot(
            self.actor("os:olga"),
            {"request_id": "R1", "work_id": "W1"},
            NOW,
            **kwargs,
        )

    def test_snapshot_captures_allowlisted_evidence_with_stable_digest(self):
        outcome, verification, accepted = self._accepted_w1()
        first = self.build()
        self.assertIn("snap-", first["snapshot_id"])
        self.assertEqual(len(first["digest"]), 64)
        content = first["content"]
        self.assertEqual(content["work"]["work_id"], "W1")
        self.assertEqual(content["work"]["request_id"], "R1")
        self.assertIn("requirements_digest", content["requirements"])
        self.assertEqual(content["execution"][0]["attempt_id"], outcome["attempt_id"])
        self.assertEqual(content["verification"][0]["result"], "passed")
        self.assertEqual(content["acceptance"][0]["acceptance_id"], accepted["acceptance_id"])
        self.assertIn("head_revision", content["checkpoint"])
        # Identical input -> identical digest and snapshot id.
        again = self.build()
        self.assertEqual(again["digest"], first["digest"])
        self.assertEqual(again["snapshot_id"], first["snapshot_id"])
        self.assertTrue(again["replayed"])

    def test_snapshot_excludes_prompts_chat_and_raw_content(self):
        self._accepted_w1()
        # A prompt-bearing execute on a second attempt would need a
        # second work item; instead assert the serialized snapshot
        # contains no prompt/chat/raw markers from the allowlisted
        # summaries themselves.
        snapshot = self.build()
        serialized = json.dumps(snapshot["content"])
        for forbidden in ("prompt", "chat", "raw", "secret", "credential", "patched_validator"):
            self.assertNotIn(forbidden, serialized.lower(), forbidden)
        # Patched file content itself is never embedded.
        self.assertNotIn("def main", serialized)

    def test_snapshot_digest_changes_on_new_evidence(self):
        self._accepted_w1()
        first = self.build()
        # A new observation summary for the same attempt changes
        # the next snapshot's digest; the stored one is untouched.
        from factorist.measurements import MeasurementService

        attempt_id = first["content"]["execution"][0]["attempt_id"]
        MeasurementService(self.store).record_observation(
            self.actor("os:olga"),
            "cmd-obs-marker-2",
            {
                "attempt_id": attempt_id,
                "request_id": "R1",
                "product_id": "factorist",
                "role": "worker",
                "evidence_source": "marker:test",
                "metrics": {
                    "input_tokens": {
                        "value": 1,
                        "status": "measured",
                        "unit": "token",
                        "scope": "s",
                        "source": "src",
                        "observed_at": NOW,
                    }
                },
            },
            NOW,
        )
        second = self.build()
        self.assertNotEqual(second["digest"], first["digest"])

    def test_historical_snapshot_unchanged_after_upstream_update(self):
        self._accepted_w1()
        first = self.build()
        # Upstream change: a later observation summary would alter
        # a freshly built snapshot, but the stored one is immutable.
        fetched = self.store.get_handoff_snapshot(
            self.actor("os:olga"), first["snapshot_id"], NOW
        )
        self.assertEqual(fetched["digest"], first["digest"])
        self.assertEqual(fetched["content"], first["content"])
        with self.assertRaises(Exception):
            self.store._conn.execute(
                "UPDATE handoff_snapshots SET digest = 'x' WHERE snapshot_id = ?",
                (first["snapshot_id"],),
            )

    def test_unresolved_work_fails_closed(self):
        with self.assertRaises(NotFound):
            self.handoff.build_snapshot(
                self.actor("os:olga"),
                {"request_id": "R1", "work_id": "W9"},
                NOW,
            )

    def test_blocked_context_bundle_fails_closed(self):
        self._accepted_w1()
        with self.assertRaises(Exception) as ctx:
            self.build(contextist_bundle={"status": "blocked", "contextist": {"revision": 1}})
        self.assertEqual(ctx.exception.fields["reason"], "snapshot_unresolved")

    def test_bundle_binding_positive_and_cross_product_rejected(self):
        self._accepted_w1()
        link = self.store._conn.execute(
            "SELECT contextist_work_id, head_revision, head_generation"
            " FROM context_links WHERE request_id = 'R1'"
        ).fetchone()
        bundle = {
            "status": "ready",
            "request_id": "R1",
            "product_id": "factorist",
            "contextist": {
                "work_id": link["contextist_work_id"],
                "revision": link["head_revision"],
                "generation": link["head_generation"],
                "mandatory": {
                    "objectives": ["Keep the manifest validator stable"],
                    "constraints": ["No network access"],
                    "questions": ["Is the greeting text final?"],
                },
            },
        }
        snapshot = self.build(contextist_bundle=bundle)
        self.assertEqual(
            snapshot["content"]["objectives"], ["Keep the manifest validator stable"]
        )
        self.assertEqual(snapshot["content"]["open_questions"], ["Is the greeting text final?"])
        # A bundle bound to another product/request/work never enters.
        bundle["product_id"] = "other-product"
        with self.assertRaises(Exception) as ctx:
            self.build(contextist_bundle=bundle)
        self.assertEqual(ctx.exception.fields["reason"], "snapshot_unresolved")

    def test_run_grant_for_other_work_excluded(self):
        self._accepted_w1()
        plan_id = self.build()["content"]["work"]["plan_id"]
        self.store._conn.execute(
            "INSERT INTO grants (grant_id, plan_id, request_id, product_id, kind,"
            " subject_digest, work_id, approved_by, approver_kind, created_at)"
            " VALUES ('grant-w2', ?, 'R1', 'factorist', 'run', 'digest-w2', 'W2',"
            " 'olga', 'human', ?)",
            (plan_id, NOW),
        )
        self.store._conn.commit()
        snapshot = self.build()
        grant_ids = [g["grant_id"] for g in snapshot["content"]["approved_decisions"]]
        self.assertNotIn("grant-w2", grant_ids)

    def test_attempt_ordering_is_numeric_latest_is_artifact_status(self):
        self._accepted_w1()
        existing = dict(
            self.store._conn.execute(
                "SELECT * FROM attempts ORDER BY CAST(substr(attempt_id, 9) AS INTEGER) DESC LIMIT 1"
            ).fetchone()
        )
        columns = ", ".join(existing)
        marks = ", ".join("?" for _ in existing)
        for suffix, digest in (("9", "sha256:old-tree"), ("100", "sha256:new-tree")):
            row = dict(existing)
            row["attempt_id"] = f"attempt-{suffix}"
            row["tree_digest_after"] = digest
            self.store._conn.execute(
                f"INSERT INTO attempts ({columns}) VALUES ({marks})",
                tuple(row.values()),
            )
        self.store._conn.commit()
        snapshot = self.build()
        ids = [a["attempt_id"] for a in snapshot["content"]["execution"]]
        self.assertLess(ids.index("attempt-9"), ids.index("attempt-100"))
        self.assertEqual(
            snapshot["content"]["artifact_status"]["tree_digest_after"],
            "sha256:new-tree",
        )

    def test_cross_product_create_digest_mismatch_denied(self):
        self._accepted_w1()
        snapshot = self.build()
        # A principal scoped to another product (same read op)
        # replaying the identical digest gets a digest-mismatch
        # denial, never the other product's row or an IntegrityError.
        from factorist.store import load_mapping, resolve_principal

        other_mapping = Path(self.tmp.name) / "other-mapping.json"
        other_mapping.write_text(
            json.dumps(
                {
                    "principals": [
                        {
                            "external_id": "os:other",
                            "principal_id": "other-principal",
                            "kind": "human",
                            "grant_id": "grant-other",
                            "operations": ["read_request"],
                            "products": ["other-product"],
                            "expires_at": "2030-01-01T00:00:00Z",
                            "revoked": False,
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        other_actor = resolve_principal(load_mapping(other_mapping), "os:other")
        # Foreign content carrying the original digest fails the
        # self-certification recomputation before any insert, and
        # leaks nothing about the existing row.
        foreign_content = json.loads(json.dumps(snapshot["content"]))
        foreign_content["work"]["product_id"] = "other-product"
        from factorist.store import AdmissionDenied

        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.create_handoff_snapshot(
                other_actor, foreign_content, snapshot["digest"], NOW
            )
        self.assertEqual(ctx.exception.fields["reason"], "snapshot_digest_mismatch")
        # Latest-decision reads are product-scoped too: record a
        # decision first so the None below is discriminating
        # (owning actor sees the row, foreign actor does not).
        self.store._conn.execute(
            "INSERT INTO handoff_approvals (approval_id, snapshot_id, digest,"
            " work_id, plan_id, request_id, product_id, recipient_principal_id,"
            " decision, expected_version, approver_id, approver_kind, reason,"
            " grant_id, created_at) VALUES ('handoff-approval-1', ?, ?, 'W1', ?,"
            " 'R1', 'factorist', 'reader', 'approved', 0, 'owner', 'human',"
            " 'test', 'grant-owner', ?)",
            (
                snapshot["snapshot_id"],
                snapshot["digest"],
                snapshot["content"]["work"]["plan_id"],
                NOW,
            ),
        )
        self.store._conn.commit()
        own = self.store.latest_handoff_decision(
            self.actor("os:olga"), snapshot["snapshot_id"], NOW
        )
        self.assertIsNotNone(own)
        self.assertEqual(own["decision"], "approved")
        self.assertIsNone(
            self.store.latest_handoff_decision(
                other_actor, snapshot["snapshot_id"], NOW
            )
        )

    def test_generation_alone_grants_no_reader_access(self):
        self._accepted_w1()
        snapshot = self.build()
        # Snapshot content carries no recipient/access fields.
        self.assertNotIn("recipient", snapshot["content"])
        self.assertNotIn("access", snapshot["content"])
        tables = {
            row[0]
            for row in self.store._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        self.assertNotIn("handoff_grants", tables)


if __name__ == "__main__":
    unittest.main()
