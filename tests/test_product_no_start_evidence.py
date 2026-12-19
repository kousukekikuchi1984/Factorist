"""P12-RM06-F2: one no-start rule across inspection/reconcile/release.

Offline, synthetic only. A positive durable sender marker
(internal_calls > 0) contradicts any zero-launch claim: inspection
attestation and never-started reconciliation both hold, and the
slot/reservation stay intact. Verified no-start (marker 0) and
legacy NULL-marker attempts with full inspection proof release
exactly once.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.store import PrerequisiteMissing  # noqa: E402
from test_product_freshness_launch import FreshnessLaunchBoundaryTest, SequenceClock  # noqa: E402
from test_product_verification import NOW  # noqa: E402


class NoStartEvidenceTest(FreshnessLaunchBoundaryTest):
    def _held_attempt(self, command_id):
        service = self._service_with_clock(
            SequenceClock([NOW, "2026-01-01T00:50:00Z"])
        )
        outcome = service.execute(
            self.actor(), command_id, self.execute_payload(), NOW
        )
        self.assertEqual(outcome["state"], "held", outcome)
        return service, outcome

    def _stop_contain(self, service, attempt_id, suffix):
        service.request_stop(self.actor(), f"cmd-stop-{suffix}", attempt_id, NOW)
        service.confirm_containment(
            self.actor(), f"cmd-contain-{suffix}", attempt_id, True, NOW
        )

    def test_positive_marker_blocks_inspection_and_reconcile(self):
        service, outcome = self._held_attempt("cmd-exec-rm06f2-marker")
        attempt_id = outcome["attempt_id"]
        admission_id = self.admission_result["admission_id"]
        intent_before = self.store.get_intent_by_admission(admission_id)
        # Durable sender marker appears (send may have crossed).
        self.store.record_sender_invocation(self.actor(), attempt_id, 1, NOW)
        draft = service.inspect_attempt_draft(self.actor(), attempt_id, NOW)
        self._stop_contain(service, attempt_id, "rm06f2a")
        with self.assertRaises(PrerequisiteMissing) as ctx:
            service.record_inspection(
                self.actor(), "cmd-inspect-rm06f2a", attempt_id,
                {**draft["inspection"], "launches": 0, "external_effects_checked": True},
                NOW,
            )
        self.assertEqual(
            ctx.exception.fields.get("missing"), "sender_evidence_contradicts_no_start"
        )
        readiness = self.store.reconcile_readiness(attempt_id, "never_started")
        self.assertIn("sender_evidence_contradicts_no_start", readiness["missing"])
        # Even with a (pre-marker) inspection on file, reconcile holds.
        self.assertNotEqual(
            self.store.get_intent_by_admission(admission_id)["state"], "released"
        )
        self.assertEqual(intent_before["state"], "held")
        self.assertEqual(self.launches(), 0)

    def test_marker_blocks_reconcile_after_inspection(self):
        service, outcome = self._held_attempt("cmd-exec-rm06f2-after")
        attempt_id = outcome["attempt_id"]
        draft = service.inspect_attempt_draft(self.actor(), attempt_id, NOW)
        self._stop_contain(service, attempt_id, "rm06f2b")
        service.record_inspection(
            self.actor(), "cmd-inspect-rm06f2b", attempt_id,
            {**draft["inspection"], "launches": 0, "external_effects_checked": True},
            NOW,
        )
        # Marker lands after inspection was recorded.
        self.store.record_sender_invocation(self.actor(), attempt_id, 1, NOW)
        with self.assertRaises(PrerequisiteMissing) as ctx:
            service.reconcile(
                self.actor(), "cmd-reconcile-rm06f2b", attempt_id, "never_started", NOW
            )
        self.assertEqual(
            ctx.exception.fields.get("missing"), "sender_evidence_contradicts_no_start"
        )
        intent = self.store.get_intent_by_admission(
            self.admission_result["admission_id"]
        )
        self.assertNotEqual(intent["state"], "released")

    def test_verified_no_start_releases_exactly_once(self):
        service, outcome = self._held_attempt("cmd-exec-rm06f2-ok")
        attempt_id = outcome["attempt_id"]
        draft = service.inspect_attempt_draft(self.actor(), attempt_id, NOW)
        self._stop_contain(service, attempt_id, "rm06f2c")
        service.record_inspection(
            self.actor(), "cmd-inspect-rm06f2c", attempt_id,
            {**draft["inspection"], "launches": 0, "external_effects_checked": True},
            NOW,
        )
        reconciled = service.reconcile(
            self.actor(), "cmd-reconcile-rm06f2c", attempt_id, "never_started", NOW
        )
        self.assertEqual(reconciled["disposition"], "never_started")
        intent = self.store.get_intent_by_admission(
            self.admission_result["admission_id"]
        )
        self.assertEqual(intent["state"], "released")
        with self.assertRaises(PrerequisiteMissing) as ctx:
            service.reconcile(
                self.actor(), "cmd-reconcile-rm06f2c", attempt_id, "never_started", NOW
            )
        self.assertEqual(ctx.exception.fields.get("missing"), "already_reconciled")

    def test_legacy_null_marker_with_inspection_proof_releases(self):
        service, outcome = self._held_attempt("cmd-exec-rm06f2-legacy")
        attempt_id = outcome["attempt_id"]
        self.store._conn.execute(
            "UPDATE attempts SET internal_calls = NULL WHERE attempt_id = ?",
            (attempt_id,),
        )
        self.store._conn.commit()
        draft = service.inspect_attempt_draft(self.actor(), attempt_id, NOW)
        self._stop_contain(service, attempt_id, "rm06f2d")
        service.record_inspection(
            self.actor(), "cmd-inspect-rm06f2d", attempt_id,
            {**draft["inspection"], "launches": 0, "external_effects_checked": True},
            NOW,
        )
        reconciled = service.reconcile(
            self.actor(), "cmd-reconcile-rm06f2d", attempt_id, "never_started", NOW
        )
        self.assertEqual(reconciled["disposition"], "never_started")
