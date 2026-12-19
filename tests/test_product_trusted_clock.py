"""P12-RM03-F: synthetic overrides confined; trusted clock fresh at launch.

Offline, synthetic only. Default service clock is live UTC (never the
frozen caller timestamp); deterministic caller-now reuse requires
explicit synthetic_clock=True; invalid/absent clock readings deny at
the launch boundary with stable reasons and zero launches.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.execution import ExecutionService  # noqa: E402
from factorist.store import AdmissionDenied  # noqa: E402
from test_product_freshness_launch import FreshnessLaunchBoundaryTest, SequenceClock  # noqa: E402
from test_product_verification import NOW  # noqa: E402


class TrustedClockSeparationTest(FreshnessLaunchBoundaryTest):
    def _default_service(self):
        return ExecutionService(
            self.store, self.fake, self.target, self.adapter_path,
            Path(self.tmp.name) / "workspaces-rm03f-default",
            max_snapshot_age_seconds=3600,
        )

    def test_default_clock_is_live_not_caller_timestamp(self):
        service = self._default_service()
        reading = service._launch_now("2000-01-01T00:00:00Z")
        # Live UTC reading (real clock), not the frozen 2000 caller time.
        self.assertNotEqual(reading, "2000-01-01T00:00:00Z")
        text = reading.isoformat() if hasattr(reading, "isoformat") else str(reading)
        self.assertTrue(text.startswith("20"), text)
        self.assertGreaterEqual(int(text[:4]), 2024)

    def test_synthetic_clock_reuses_caller_now_explicitly(self):
        service = ExecutionService(
            self.store, self.fake, self.target, self.adapter_path,
            Path(self.tmp.name) / "workspaces-rm03f-synth",
            max_snapshot_age_seconds=3600, synthetic_clock=True,
        )
        self.assertEqual(service._launch_now(NOW), NOW)

    def test_invalid_clock_at_launch_holds_zero_launches(self):
        service = self._service_with_clock(SequenceClock([NOW, "not-a-time"]))
        outcome = service.execute(
            self.actor(), "cmd-exec-rm03f-invalid", self.execute_payload(), NOW
        )
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("admission_time_invalid", outcome["hold_reasons"])
        self.assertEqual(outcome["launches"], 0)
        self.assertEqual(outcome["internal_calls"], 0)
        self.assertEqual(self.launches(), 0)
        # Replay preserves the zero-launch outcome.
        replayed = service.execute(
            self.actor(), "cmd-exec-rm03f-invalid", self.execute_payload(), NOW
        )
        self.assertTrue(replayed.get("replayed"), replayed)
        self.assertEqual(replayed["launches"], 0)

    def test_absent_clock_at_launch_holds_zero_launches(self):
        service = self._service_with_clock(SequenceClock([NOW, None]))
        outcome = service.execute(
            self.actor(), "cmd-exec-rm03f-absent", self.execute_payload(), NOW
        )
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("admission_time_invalid", outcome["hold_reasons"])
        self.assertEqual(self.launches(), 0)

    def test_future_observation_denied_before_launch(self):
        service = self._service_with_clock(lambda: NOW)
        payload = self.execute_payload()
        payload["freshness_evidence"]["evaluated_at"] = 1767229200  # 01:00 > clock 00:00
        with self.assertRaises(AdmissionDenied) as ctx:
            service.execute(self.actor(), "cmd-exec-rm03f-future", payload, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "future_evaluation")
        self.assertEqual(self.launches(), 0)
