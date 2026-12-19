import hashlib
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.operations import OperationsService  # noqa: E402
from factorist.store import NotFound, StaleVersion  # noqa: E402
from test_product_verification import NOW, VerificationTestCase, patched_validator  # noqa: E402

WINDOW = ("2025-01-01T00:00:00Z", "2027-01-01T00:00:00Z")


class OperationsTest(VerificationTestCase):
    def setUp(self):
        super().setUp()
        self.operations = OperationsService(self.store)
        self.olga = self.actor("os:olga")

    def dashboard(self, actor=None, outcome="all"):
        return self.operations.dashboard(
            actor or self.olga, "factorist", WINDOW[0], WINDOW[1], NOW,
            staffed_hours=2.0, outcome=outcome,
        )

    def seed_accepted_w1(self):
        outcome = self.execute({"scripts/validate_manifest.py": patched_validator()})
        verification = self.verify(outcome["attempt_id"])
        self.assertEqual(verification["result"], "passed", verification)
        accepted = self.acceptance.accept_and_sync(
            self.actor("os:rhea"),
            "cmd-accept-w1",
            outcome["attempt_id"],
            verification["verification_id"],
            NOW,
        )
        self.assertTrue(accepted["synced"], accepted)
        return outcome, verification

    def make_request(self, request_id, suffix):
        carol = self.actor("os:carol")
        self.store.create_request(
            carol,
            f"cmd-create-{suffix}",
            {
                "request_id": request_id,
                "product_id": "factorist",
                "title": f"Request {request_id}",
            },
            NOW,
        )
        plan = self.approvals.create_plan(
            carol,
            f"cmd-plan-{suffix}",
            {
                "request_id": request_id,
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
                    {"work_id": "W1", "title": "Implement", "depends_on": []}
                ],
            },
            NOW,
        )
        self.approvals.approve_requirement(
            self.actor("os:paula"), f"cmd-req-{suffix}", plan["plan_id"], NOW
        )
        self.approvals.approve_plan(
            self.actor("os:leo"), f"cmd-planok-{suffix}", plan["plan_id"], NOW
        )
        self.approvals.approve_run(
            self.actor("os:olga"), f"cmd-run-{suffix}", plan["plan_id"], "W1", NOW
        )
        admitted = self.admission.admit(
            self.actor("os:olga"),
            f"cmd-admit-{suffix}",
            {
                "request_id": request_id,
                "plan_id": plan["plan_id"],
                "work_id": "W1",
                "product_id": "factorist",
                "required_account": "acct",
                "allocist_input": {
                    "catalog_revision": "r1",
                    "evaluated_at": 1767225000,
                    "resources": {
                        "A": {
                            "agent": "agent1",
                            "provider": "vendor",
                            "account": "acct",
                            "model": "m",
                            "selector": "demo/m",
                            "profile": "isolated",
                            "capabilities": {"exact_selection": True},
                        }
                    },
                    "state": {
                        "resources": {
                            "A": {
                                "availability": {"expires_at": 1767228600, "value": "ready"},
                                "discovery": {
                                    "expires_at": 1767228600,
                                    "value": {
                                        "profile": "isolated",
                                        "adapter_version": "2.13.0",
                                        "selection_supported": True,
                                        "advertised": ["demo/m"],
                                    },
                                },
                            }
                        }
                    },
                },
            },
            NOW,
        )
        self.assertTrue(admitted["admitted"], admitted)
        return plan, admitted

    def test_dashboard_trace_and_drilldown(self):
        outcome, verification = self.seed_accepted_w1()
        dashboard = self.dashboard()
        dims = dashboard["dimensions"]
        self.assertEqual(dims["productivity"]["accepted_per_staffed_hour"]["value"], 0.5)
        self.assertEqual(dims["quality"]["first_pass_rate"]["value"], 1.0)
        self.assertEqual(dims["governance"]["attempts_linked_to_approval"]["value"], 1.0)
        self.assertEqual(dims["reliability"]["unresolved_rate"]["value"], 0.0)
        # Missing telemetry stays visibly unknown, never zero-filled.
        self.assertIsNone(dims["autonomy"]["human_minutes_per_request"]["value"])
        trace = self.operations.trace_attempt(
            self.olga, outcome["attempt_id"], NOW
        )
        self.assertEqual(trace["attempt"]["attempt_id"], outcome["attempt_id"])
        self.assertIsNotNone(trace["acceptance"])
        self.assertEqual(trace["release"], "disabled")
        self.assertTrue(any(g["kind"] == "run" for g in trace["grants"]))
        drill = self.operations.drill_down(
            self.olga, "quality.first_pass_rate", "factorist", WINDOW[0], WINDOW[1], NOW
        )
        self.assertEqual(len(drill["rows"]), 1)
        self.assertEqual(drill["rows"][0]["id"], verification["verification_id"])

    def test_rejected_and_unresolved_cohorts(self):
        accepted_outcome, _verification = self.seed_accepted_w1()
        # Free the slot via completed-attempt reconciliation.
        self.execution.reconcile(
            self.olga, "cmd-reconcile-w1", accepted_outcome["attempt_id"], "accept_outcome", NOW
        )
        # Rejected: greeting-only attempt completes but fails the oracle.
        _plan2, admitted2 = self.make_request("R2", "r2")
        self.fake.modifies = {"greeting.txt": "hello from the mock ACP peer\n"}
        rejected_outcome = self.execution.execute(
            self.olga,
            "cmd-exec-r2",
            {
                "admission_id": admitted2["admission_id"],
                "plan_id": admitted2["plan_id"],
                "work_id": "W1",
                "product_id": "factorist",
                "selector": "demo/m",
                "expected_base_commit": self.base_commit,
                "target": {"repo": "factorist", "base_commit": self.base_commit},
                "allowed_paths": ["greeting.txt"],
                "freshness_evidence": {
                    "evaluated_at": 1767225000,
                    "availability": {"expires_at": 1767228600, "value": "ready"},
                    "discovery": {"expires_at": 1767228600},
                },
            },
            NOW,
        )
        self.assertEqual(rejected_outcome["state"], "completed")
        rejected_verification = self.verifier.verify_attempt(
            self.actor("os:vera"),
            "cmd-verify-r2",
            rejected_outcome["attempt_id"],
            NOW,
        )
        self.assertEqual(rejected_verification["result"], "failed")
        self.execution.reconcile(
            self.olga, "cmd-reconcile-r2", rejected_outcome["attempt_id"], "accept_outcome", NOW
        )
        # Unresolved: held attempt with missing identity evidence.
        _plan3, admitted3 = self.make_request("R3", "r3")
        self.fake.report = None
        held_outcome = self.execution.execute(
            self.olga,
            "cmd-exec-r3",
            {
                "admission_id": admitted3["admission_id"],
                "plan_id": admitted3["plan_id"],
                "work_id": "W1",
                "product_id": "factorist",
                "selector": "demo/m",
                "expected_base_commit": self.base_commit,
                "target": {"repo": "factorist", "base_commit": self.base_commit},
                "allowed_paths": ["scripts/validate_manifest.py"],
                "prompt": "Write the greeting file.\n",
                "freshness_evidence": {
                    "evaluated_at": 1767225000,
                    "availability": {"expires_at": 1767228600, "value": "ready"},
                    "discovery": {"expires_at": 1767228600},
                },
            },
            NOW,
        )
        self.assertEqual(held_outcome["state"], "held")

        dashboard = self.dashboard()
        dims = dashboard["dimensions"]
        self.assertEqual(dims["quality"]["first_pass_rate"]["value"], 0.5)
        self.assertEqual(dims["governance"]["missing_identity_evidence"], 1)
        self.assertAlmostEqual(dims["reliability"]["unresolved_rate"]["value"], 1 / 3)
        accepted_only = self.dashboard(outcome="accepted")
        self.assertEqual(accepted_only["coverage"]["attempts"], 1)
        # Evaluations are cohort-scoped too: only the accepted work's
        # evaluation remains in the accepted cohort.
        self.assertEqual(accepted_only["coverage"]["evaluations"], 1)
        rejected_only = self.dashboard(outcome="rejected")
        self.assertEqual(rejected_only["coverage"]["attempts"], 1)
        unresolved_only = self.dashboard(outcome="unresolved")
        self.assertEqual(unresolved_only["coverage"]["attempts"], 1)
        drill = self.operations.drill_down(
            self.olga,
            "governance.denied_evaluations",
            "factorist",
            WINDOW[0],
            WINDOW[1],
            NOW,
            outcome="accepted",
        )
        self.assertEqual(drill["rows"], [])

    def test_pause_resume_cross_view_and_stale(self):
        before = self.dashboard()
        converse_before = self.operations.conversation_view(self.olga, "R1", NOW)
        self.assertEqual(before["head_sequence"], converse_before["head_sequence"])
        head = before["head_sequence"]
        self.operations.pause(
            self.olga, "cmd-pause-ops", "factorist", True, NOW,
            expected_head_sequence=head,
        )
        self.assertTrue(self.store.is_paused("factorist"))
        after = self.dashboard()
        self.assertGreater(after["head_sequence"], head)
        # Stale expected head is refused.
        with self.assertRaises(StaleVersion):
            self.operations.pause(
                self.olga, "cmd-pause-stale", "factorist", False, NOW,
                expected_head_sequence=head,
            )
        self.assertTrue(self.store.is_paused("factorist"))
        # Resume through the admission service (the other view's command).
        self.admission.set_pause(self.olga, "cmd-resume-adm", "factorist", False, NOW)
        self.assertFalse(self.store.is_paused("factorist"))

    def run_cli(self, *args):
        import os
        import subprocess

        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "src")
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "factorist",
                "--db",
                str(self.db),
                "--mapping",
                str(self.mapping_path),
                *args,
            ],
            capture_output=True,
            text=True,
            env=env,
        )

    def test_cli_dashboard_and_stale_pause(self):
        self.seed_accepted_w1()
        dash = self.run_cli(
            "--external-id", "os:olga",
            "dashboard",
            "--product", "factorist",
            "--window-start", WINDOW[0],
            "--window-end", WINDOW[1],
        )
        self.assertEqual(dash.returncode, 0, dash.stdout + dash.stderr)
        doc = json.loads(dash.stdout)
        self.assertEqual(
            set(doc["dimensions"]),
            {
                "productivity", "economics", "quality", "capacity",
                "autonomy", "governance", "reliability",
            },
        )
        head_before = doc["head_sequence"]
        self.operations.pause(
            self.olga, "cmd-pause-cli-test", "factorist", True, NOW,
            expected_head_sequence=head_before,
        )
        stale = self.run_cli(
            "--external-id", "os:olga",
            "pause-product",
            "--command-id", "cmd-pause-stale-cli",
            "--product", "factorist",
            "--expected-head-sequence", str(head_before),
        )
        self.assertEqual(stale.returncode, 2, stale.stdout + stale.stderr)
        self.assertEqual(json.loads(stale.stdout)["code"], "stale_version")
        self.assertTrue(self.store.is_paused("factorist"))

    def test_restricted_product_invisible(self):
        outcome, _verification = self.seed_accepted_w1()
        mallory_entry = {
            "external_id": "os:mallory",
            "principal_id": "mallory",
            "kind": "human",
            "grant_id": "grant-mallory",
            "operations": ["create_request", "read_request"],
            "products": ["other"],
            "expires_at": "2030-01-01T00:00:00Z",
            "revoked": False,
        }
        mapping = json.loads(self.mapping_path.read_text(encoding="utf-8"))
        mapping["principals"].append(mallory_entry)
        self.mapping_path.write_text(json.dumps(mapping), encoding="utf-8")
        mallory = self.actor("os:mallory")
        with self.assertRaises(NotFound):
            self.operations.dashboard(mallory, "factorist", WINDOW[0], WINDOW[1], NOW)
        with self.assertRaises(NotFound):
            self.operations.trace_attempt(mallory, outcome["attempt_id"], NOW)


if __name__ == "__main__":
    unittest.main()
