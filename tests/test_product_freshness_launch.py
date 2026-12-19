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

    def test_one_second_after_expiry_denied_at_launch(self):
        service = self._service_with_clock(
            SequenceClock([NOW, "2026-01-01T00:50:01Z"])
        )
        outcome = service.execute(
            self.actor(), "cmd-exec-after-expiry", self.execute_payload(), NOW
        )
        self.assertEqual(outcome["state"], "held", outcome)
        # One second past expiry also exceeds the 3600s age bound:
        # stale_snapshot is the first precedence reason.
        self.assertIn("stale_snapshot", outcome["hold_reasons"])
        self.assertEqual(outcome["launches"], 0)
        self.assertEqual(self.launches(), 0)

    def test_non_callable_trusted_clock_rejected(self):
        with self.assertRaises(ValueError):
            ExecutionService(
                self.store, self.fake, self.target, self.adapter_path,
                Path(self.tmp.name) / "workspaces-badclock",
                trusted_now_fn=NOW,
            )

    def test_replayed_held_command_reports_zero_launches(self):
        service = self._service_with_clock(
            SequenceClock([NOW, "2026-01-01T00:50:00Z"])
        )
        first = service.execute(
            self.actor(), "cmd-exec-replay-rm03", self.execute_payload(), NOW
        )
        self.assertEqual(first["state"], "held", first)
        replayed = service.execute(
            self.actor(), "cmd-exec-replay-rm03", self.execute_payload(), NOW
        )
        self.assertTrue(replayed.get("replayed"), replayed)
        self.assertEqual(replayed["launches"], 0)
        self.assertEqual(self.launches(), 0)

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
                "--synthetic",
                "--now", "2026-01-01T00:50:00Z",
            ],
            capture_output=True, text=True, env=env,
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("availability_expired_by_admission", result.stdout)
        self.assertEqual(self.launches(), 0)

    def test_cli_now_without_synthetic_rejected(self):
        # P12-RM03-F: deterministic --now is confined to explicit
        # synthetic operation; without --synthetic the CLI refuses
        # before any launch decision.
        root = Path(self.tmp.name)
        fake_delegist = root / "fake-delegist-rm03f"
        fake_delegist.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_delegist.chmod(0o755)
        payload_file = root / "execute-rm03f.json"
        payload_file.write_text(json.dumps(self.execute_payload()), encoding="utf-8")
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "src")
        result = subprocess.run(
            [
                sys.executable, "-m", "factorist",
                "--db", str(self.db), "--mapping", str(self.mapping_path),
                "--external-id", "os:olga",
                "execute-attempt",
                "--command-id", "cmd-exec-cli-rm03f",
                "--payload-file", str(payload_file),
                "--delegist-bin", str(fake_delegist),
                "--target-root", str(self.target),
                "--adapter-executable", str(self.adapter_path),
                "--workspaces-root", str(root / "workspaces-cli-rm03f"),
                "--max-snapshot-age-seconds", "3600",
                "--now", "2026-01-01T00:50:00Z",
            ],
            capture_output=True, text=True, env=env,
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("--now requires --synthetic", result.stdout)
        self.assertEqual(self.launches(), 0)

    def test_allowance_reservation_released_by_never_started(self):
        # Allowance-carrying admission: launch-boundary denial
        # keeps the reservation outstanding; the authorized
        # never_started reconciliation releases it exactly once
        # in the same transaction as the intent.
        import copy
        import hashlib

        from factorist.approvals import compute_plan_digests
        from test_product_verification import FIXTURE, patched_validator

        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        first = self.service.execute(
            self.actor(), "cmd-exec-w1-prelude-rm03", self.execute_payload(), NOW
        )
        self.assertEqual(first["state"], "completed", first)
        self.service.reconcile(
            self.actor("os:olga"), "cmd-reconcile-w1-prelude-rm03",
            first["attempt_id"], "accept_outcome", NOW,
        )
        semantic = {
            "request_id": "R1",
            "product_id": "factorist",
            "mode": "supervised",
            "requirements": ["Compact display"],
            "specification_refs": [
                {
                    "source_id": "manifest-rule",
                    "revision": 1,
                    "digest": hashlib.sha256(b"rule").hexdigest(),
                }
            ],
            "criteria": ["summary stable"],
            "target": {
                "repo": "factorist",
                "base_commit": self.base_commit,
                "allowed_paths": ["scripts/validate_manifest.py"],
            },
            "budget": {"cap": "25", "currency": "USD"},
            "work_items": [
                {"work_id": "W1", "title": "Implement", "depends_on": []},
                {"work_id": "W2", "title": "Follow-up", "depends_on": ["W1"]},
            ],
        }
        budget_digest = compute_plan_digests(semantic)["budget_digest"]
        policy = {
            "mode": "windowed",
            "allowance_key": "allowance:synthetic-shared-001",
            "sharing": "shared",
            "scope_id": "scope:factorist",
            "unit": "request",
            "denominator": 100,
            "currency": "USD",
            "window": {
                "kind": "fixed",
                "start": "2025-01-01T00:00:00Z",
                "end": "2030-01-01T00:00:00Z",
            },
            "enforcement": "provider_enforced",
            "evidence_source": "provider_entitlement",
            "fallback_unbounded": False,
            "budget_revision_digest": budget_digest,
        }
        semantic["allowance_policy"] = policy
        amended = self.approvals.amend_plan(
            self.actor("os:carol"), "cmd-amend-rm03-allowance",
            {"plan_id": self.plan_id, **semantic}, NOW,
        )
        plan_id = amended["plan_id"]
        self.approvals.approve_requirement(
            self.actor("os:paula"), "cmd-req-rm03-allowance", plan_id, NOW
        )
        self.approvals.approve_plan(
            self.actor("os:leo"), "cmd-planok-rm03-allowance", plan_id, NOW
        )
        self.approvals.approve_run(
            self.actor("os:olga"), "cmd-run-w1-rm03-allowance", plan_id, "W1", NOW
        )
        self.approvals.record_work_pass(
            self.actor("os:olga"), "cmd-pass-w1-rm03-allowance", plan_id, "W1", NOW
        )
        self.approvals.approve_run(
            self.actor("os:olga"), "cmd-run-w2-rm03-allowance", plan_id, "W2", NOW
        )
        evidence = {
            "status": "measured",
            "value": 0,
            "unit": "request",
            "coverage": "whole_attempt",
            "source_kind": "provider_entitlement",
            "observed_at": "2025-12-31T00:00:00Z",
            "expires_at": "2027-01-01T00:00:00Z",
            "other_consumption": 0,
        }
        admitted = self.admission.admit(
            self.actor("os:olga"), "cmd-admit-rm03-allowance",
            {
                "request_id": "R1",
                "plan_id": plan_id,
                "work_id": "W2",
                "product_id": "factorist",
                "required_account": "acct",
                "allocist_input": copy.deepcopy(FIXTURE),
                "allowance_policy": policy,
                "allowance_evidence": evidence,
                "allowance_operation": {"operation_id": "op-rm03-1", "max_bound": 10, "request_bound": 100},
            },
            NOW,
        )
        self.assertTrue(admitted["admitted"], admitted)
        reservation = self.store.get_allowance_reservation(
            "allowance:synthetic-shared-001", "op-rm03-1"
        )
        self.assertEqual(reservation["state"], "outstanding")

        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        service = ExecutionService(
            self.store, self.fake, self.target, self.adapter_path,
            Path(self.tmp.name) / "workspaces-rm03-allowance",
            max_snapshot_age_seconds=3600,
            trusted_now_fn=SequenceClock([NOW, "2026-01-01T00:50:00Z"]),
        )
        outcome = service.execute(
            self.actor("os:olga"), "cmd-exec-rm03-allowance",
            {
                "admission_id": admitted["admission_id"],
                "plan_id": plan_id,
                "work_id": "W2",
                "product_id": "factorist",
                "selector": "demo/m",
                "expected_base_commit": self.base_commit,
                "target": {
                    "repo": "factorist",
                    "base_commit": self.base_commit,
                    "allowed_paths": ["scripts/validate_manifest.py"],
                },
                "allowed_paths": ["scripts/validate_manifest.py"],
                "freshness_evidence": {
                    "evaluated_at": FIXTURE["evaluated_at"],
                    "availability": FIXTURE["state"]["resources"]["A"]["availability"],
                    "discovery": FIXTURE["state"]["resources"]["A"]["discovery"],
                },
            },
            NOW,
        )
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertEqual(
            self.store.get_allowance_reservation(
                "allowance:synthetic-shared-001", "op-rm03-1"
            )["state"],
            "outstanding",
        )
        draft = service.inspect_attempt_draft(
            self.actor("os:olga"), outcome["attempt_id"], NOW
        )
        service.request_stop(self.actor("os:olga"), "cmd-stop-rm03-a", outcome["attempt_id"], NOW)
        service.confirm_containment(
            self.actor("os:olga"), "cmd-contain-rm03-a", outcome["attempt_id"], True, NOW
        )
        service.record_inspection(
            self.actor("os:olga"), "cmd-inspect-rm03-a", outcome["attempt_id"],
            {**draft["inspection"], "launches": 0, "external_effects_checked": True},
            NOW,
        )
        reconciled = service.reconcile(
            self.actor("os:olga"), "cmd-reconcile-rm03-a",
            outcome["attempt_id"], "never_started", NOW,
        )
        self.assertEqual(reconciled["disposition"], "never_started")
        self.assertEqual(
            self.store.get_allowance_reservation(
                "allowance:synthetic-shared-001", "op-rm03-1"
            )["state"],
            "released",
        )

    def test_cli_invalid_now_rejected(self):
        root = Path(self.tmp.name)
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "src")
        result = subprocess.run(
            [
                sys.executable, "-m", "factorist",
                "--db", str(self.db), "--mapping", str(self.mapping_path),
                "--external-id", "os:olga",
                "execute-attempt",
                "--command-id", "cmd-exec-cli-badnow",
                "--payload-file", str(root / "unused.json"),
                "--delegist-bin", str(root / "unused"),
                "--target-root", str(self.target),
                "--adapter-executable", str(self.adapter_path),
                "--workspaces-root", str(root / "ws-badnow"),
                "--now", "not-a-time",
            ],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("invalid_payload", result.stdout + result.stderr)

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
