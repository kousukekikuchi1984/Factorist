"""P12-RM02-F: protected route binding required at admission/dispatch.

Offline, synthetic only. Missing authority denies admission and holds
dispatch even when caller documents agree; tampered digest/bindings
hold at dispatch with zero sender calls; reapproval with a trusted
binding restores admission and execution.
"""

import copy
import hashlib
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.store import AdmissionDenied, route_authority_digest  # noqa: E402
from test_product_verification import FIXTURE, NOW, VerificationTestCase, patched_validator  # noqa: E402

PARTIAL = {
    "approved_account": "acct",
    "permitted_bindings": [{"resource": "A", "selector": "demo/m"}],
}


class RouteBindingDispatchTest(VerificationTestCase):
    def setUp(self):
        super().setUp()
        self._rev = 0
        first = self.execute({"scripts/validate_manifest.py": patched_validator()})
        self.assertEqual(first["state"], "completed", first)
        self.execution.reconcile(
            self.actor("os:olga"), "cmd-reconcile-w1-prelude-rm02f",
            first["attempt_id"], "accept_outcome", NOW,
        )

    def _semantic(self, authority=None):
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
            "allowance_exempt": True,
            "work_items": [
                {"work_id": "W1", "title": "Implement", "depends_on": []},
                {"work_id": "W2", "title": "Follow-up", "depends_on": ["W1"]},
            ],
        }
        if authority is not None:
            semantic["route_authority"] = authority
        return semantic

    def _amend_and_approve(self, authority=PARTIAL):
        self._rev += 1
        n = self._rev
        amended = self.approvals.amend_plan(
            self.actor("os:carol"), f"cmd-amend-rm02f-{n}",
            {"plan_id": self.plan_id, **self._semantic(authority)}, NOW,
        )
        plan_id = amended["plan_id"]
        self.plan_id = plan_id
        self.approvals.approve_requirement(
            self.actor("os:paula"), f"cmd-req-rm02f-{n}", plan_id, NOW
        )
        self.approvals.approve_plan(
            self.actor("os:leo"), f"cmd-planok-rm02f-{n}", plan_id, NOW
        )
        self.approvals.approve_run(
            self.actor("os:olga"), f"cmd-run-w1-rm02f-{n}", plan_id, "W1", NOW
        )
        self.approvals.record_work_pass(
            self.actor("os:olga"), f"cmd-pass-w1-rm02f-{n}", plan_id, "W1", NOW
        )
        self.approvals.approve_run(
            self.actor("os:olga"), f"cmd-run-w2-rm02f-{n}", plan_id, "W2", NOW
        )
        return plan_id

    def _tamper_plan(self, plan_id, **columns):
        raw = sqlite3.connect(self.db)
        raw.execute("DROP TRIGGER IF EXISTS plans_no_update")
        sets = ", ".join(f"{k}=?" for k in columns)
        raw.execute(f"UPDATE plans SET {sets} WHERE plan_id=?", (*columns.values(), plan_id))
        raw.commit()
        raw.close()

    def _admit_payload(self, plan_id, fixture=None):
        return {
            "request_id": "R1",
            "plan_id": plan_id,
            "work_id": "W2",
            "product_id": "factorist",
            "allocist_input": copy.deepcopy(fixture or FIXTURE),
            "required_account": "acct",
        }

    def _execute_payload(self, admitted, plan_id):
        return {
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
        }

    def _reconcile_never_started(self, attempt_id, suffix):
        draft = self.execution.inspect_attempt_draft(
            self.actor("os:olga"), attempt_id, NOW
        )
        self.execution.request_stop(
            self.actor("os:olga"), f"cmd-stop-{suffix}", attempt_id, NOW
        )
        self.execution.confirm_containment(
            self.actor("os:olga"), f"cmd-contain-{suffix}", attempt_id, True, NOW
        )
        self.execution.record_inspection(
            self.actor("os:olga"), f"cmd-inspect-{suffix}", attempt_id,
            {**draft["inspection"], "launches": 0, "external_effects_checked": True},
            NOW,
        )
        return self.execution.reconcile(
            self.actor("os:olga"), f"cmd-reconcile-{suffix}",
            attempt_id, "never_started", NOW,
        )

    def test_missing_authority_admission_denied_consistent_docs(self):
        plan_id = self._amend_and_approve()
        self._tamper_plan(
            plan_id, route_authority_json=None, route_authority_digest=None
        )
        before = self.admission.allocist.calls
        with self.assertRaises(AdmissionDenied) as ctx:
            self.admission.admit(
                self.actor("os:olga"), "cmd-admit-rm02f-missing",
                self._admit_payload(plan_id), NOW,
            )
        self.assertEqual(ctx.exception.fields["reason"], "route_authority_missing")
        self.assertEqual(self.admission.allocist.calls, before)
        self.assertEqual(
            self.store._conn.execute("SELECT COUNT(*) FROM allowance_reservations").fetchone()[0],
            0,
        )

    def test_missing_authority_dispatch_held_zero_sends(self):
        plan_id = self._amend_and_approve()
        admitted = self.admission.admit(
            self.actor("os:olga"), "cmd-admit-rm02f-prepared",
            self._admit_payload(plan_id), NOW,
        )
        self.assertTrue(admitted["admitted"], admitted)
        self._tamper_plan(
            plan_id, route_authority_json=None, route_authority_digest=None
        )
        before = self.fake.calls
        outcome = self.execution.execute(
            self.actor("os:olga"), "cmd-exec-rm02f-missing",
            self._execute_payload(admitted, plan_id), NOW,
        )
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("route_authority_missing", outcome["hold_reasons"])
        self.assertEqual(outcome["launches"], 0)
        self.assertEqual(outcome["internal_calls"], 0)
        self.assertEqual(self.fake.calls, before)
        reconciled = self._reconcile_never_started(outcome["attempt_id"], "rm02f-missing")
        self.assertEqual(reconciled["disposition"], "never_started")
        slot = self.store._conn.execute(
            "SELECT admission_id FROM slot_state WHERE id=1"
        ).fetchone()
        self.assertIsNone(slot["admission_id"])

    def test_tampered_digest_and_binding_dispatch_held(self):
        plan_id = self._amend_and_approve()
        admitted = self.admission.admit(
            self.actor("os:olga"), "cmd-admit-rm02f-tamper",
            self._admit_payload(plan_id), NOW,
        )
        self.assertTrue(admitted["admitted"], admitted)
        tampered = {
            "approved_account": "acct",
            "permitted_bindings": [{"resource": "A", "selector": "demo/other"}],
        }
        self._tamper_plan(
            plan_id,
            route_authority_json=json.dumps(tampered, sort_keys=True),
            route_authority_digest=route_authority_digest(tampered),
        )
        before = self.fake.calls
        outcome = self.execution.execute(
            self.actor("os:olga"), "cmd-exec-rm02f-binding",
            self._execute_payload(admitted, plan_id), NOW,
        )
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("route_binding_not_permitted", outcome["hold_reasons"])
        self.assertEqual(self.fake.calls, before)

    def test_dispatch_account_mismatch_held(self):
        plan_id = self._amend_and_approve()
        admitted = self.admission.admit(
            self.actor("os:olga"), "cmd-admit-rm02f-acct",
            self._admit_payload(plan_id), NOW,
        )
        self.assertTrue(admitted["admitted"], admitted)
        tampered = {
            "approved_account": "other-acct",
            "permitted_bindings": [{"resource": "A", "selector": "demo/m"}],
        }
        self._tamper_plan(
            plan_id,
            route_authority_json=json.dumps(tampered, sort_keys=True),
            route_authority_digest=route_authority_digest(tampered),
        )
        before = self.fake.calls
        outcome = self.execution.execute(
            self.actor("os:olga"), "cmd-exec-rm02f-acct",
            self._execute_payload(admitted, plan_id), NOW,
        )
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("route_authority_mismatch", outcome["hold_reasons"])
        self.assertEqual(self.fake.calls, before)

    def test_admission_replay_then_dispatch_still_held_and_restart_gate(self):
        plan_id = self._amend_and_approve()
        payload = self._admit_payload(plan_id)
        admitted = self.admission.admit(
            self.actor("os:olga"), "cmd-admit-rm02f-replay", payload, NOW,
        )
        self.assertTrue(admitted["admitted"], admitted)
        self._tamper_plan(
            plan_id, route_authority_json=None, route_authority_digest=None
        )
        # Replay of the original admit command returns the prior
        # admission (ledger semantics, no new reservation), but
        # dispatch still holds and the gate denies after restart.
        replayed = self.admission.admit(
            self.actor("os:olga"), "cmd-admit-rm02f-replay", payload, NOW,
        )
        self.assertTrue(replayed.get("replayed"), replayed)
        # Restart: a fresh store+execution service on the same DB
        # still holds at dispatch (route authority rechecked there;
        # the allowance gate itself has no route check).
        from factorist.execution import ExecutionService
        from factorist.store import RequestStore

        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        restarted_execution = ExecutionService(
            reopened, self.fake, self.target, self.adapter_path,
            Path(self.tmp.name) / "workspaces-restart-rm02f",
            max_snapshot_age_seconds=3600,
         synthetic_clock=True)
        before = self.fake.calls
        outcome = restarted_execution.execute(
            self.actor("os:olga"), "cmd-exec-rm02f-replay",
            self._execute_payload(admitted, plan_id), NOW,
        )
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("route_authority_missing", outcome["hold_reasons"])
        self.assertEqual(self.fake.calls, before)

    def test_cli_admit_missing_authority_denied(self):
        import os
        import subprocess
        import time as _time

        from test_product_admission import CATALOG, selected_decision

        plan_id = self._amend_and_approve()
        self._tamper_plan(
            plan_id, route_authority_json=None, route_authority_digest=None
        )
        root = Path(self.tmp.name)
        fake_bin = root / "fake-allocist-rm02f"
        fake_bin.write_text(
            "#!/usr/bin/env python3\n"
            "import json,sys\n"
            "sys.stdin.read()\n"
            f"print(json.dumps({selected_decision()!r}))\n",
            encoding="utf-8",
        )
        fake_bin.chmod(0o755)
        catalog_file = root / "catalog-rm02f.json"
        catalog_file.write_text(json.dumps(CATALOG), encoding="utf-8")
        payload = self._admit_payload(plan_id)
        evaluated = int(_time.time())
        payload["allocist_input"]["evaluated_at"] = evaluated
        for kind in ("availability", "discovery"):
            payload["allocist_input"]["state"]["resources"]["A"][kind]["expires_at"] = evaluated + 3600
        payload_file = root / "admit-rm02f.json"
        payload_file.write_text(json.dumps(payload), encoding="utf-8")
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "src")
        result = subprocess.run(
            [
                sys.executable, "-m", "factorist",
                "--db", str(self.db), "--mapping", str(self.mapping_path),
                "--external-id", "os:olga",
                "admit", "--command-id", "cmd-admit-cli-rm02f",
                "--payload-file", str(payload_file),
                "--allocist-bin", str(fake_bin),
                "--catalog-file", str(catalog_file),
                "--max-snapshot-age-seconds", "3600",
            ],
            capture_output=True, text=True, env=env,
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("route_authority_missing", result.stdout + result.stderr)

    def test_reapproval_positive_control_executes(self):
        plan_id = self._amend_and_approve()
        self._tamper_plan(
            plan_id, route_authority_json=None, route_authority_digest=None
        )
        with self.assertRaises(AdmissionDenied):
            self.admission.admit(
                self.actor("os:olga"), "cmd-admit-rm02f-before",
                self._admit_payload(plan_id), NOW,
            )
        new_plan_id = self._amend_and_approve()
        admitted = self.admission.admit(
            self.actor("os:olga"), "cmd-admit-rm02f-after",
            self._admit_payload(new_plan_id), NOW,
        )
        self.assertTrue(admitted["admitted"], admitted)
        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        outcome = self.execution.execute(
            self.actor("os:olga"), "cmd-exec-rm02f-after",
            self._execute_payload(admitted, new_plan_id), NOW,
        )
        self.assertEqual(outcome["state"], "completed", outcome)
