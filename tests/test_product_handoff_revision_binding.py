"""P12-RM10: exact revision/generation binding for handoff snapshots.

Offline, synthetic only. A bundle from a different revision (even
identical text) must fail; after an authorized source update a new
snapshot has a distinct digest and needs a fresh owner decision.
"""

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.store import AdmissionDenied  # noqa: E402
from test_product_handoff_approval import HandoffApprovalTest  # noqa: E402
from test_product_verification import NOW  # noqa: E402


class HandoffRevisionBindingTest(HandoffApprovalTest):
    def _link(self):
        return self.store._conn.execute(
            "SELECT contextist_work_id, head_revision, head_generation"
            " FROM context_links WHERE request_id = 'R1'"
        ).fetchone()

    def _bundle(self, revision_delta=0, generation_delta=0, omit_generation=False):
        link = self._link()
        contextist = {
            "work_id": link["contextist_work_id"],
            "revision": int(link["head_revision"]) + revision_delta,
            "mandatory": {
                "objectives": ["Keep the manifest validator stable"],
                "constraints": ["No network access"],
                "questions": ["Is the greeting text final?"],
            },
        }
        if not omit_generation:
            contextist["generation"] = int(link["head_generation"]) + generation_delta
        return {
            "status": "ready",
            "request_id": "R1",
            "product_id": "factorist",
            "contextist": contextist,
        }

    def _build(self, bundle):
        return self.handoff.build_snapshot(
            self.actor("os:olga"), {"request_id": "R1", "work_id": "W1"}, NOW,
            contextist_bundle=bundle,
        )

    def _bump_link(self):
        raw = sqlite3.connect(self.db)
        raw.execute("DROP TRIGGER IF EXISTS context_links_no_update")
        raw.execute(
            "UPDATE context_links SET head_revision = head_revision + 1,"
            " head_generation = head_generation + 1 WHERE request_id = 'R1'"
        )
        raw.commit()
        raw.close()

    def test_newer_identical_bundle_rejected(self):
        self._snapshot()
        with self.assertRaises(AdmissionDenied) as ctx:
            self._build(self._bundle(revision_delta=1))
        self.assertEqual(ctx.exception.fields["reason"], "snapshot_unresolved")
        with self.assertRaises(AdmissionDenied):
            self._build(self._bundle(generation_delta=1))
        with self.assertRaises(AdmissionDenied):
            self._build(self._bundle(omit_generation=True))
        with self.assertRaises(AdmissionDenied):
            self._build(self._bundle(revision_delta=-1))

    def test_exact_bundle_identity_recorded_in_digest(self):
        self._snapshot()
        snap = self._build(self._bundle())
        identity = snap["content"]["contextist_bundle"]
        link = self._link()
        self.assertEqual(identity["revision"], int(link["head_revision"]))
        self.assertEqual(identity["generation"], int(link["head_generation"]))
        preview = self.handoff.preview_snapshot(
            self.actor("os:owner"), snap["snapshot_id"], NOW
        )
        self.assertEqual(preview["contextist_bundle"], identity)

    def test_source_update_distinct_digest_and_regeneration_needs_new_approval(self):
        self._snapshot()
        first = self._build(self._bundle())
        self._decide(first, command_id="cmd-rm10-approve-1")
        self._bump_link()
        second = self._build(self._bundle())
        self.assertNotEqual(second["digest"], first["digest"])
        self.assertNotEqual(second["snapshot_id"], first["snapshot_id"])
        # Historical snapshot is unchanged.
        fetched = self.store.get_handoff_snapshot(
            self.actor("os:olga"), first["snapshot_id"], NOW
        )
        self.assertEqual(fetched["digest"], first["digest"])
        # Approval of the first snapshot does not carry to the regeneration.
        with self.assertRaises(AdmissionDenied):
            self.handoff.issue_grant(
                self.actor("os:owner"), "cmd-rm10-grant-stale",
                {
                    "snapshot_id": second["snapshot_id"],
                    "digest": second["digest"],
                    "recipient_principal_id": "reader",
                    "expires_at": "2026-01-02T00:00:00Z",
                },
                NOW,
            )
        # Deciding the new snapshot with the old digest fails closed.
        with self.assertRaises(AdmissionDenied) as ctx:
            self._decide(second, command_id="cmd-rm10-approve-stale", digest=first["digest"])
        self.assertEqual(ctx.exception.fields["reason"], "handoff_digest_mismatch")
        # Fresh decision on the exact new snapshot then allows a grant.
        self._decide(second, command_id="cmd-rm10-approve-2")
        grant = self.handoff.issue_grant(
            self.actor("os:owner"), "cmd-rm10-grant-2",
            {
                "snapshot_id": second["snapshot_id"],
                "digest": second["digest"],
                "recipient_principal_id": "reader",
                "expires_at": "2026-01-02T00:00:00Z",
            },
            NOW,
        )
        self.assertTrue(grant["grant_row_id"], grant)
        # Note: granted reads after artifact acceptance are governed
        # by the evaluation-expiry separation in P12-RM11 (#107).
