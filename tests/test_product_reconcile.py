import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.admission import AdmissionService  # noqa: E402
from factorist.approvals import ApprovalService  # noqa: E402
from factorist.execution import ExecutionService  # noqa: E402
from factorist.store import (  # noqa: E402
    AdmissionDenied,
    DuplicateRequest,
    InvalidPayload,
    NotFound,
    PrerequisiteMissing,
    RequestStore,
    load_mapping,
    resolve_principal,
)
from test_product_execution import FakeAllocist, FakeDelegist  # noqa: E402

NOW = "2026-01-01T00:00:00Z"
FIXTURE = json.loads(
    (ROOT / "tests/fixtures/allocist-selected.input.json").read_text(encoding="utf-8")
)
CATALOG = {
    "r1": {
        "agent1": {
            "launcher_agent": "codex",
            "adapter_executable": "codex-acp",
            "adapter_version": "2.13.0",
            "selector": "demo/m",
        }
    }
}
BASE_OPS = ["create_request", "read_request"]


def entry(external, principal, operations):
    return {
        "external_id": external,
        "principal_id": principal,
        "kind": "human",
        "grant_id": f"grant-{principal}",
        "operations": operations,
        "products": ["factorist"],
        "expires_at": "2030-01-01T00:00:00Z",
        "revoked": False,
    }


class ReconcileTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.target = root / "target"
        (self.target / "scripts").mkdir(parents=True)
        (self.target / "scripts" / "validate_manifest.py").write_text(
            "# original validator\n", encoding="utf-8"
        )
        (self.target / "README.md").write_text("# trial target\n", encoding="utf-8")
        self._git("init", "-q")
        self._git("config", "user.email", "trial@example.invalid")
        self._git("config", "user.name", "Trial")
        self._git("add", "-A")
        self._git("commit", "-qm", "base")
        self.base_commit = self._git("rev-parse", "HEAD")
        self.db = root / "requests.sqlite"
        self.mapping_path = root / "mapping.json"
        self.mapping_path.write_text(
            json.dumps(
                {
                    "principals": [
                        entry("os:carol", "carol", BASE_OPS + ["create_plan"]),
                        entry("os:paula", "paula", BASE_OPS + ["approve_requirement"]),
                        entry("os:leo", "leo", BASE_OPS + ["approve_plan"]),
                        entry(
                            "os:olga",
                            "olga",
                            BASE_OPS
                            + [
                                "approve_run",
                                "record_work_pass",
                                "admit",
                                "set_pause",
                                "execute",
                                "stop_attempt",
                                "confirm_containment",
                                "inspect_attempt",
                                "reconcile_attempt",
                            ],
                        ),
                        entry("os:mallory", "mallory", BASE_OPS),
                    ]
                }
            ),
            encoding="utf-8",
        )
        self.store = RequestStore(self.db)
        self.addCleanup(self.store.close)
        self.approvals = ApprovalService(self.store)
        self.admission = AdmissionService(self.store, FakeAllocist(), CATALOG, max_snapshot_age_seconds=3600)
        self.adapter_path = root / "codex-acp"
        self.adapter_path.write_text("#!/bin/sh\n", encoding="utf-8")
        self.adapter_path.chmod(0o755)
        self.fake = FakeDelegist(self.adapter_path, root / "launches.log")
        self.service = ExecutionService(
            self.store, self.fake, self.target, self.adapter_path, root / "workspaces",
            max_snapshot_age_seconds=3600,
         synthetic_clock=True)
        self.prepare()

    def _git(self, *args):
        import subprocess

        result = subprocess.run(
            ["git", "-C", str(self.target), *args],
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip()

    def actor(self, external="os:olga"):
        return resolve_principal(load_mapping(self.mapping_path), external)

    def prepare(self):
        self.store.create_request(
            self.actor("os:carol"),
            "cmd-create-r1",
            {
                "request_id": "R1",
                "product_id": "factorist",
                "title": "Trial change",
            },
            NOW,
        )
        plan = self.approvals.create_plan(
            self.actor("os:carol"),
            "cmd-plan-1",
            {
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
                "target": {"repo": "factorist", "base_commit": self.base_commit},
                "budget": {"cap": "25", "currency": "USD"},
                "allowance_exempt": True,
                "route_authority": {"approved_account": "acct", "permitted_bindings": [{"resource": "A", "selector": "demo/m"}]},
                "work_items": [
                    {"work_id": "W1", "title": "Implement", "depends_on": []},
                    {"work_id": "W2", "title": "Follow-up", "depends_on": ["W1"]},
                ],
            },
            NOW,
        )
        self.plan_id = plan["plan_id"]
        self.approvals.approve_requirement(
            self.actor("os:paula"), "cmd-req", self.plan_id, NOW
        )
        self.approvals.approve_plan(self.actor("os:leo"), "cmd-plan-ok", self.plan_id, NOW)
        self.approvals.approve_run(
            self.actor("os:olga"), "cmd-run-w1", self.plan_id, "W1", NOW
        )
        self.approvals.record_work_pass(
            self.actor("os:olga"), "cmd-pass-w1", self.plan_id, "W1", NOW
        )
        self.approvals.approve_run(
            self.actor("os:olga"), "cmd-run-w2", self.plan_id, "W2", NOW
        )

    def admit(self, work_id, command_id):
        return self.admission.admit(
            self.actor(),
            command_id,
            {
                "request_id": "R1",
                "plan_id": self.plan_id,
                "work_id": work_id,
                "product_id": "factorist",
                "allocist_input": FIXTURE,
                "required_account": "acct",
            },
            NOW,
        )

    def execute_payload(self, admission_id, **overrides):
        payload = {
            "admission_id": admission_id,
            "plan_id": self.plan_id,
            "work_id": "W1",
            "product_id": "factorist",
            "selector": "demo/m",
            "expected_base_commit": self.base_commit,
            "target": {"repo": "factorist", "base_commit": self.base_commit},
            "allowed_paths": ["scripts/validate_manifest.py"],
            "freshness_evidence": {
                "evaluated_at": FIXTURE["evaluated_at"],
                "availability": FIXTURE["state"]["resources"]["A"]["availability"],
                "discovery": FIXTURE["state"]["resources"]["A"]["discovery"],
            },
        }
        payload.update(overrides)
        return payload

    def stop_contain_inspect(self, attempt_id, inspection):
        self.service.request_stop(self.actor(), f"cmd-stop-{attempt_id}", attempt_id, NOW)
        self.service.confirm_containment(
            self.actor(), f"cmd-contain-{attempt_id}", attempt_id, True, NOW
        )
        return self.service.record_inspection(
            self.actor(), f"cmd-inspect-{attempt_id}", attempt_id, inspection, NOW
        )


class HeldReconcileTest(ReconcileTestCase):
    def test_unknown_receipt_stop_contain_inspect_reconcile_frees_slot(self):
        admitted = self.admit("W1", "cmd-admit-w1")
        self.fake.stdout_override = "garbage"
        self.fake.exit_code = 2
        outcome = self.service.execute(
            self.actor(), "cmd-exec-1", self.execute_payload(admitted["admission_id"]), NOW
        )
        self.assertEqual(outcome["state"], "held")
        attempt_id = outcome["attempt_id"]

        # Reconcile before containment/inspection is refused; the slot
        # stays held (no timeout-based release exists).
        with self.assertRaises(PrerequisiteMissing):
            self.service.reconcile(
                self.actor(), "cmd-reconcile-early", attempt_id, "accept_outcome", NOW
            )
        self.stop_contain_inspect(
            attempt_id,
            {
                "launches": 1,
                "descendants": [],
                "changed_paths": ["scripts/validate_manifest.py"],
                "report_present": False,
                "external_effects_checked": True,
            },
        )
        reconciled = self.service.reconcile(
            self.actor(), "cmd-reconcile-1", attempt_id, "accept_outcome", NOW
        )
        self.assertEqual(reconciled["state"], "reconciled")
        self.assertEqual(reconciled["disposition"], "accept_outcome")
        # Original outcome preserved.
        self.assertEqual(reconciled["receipt_status"], "unknown")
        self.assertEqual(reconciled["dispatcher_exit"], 2)
        # Slot freed: W2 can now be admitted.
        follow_up = self.admit("W2", "cmd-admit-w2")
        self.assertTrue(follow_up["admitted"])

    def test_quarantine_moves_residuals(self):
        admitted = self.admit("W1", "cmd-admit-w1")
        self.fake.modifies = {"README.md": "tampered\n"}
        outcome = self.service.execute(
            self.actor(), "cmd-exec-1", self.execute_payload(admitted["admission_id"]), NOW
        )
        self.assertEqual(outcome["state"], "held")
        attempt_id = outcome["attempt_id"]
        self.stop_contain_inspect(
            attempt_id,
            {
                "launches": 1,
                "descendants": [],
                "changed_paths": ["README.md"],
                "report_present": True,
                "external_effects_checked": True,
            },
        )
        reconciled = self.service.reconcile(
            self.actor(), "cmd-reconcile-q", attempt_id, "quarantined", NOW
        )
        self.assertEqual(reconciled["quarantined_paths"], ["README.md"])
        worker = self.service._attempt_root(self.plan_id, "W1", admitted["admission_id"]) / "worker"
        self.assertFalse((worker / "README.md").exists() or (worker / "README.md").is_symlink())
        quarantined = (
            self.service._attempt_root(self.plan_id, "W1", admitted["admission_id"]) / "quarantine" / "README.md"
        )
        self.assertEqual(quarantined.read_text(encoding="utf-8"), "tampered\n")

    def test_alive_descendant_blocks_reconcile(self):
        admitted = self.admit("W1", "cmd-admit-w1")
        self.fake.stdout_override = "garbage"
        self.fake.exit_code = 2
        outcome = self.service.execute(
            self.actor(), "cmd-exec-1", self.execute_payload(admitted["admission_id"]), NOW
        )
        attempt_id = outcome["attempt_id"]
        self.stop_contain_inspect(
            attempt_id,
            {
                "launches": 1,
                "descendants": [{"pid": 424242, "alive": True}],
                "changed_paths": ["scripts/validate_manifest.py"],
                "report_present": False,
                "external_effects_checked": True,
            },
        )
        with self.assertRaises(PrerequisiteMissing):
            self.service.reconcile(
                self.actor(), "cmd-reconcile-alive", attempt_id, "accept_outcome", NOW
            )
        # The slot stays held while containment is unconfirmed:
        # the attempt is still held and W2 cannot be admitted.
        attempt = self.service.get_attempt(self.actor(), attempt_id, NOW)
        self.assertEqual(attempt["state"], "held")
        with self.assertRaises(AdmissionDenied) as ctx:
            self.admit("W2", "cmd-admit-w2-alive")
        self.assertEqual(ctx.exception.fields["reason"], "slot_conflict")

    def test_failed_attempt_can_be_reconciled_and_frees_slot(self):
        admitted = self.admit("W1", "cmd-admit-w1")
        self.fake.receipt = {"status": "failed", "id": "exec-1", "report": "exec-1/report.json"}
        self.fake.exit_code = 1
        outcome = self.service.execute(
            self.actor(), "cmd-exec-failed", self.execute_payload(admitted["admission_id"]), NOW
        )
        self.assertEqual(outcome["state"], "failed")
        attempt_id = outcome["attempt_id"]
        self.stop_contain_inspect(
            attempt_id,
            {
                "launches": 1,
                "descendants": [],
                "changed_paths": ["scripts/validate_manifest.py"],
                "report_present": True,
                "external_effects_checked": True,
            },
        )
        reconciled = self.service.reconcile(
            self.actor(), "cmd-reconcile-failed", attempt_id, "accept_outcome", NOW
        )
        self.assertEqual(reconciled["state"], "reconciled")
        self.assertEqual(reconciled["receipt_status"], "failed")
        follow_up = self.admit("W2", "cmd-admit-w2")
        self.assertTrue(follow_up["admitted"])

    def test_held_slot_not_released_by_time_or_restart(self):
        # P12-D walkthrough gap: advancing time must never release
        # a held slot; only explicit reconciliation frees it.
        admitted = self.admit("W1", "cmd-admit-w1")
        self.fake.stdout_override = "garbage"
        self.fake.exit_code = 2
        outcome = self.service.execute(
            self.actor(), "cmd-exec-1", self.execute_payload(admitted["admission_id"]), NOW
        )
        self.assertEqual(outcome["state"], "held")
        attempt_id = outcome["attempt_id"]
        self.assertEqual(self.launches(), 1)

        later = "2026-03-01T00:00:00Z"

        def fresh_payload():
            # Evidence fresh at `later` so only the held slot can deny.
            import copy as _copy

            from factorist.store import parse_time as _parse_time

            doc = _copy.deepcopy(FIXTURE)
            epoch = int(_parse_time(later).timestamp())
            doc["evaluated_at"] = epoch - 60
            for kind in ("availability", "discovery"):
                doc["state"]["resources"]["A"][kind]["expires_at"] = epoch + 3600
            return doc

        with self.assertRaises(AdmissionDenied) as ctx:
            self.admission.admit(
                self.actor(),
                "cmd-admit-w2-later",
                {
                    "request_id": "R1",
                    "plan_id": self.plan_id,
                    "work_id": "W2",
                    "product_id": "factorist",
                    "allocist_input": fresh_payload(),
                    "required_account": "acct",
                },
                later,
            )
        self.assertEqual(ctx.exception.fields["reason"], "slot_conflict")

        # Restart: the hold survives reopening the store.
        self.store.close()
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        self.store = reopened
        self.admission = AdmissionService(reopened, FakeAllocist(), CATALOG, max_snapshot_age_seconds=3600)
        self.service = ExecutionService(
            reopened, self.fake, self.target, self.adapter_path,
            Path(self.tmp.name) / "workspaces",
            max_snapshot_age_seconds=3600,
         synthetic_clock=True)
        with self.assertRaises(AdmissionDenied) as ctx:
            self.admission.admit(
                self.actor(),
                "cmd-admit-w2-restart",
                {
                    "request_id": "R1",
                    "plan_id": self.plan_id,
                    "work_id": "W2",
                    "product_id": "factorist",
                    "allocist_input": fresh_payload(),
                    "required_account": "acct",
                },
                later,
            )
        self.assertEqual(ctx.exception.fields["reason"], "slot_conflict")
        self.assertEqual(self.launches(), 1)

        # Explicit reconciliation (not elapsed time) frees the slot.
        self.stop_contain_inspect(
            attempt_id,
            {
                "launches": 1,
                "descendants": [],
                "changed_paths": ["scripts/validate_manifest.py"],
                "report_present": False,
                "external_effects_checked": True,
            },
        )
        reconciled = self.service.reconcile(
            self.actor(), "cmd-reconcile-held", attempt_id, "accept_outcome", later
        )
        self.assertEqual(reconciled["state"], "reconciled")
        follow_up = self.admission.admit(
            self.actor(),
            "cmd-admit-w2-after",
            {
                "request_id": "R1",
                "plan_id": self.plan_id,
                "work_id": "W2",
                "product_id": "factorist",
                "allocist_input": fresh_payload(),
                "required_account": "acct",
            },
            later,
        )
        self.assertTrue(follow_up["admitted"])
        # Zero blind retries throughout: still exactly one launch.
        self.assertEqual(self.launches(), 1)

    def launches(self):
        log = Path(self.tmp.name) / "launches.log"
        if not log.exists():
            return 0
        return len([line for line in log.read_text(encoding="utf-8").splitlines() if line])

    def test_normal_shutdown_pause_blocks_admission_after_reconcile(self):
        # P12-D walkthrough gap: normal shutdown sequence at the
        # product level -- completed attempt reconciled, then the
        # pause gate blocks new admissions with launches unchanged.
        admitted = self.admit("W1", "cmd-admit-w1")
        outcome = self.service.execute(
            self.actor(), "cmd-exec-1", self.execute_payload(admitted["admission_id"]), NOW
        )
        self.assertEqual(outcome["state"], "completed")
        reconciled = self.service.reconcile(
            self.actor(), "cmd-reconcile-done", outcome["attempt_id"], "accept_outcome", NOW
        )
        self.assertEqual(reconciled["state"], "reconciled")
        self.admission.set_pause(self.actor(), "cmd-pause-shutdown", "factorist", True, NOW)
        with self.assertRaises(AdmissionDenied) as ctx:
            self.admit("W2", "cmd-admit-w2-shutdown")
        self.assertEqual(ctx.exception.fields["reason"], "paused")
        self.assertEqual(self.launches(), 1)

    def test_completed_attempt_reconciles_without_containment(self):
        admitted = self.admit("W1", "cmd-admit-w1")
        outcome = self.service.execute(
            self.actor(), "cmd-exec-1", self.execute_payload(admitted["admission_id"]), NOW
        )
        self.assertEqual(outcome["state"], "completed")
        reconciled = self.service.reconcile(
            self.actor(), "cmd-reconcile-done", outcome["attempt_id"], "accept_outcome", NOW
        )
        self.assertEqual(reconciled["disposition"], "accept_outcome")
        self.assertEqual(reconciled["receipt_status"], "completed")

    def test_inspect_draft_shape_matches_record_input(self):
        admitted = self.admit("W1", "cmd-admit-w1")
        outcome = self.service.execute(
            self.actor(), "cmd-exec-1", self.execute_payload(admitted["admission_id"]), NOW
        )
        draft = self.service.inspect_attempt_draft(
            self.actor(), outcome["attempt_id"], NOW
        )
        self.assertEqual(
            draft["inspection"]["changed_paths"], ["scripts/validate_manifest.py"]
        )
        self.assertTrue(draft["inspection"]["report_present"])
        self.assertFalse(draft["worker_missing"])

    def test_unauthorized_reconcile_moves_nothing(self):
        from factorist.store import Forbidden

        admitted = self.admit("W1", "cmd-admit-w1")
        self.fake.modifies = {"README.md": "tampered\n"}
        outcome = self.service.execute(
            self.actor(), "cmd-exec-1", self.execute_payload(admitted["admission_id"]), NOW
        )
        attempt_id = outcome["attempt_id"]
        self.stop_contain_inspect(
            attempt_id,
            {
                "launches": 1,
                "descendants": [],
                "changed_paths": ["README.md"],
                "report_present": True,
                "external_effects_checked": True,
            },
        )
        with self.assertRaises(Forbidden):
            self.service.reconcile(
                self.actor("os:mallory"),
                "cmd-reconcile-foreign",
                attempt_id,
                "quarantined",
                NOW,
            )
        worker = (
            self.service._attempt_root(self.plan_id, "W1", admitted["admission_id"])
            / "worker"
        )
        self.assertTrue((worker / "README.md").exists())
        self.assertFalse(
            (self.service._attempt_root(self.plan_id, "W1", admitted["admission_id"]) / "quarantine").exists()
        )

    def test_foreign_stop_rejected(self):
        admitted = self.admit("W1", "cmd-admit-w1")
        outcome = self.service.execute(
            self.actor(), "cmd-exec-1", self.execute_payload(admitted["admission_id"]), NOW
        )
        with self.assertRaises((NotFound, Exception)):
            self.service.request_stop(
                self.actor("os:mallory"), "cmd-stop-foreign", outcome["attempt_id"], NOW
            )


class CrashRecoveryTest(ReconcileTestCase):
    def test_crash_before_launch_never_started_then_fresh_admission(self):
        admitted = self.admit("W1", "cmd-admit-w1")

        class CrashingDelegist(FakeDelegist):
            def run_once(self, argv, env, timeout=600):
                raise RuntimeError("simulated host crash")

        self.service.adapter = CrashingDelegist(self.adapter_path, Path(self.tmp.name) / "x.log")
        with self.assertRaises(RuntimeError):
            self.service.execute(
                self.actor(),
                "cmd-exec-crash",
                self.execute_payload(admitted["admission_id"]),
                NOW,
            )
        attempt = self.store.find_attempt_by_work(self.plan_id, "W1")
        self.assertEqual(attempt["state"], "prepared")
        attempt_id = attempt["attempt_id"]

        # Restart: a fresh execute never blind-retries the prepared attempt.
        self.service.adapter = self.fake
        with self.assertRaises(DuplicateRequest):
            self.service.execute(
                self.actor(),
                "cmd-exec-retry",
                self.execute_payload(admitted["admission_id"]),
                NOW,
            )
        self.stop_contain_inspect(
            attempt_id,
            {
                "launches": 0,
                "descendants": [],
                "changed_paths": [],
                "report_present": False,
                "external_effects_checked": True,
            },
        )
        reconciled = self.service.reconcile(
            self.actor(), "cmd-reconcile-ns", attempt_id, "never_started", NOW
        )
        self.assertEqual(reconciled["disposition"], "never_started")
        self.assertIsNone(reconciled["receipt_status"])
        # Fresh admission (new command) is allowed after verified non-execution.
        fresh = self.admit("W1", "cmd-admit-fresh")
        self.assertTrue(fresh["admitted"])
        outcome = self.service.execute(
            self.actor(),
            "cmd-exec-fresh",
            self.execute_payload(fresh["admission_id"]),
            NOW,
        )
        self.assertEqual(outcome["state"], "completed")

    def test_never_started_requires_zero_launch_evidence(self):
        admitted = self.admit("W1", "cmd-admit-w1")
        self.fake.stdout_override = "garbage"
        self.fake.exit_code = 2
        outcome = self.service.execute(
            self.actor(), "cmd-exec-1", self.execute_payload(admitted["admission_id"]), NOW
        )
        self.assertEqual(outcome["state"], "held")
        attempt_id = outcome["attempt_id"]
        self.stop_contain_inspect(
            attempt_id,
            {
                "launches": 1,
                "descendants": [],
                "changed_paths": ["scripts/validate_manifest.py"],
                "report_present": True,
                "external_effects_checked": True,
            },
        )
        with self.assertRaises(PrerequisiteMissing):
            self.service.reconcile(
                self.actor(), "cmd-reconcile-ns", attempt_id, "never_started", NOW
            )


if __name__ == "__main__":
    unittest.main()
