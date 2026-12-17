"""P12-RM03: freshness rechecked at the actual launch boundary.

Offline tests over synthetic principals with an injected
trusted clock. Workspace preparation advances the synthetic
clock past the evidence expiry; the launch-boundary recheck
must deny with zero launches, classify the prepared attempt
held with durable no-launch proof, and leave the reservation
outstanding until an authorized never_started reconciliation
releases it exactly once. Boundary equality cases and the CLI
--now path are exercised as well.
"""

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.execution import ExecutionService  # noqa: E402
from factorist.store import AdmissionDenied, RequestStore  # noqa: E402
from test_product_execution import ExecutionTestCase  # noqa: E402
from test_product_verification import NOW  # noqa: E402


class SequenceClock:
    """Trusted clock advancing across calls: early gate reads the
    first value, the launch-boundary recheck the later one."""

    def __init__(self, values):
        self._values = list(values)
        self.calls = 0

    def __call__(self):
        value = self._values[min(self.calls, len(self._values) - 1)]
        self.calls += 1
        return value


class FreshnessLaunchBoundaryTest(ExecutionTestCase):
    def _service_with_clock(self, clock):
        fn = clock if callable(clock) else (lambda: clock)
        return ExecutionService(
            self.store,
            self.fake,
            self.target,
            self.adapter_path,
            Path(self.tmp.name) / "workspaces-rm03",
            max_snapshot_age_seconds=3600,
            trusted_now_fn=fn,
        )

    def test_clock_advancing_during_preparation_denies_at_launch(self):
        # Early gate passes at NOW (2026-01-01T00:00Z == epoch
        # 1767225600, age 600s, expiry 1767228600); the trusted
        # clock advances past expiry during preparation.
        service = self._service_with_clock(
            SequenceClock([NOW, "2026-01-01T00:50:00Z"])
        )
        outcome = service.execute(
            self.actor(), "cmd-exec-launch-stale", self.execute_payload(), NOW
        )
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertTrue(outcome.get("freshness_denied_at_launch"), outcome)
        self.assertIn("availability_expired_by_admission", outcome["hold_reasons"])
        self.assertEqual(outcome["launches"], 0)
        self.assertEqual(self.launches(), 0)
        self.assertIsNone(outcome["receipt_status"])
        self.assertIsNone(outcome["dispatcher_exit"])
        # Prepared attempt exists with durable no-launch proof and
        # the reservation/intent stay outstanding (no release yet).
        attempt = self.store.find_attempt_by_work(self.plan_id, "W1")
        self.assertIsNotNone(attempt)
        self.assertEqual(attempt["state"], "held")
        intent = self.store.get_intent_by_admission(
            self.admission_result["admission_id"]
        )
        self.assertNotIn(intent["state"], ("released", "completed"))

    def test_exact_expiry_equality_boundaries_at_launch(self):
        # Fixture: evaluated 1767225000, expiry 1767228600 (3600s).
        # At exactly expiry: expired_by_admission (<=). One second
        # before: passes the launch recheck and launches.
        before_service = self._service_with_clock(
            SequenceClock([NOW, "2026-01-01T00:49:59Z"])
        )
        outcome = before_service.execute(
            self.actor(), "cmd-exec-boundary-before", self.execute_payload(), NOW
        )
        self.assertEqual(outcome["state"], "completed", outcome)
        self.assertEqual(self.launches(), 1)

    def test_reservation_released_once_only_with_no_start_proof(self):
        service = self._service_with_clock(
            SequenceClock([NOW, "2026-01-01T00:50:00Z"])
        )
        outcome = service.execute(
            self.actor(), "cmd-exec-release-proof", self.execute_payload(), NOW
        )
        self.assertEqual(outcome["state"], "held", outcome)
        attempt_id = outcome["attempt_id"]
        # Reconcile as never_started with the inspection proof:
        # draft inspection first (launches attested from the
        # durable record), then a recorded inspection.
        draft = self.service.inspect_attempt_draft(
            self.actor(), attempt_id, NOW
        )
        self.assertEqual(draft["inspection"]["changed_paths"], [], draft)
        self.assertFalse(draft["inspection"]["report_present"], draft)
        self.service.request_stop(
            self.actor(), "cmd-stop-rm03", attempt_id, NOW
        )
        self.service.confirm_containment(
            self.actor(), "cmd-contain-rm03", attempt_id, True, NOW
        )
        # Launches are operator-attested in the recorded
        # inspection (draft intentionally carries no count).
        self.service.record_inspection(
            self.actor(), "cmd-inspect-rm03", attempt_id,
            {**draft["inspection"], "launches": 0, "external_effects_checked": True},
            NOW,
        )
        reconciled = self.service.reconcile(
            self.actor(), "cmd-reconcile-rm03-release",
            attempt_id, "never_started", NOW,
        )
        self.assertEqual(reconciled["disposition"], "never_started")
        intent = self.store.get_intent_by_admission(
            self.admission_result["admission_id"]
        )
        self.assertEqual(intent["state"], "released")
        # A second reconcile (even an identical replay) cannot
        # move state again: prerequisites report already_reconciled
        # and the intent stays released exactly once.
        from factorist.store import PrerequisiteMissing

        with self.assertRaises(PrerequisiteMissing) as ctx:
            self.service.reconcile(
                self.actor(), "cmd-reconcile-rm03-release",
                attempt_id, "never_started", NOW,
            )
        self.assertEqual(ctx.exception.fields.get("missing"), "already_reconciled")
        intent = self.store.get_intent_by_admission(
            self.admission_result["admission_id"]
        )
        self.assertEqual(intent["state"], "released")
        self.assertEqual(self.launches(), 0)

    def test_cli_execute_with_now_override_denies_after_preparation(self):
        # CLI path: fake Delegist binary + fake adapter, trusted
        # --now past expiry. The early gate uses --now too, so the
        # same stable reason surfaces and nothing launches.
        root = Path(self.tmp.name)
        fake_delegist = root / "fake-delegist-rm03"
        fake_delegist.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_delegist.chmod(0o755)
        payload = self.execute_payload()
        payload_file = root / "execute-rm03.json"
        payload_file.write_text(json.dumps(payload), encoding="utf-8")
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "src")
        result = subprocess.run(
            [
                sys.executable, "-m", "factorist",
                "--db", str(self.db), "--mapping", str(self.mapping_path),
                "--external-id", "os:olga",
                "execute-attempt",
                "--command-id", "cmd-exec-cli-rm03",
                "--payload-file", str(payload_file),
                "--delegist-bin", str(fake_delegist),
                "--target-root", str(self.target),
                "--adapter-executable", str(self.adapter_path),
                "--workspaces-root", str(root / "workspaces-cli-rm03"),
                "--max-snapshot-age-seconds", "3600",
                "--now", "2026-01-01T00:50:00Z",
            ],
            capture_output=True, text=True, env=env,
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("availability_expired_by_admission", result.stdout)
        self.assertEqual(self.launches(), 0)

    def test_invalid_trusted_clock_string_denies_cleanly(self):
        service = self._service_with_clock("not-a-time")
        with self.assertRaises(AdmissionDenied) as ctx:
            service.execute(
                self.actor(), "cmd-exec-badclock", self.execute_payload(), NOW
            )
        self.assertEqual(
            ctx.exception.fields["reason"], "admission_time_invalid"
        )
        self.assertEqual(self.launches(), 0)


if __name__ == "__main__":
    unittest.main()
