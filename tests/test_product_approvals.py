import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from factorist.approvals import ApprovalService  # noqa: E402
from factorist.store import (  # noqa: E402
    AdvisoryMode,
    DependenciesUnmet,
    Forbidden,
    InvalidPayload,
    NotFound,
    PlanRejected,
    PrerequisiteMissing,
    RequestStore,
    SelfReview,
    StaleVersion,
    UnsupportedMode,
    load_mapping,
    resolve_principal,
)

NOW = "2026-01-01T00:00:00Z"
BASE_COMMIT = "57adbdc6992ee321625d9e90100f99367bf7f61c"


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


def semantic(mode="supervised", criteria=None, work_items=None):
    return {
        "request_id": "R1",
        "product_id": "factorist",
        "mode": mode,
        "requirements": ["Reviewers need compact commit display"],
        "specification_refs": [
            {
                "source_id": "manifest-rule",
                "revision": 1,
                "digest": hashlib.sha256(b"rule").hexdigest(),
            }
        ],
        "criteria": criteria
        if criteria is not None
        else [
            "summary lines match name format first12",
            "manifest storage bytes unchanged",
        ],
        "target": {"repo": "factorist", "base_commit": BASE_COMMIT},
        "budget": {"cap": "25", "currency": "USD"},
        "allowance_exempt": True,
        "work_items": work_items
        or [
            {"work_id": "W1", "title": "Freeze examples and oracle", "depends_on": []},
            {
                "work_id": "W2",
                "title": "Implement display summary",
                "depends_on": ["W1"],
            },
        ],
    }


class ApprovalsTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.db = root / "requests.sqlite"
        self.mapping_path = root / "mapping.json"
        base_ops = ["create_request", "read_request"]
        self.mapping_path.write_text(
            json.dumps(
                {
                    "principals": [
                        entry(
                            "os:carol",
                            "carol",
                            base_ops
                            + ["create_plan", "amend_plan", "approve_requirement", "record_work_pass", "register_source"],
                        ),
                        entry("os:paula", "paula", base_ops + ["approve_requirement", "reject_plan"]),
                        entry(
                            "os:leo",
                            "leo",
                            base_ops + ["approve_plan", "approve_requirement"],
                        ),
                        entry("os:olga", "olga", base_ops + ["approve_run", "record_work_pass"]),
                        entry("os:mallory", "mallory", base_ops),
                    ]
                }
            ),
            encoding="utf-8",
        )
        self.store = RequestStore(self.db)
        self.addCleanup(self.store.close)
        self.approvals = ApprovalService(self.store)
        self.store.create_request(
            self.actor("os:carol"),
            "cmd-create-r1",
            {
                "request_id": "R1",
                "product_id": "factorist",
                "title": "Shorten manifest display",
            },
            NOW,
        )

    def actor(self, external):
        return resolve_principal(load_mapping(self.mapping_path), external)

    def create_plan(self, command_id="cmd-plan-1", **kwargs):
        return self.approvals.create_plan(
            self.actor("os:carol"), command_id, semantic(**kwargs), NOW
        )

    def approve_through_plan(self, plan_id):
        self.approvals.approve_requirement(
            self.actor("os:paula"), "cmd-approve-req", plan_id, NOW
        )
        return self.approvals.approve_plan(
            self.actor("os:leo"), "cmd-approve-plan", plan_id, NOW
        )


class DependencyGateTest(ApprovalsTestCase):
    def test_w2_blocked_until_w1_passes(self):
        plan = self.create_plan()
        self.assertEqual(plan["revision"], 1)
        shown = self.approvals.get_plan(self.actor("os:carol"), plan["plan_id"], NOW)
        states = {w["work_id"]: w["state"] for w in shown["work_items"]}
        self.assertEqual(states, {"W1": "ready", "W2": "blocked"})
        self.assertEqual(shown["status"], "proposed")

        self.approve_through_plan(plan["plan_id"])
        shown = self.approvals.get_plan(self.actor("os:carol"), plan["plan_id"], NOW)
        self.assertEqual(shown["status"], "approved")

        # W2 run approval is blocked until W1 passes.
        with self.assertRaises(DependenciesUnmet) as ctx:
            self.approvals.approve_run(
                self.actor("os:olga"), "cmd-run-w2-early", plan["plan_id"], "W2", NOW
            )
        self.assertEqual(ctx.exception.fields["unmet"], ["W1"])
        authorization = self.approvals.run_authorization("W2", plan_id=plan["plan_id"])
        self.assertFalse(authorization["authorized"])
        self.assertEqual(authorization["reason"], "dependencies_unmet")
        self.assertEqual(authorization["unmet"], ["W1"])

        # W1 needs its own run grant before a pass can be recorded.
        self.approvals.approve_run(
            self.actor("os:olga"), "cmd-run-w1", plan["plan_id"], "W1", NOW
        )
        # Creator cannot record their own work pass (self-review).
        with self.assertRaises(SelfReview):
            self.approvals.record_work_pass(
                self.actor("os:carol"), "cmd-pass-w1-self", plan["plan_id"], "W1", NOW
            )
        self.approvals.record_work_pass(self.actor("os:olga"), "cmd-pass-w1", plan["plan_id"], "W1", NOW)
        shown = self.approvals.get_plan(self.actor("os:carol"), plan["plan_id"], NOW)
        states = {w["work_id"]: w["state"] for w in shown["work_items"]}
        self.assertEqual(states, {"W1": "passed", "W2": "ready"})

        granted = self.approvals.approve_run(
            self.actor("os:olga"), "cmd-run-w2", plan["plan_id"], "W2", NOW
        )
        self.assertFalse(granted["replayed"])
        authorization = self.approvals.run_authorization("W2", plan_id=plan["plan_id"])
        self.assertTrue(authorization["authorized"])
        self.assertEqual(authorization["grant_id"], granted["grant_id"])

    def test_run_authorization_requires_separate_run_grant(self):
        plan = self.create_plan()
        self.approve_through_plan(plan["plan_id"])
        self.approvals.approve_run(
            self.actor("os:olga"), "cmd-run-w1", plan["plan_id"], "W1", NOW
        )
        self.approvals.record_work_pass(self.actor("os:olga"), "cmd-pass-w1", plan["plan_id"], "W1", NOW)
        authorization = self.approvals.run_authorization("W2", plan_id=plan["plan_id"])
        self.assertFalse(authorization["authorized"])
        self.assertEqual(authorization["reason"], "missing_run_approval")


class AuthorizationRulesTest(ApprovalsTestCase):
    def test_self_review_and_unauthorized_approval_rejected(self):
        plan = self.create_plan()
        with self.assertRaises(SelfReview):
            self.approvals.approve_requirement(
                self.actor("os:carol"), "cmd-self-req", plan["plan_id"], NOW
            )
        with self.assertRaises(Forbidden):
            self.approvals.approve_plan(
                self.actor("os:mallory"), "cmd-mallory-plan", plan["plan_id"], NOW
            )
        # Paula holds approve_requirement but not approve_plan.
        self.approvals.approve_requirement(
            self.actor("os:paula"), "cmd-approve-req", plan["plan_id"], NOW
        )
        with self.assertRaises(Forbidden):
            self.approvals.approve_plan(
                self.actor("os:paula"), "cmd-paula-plan", plan["plan_id"], NOW
            )

    def test_plan_approval_requires_requirement_approval(self):
        plan = self.create_plan()
        with self.assertRaises(PrerequisiteMissing) as ctx:
            self.approvals.approve_plan(
                self.actor("os:leo"), "cmd-approve-plan", plan["plan_id"], NOW
            )
        self.assertEqual(ctx.exception.fields["missing"], "requirement_approval")

    def test_reject_then_approve_is_refused(self):
        plan = self.create_plan()
        self.approvals.reject_plan(
            self.actor("os:paula"), "cmd-reject", plan["plan_id"], NOW
        )
        shown = self.approvals.get_plan(self.actor("os:carol"), plan["plan_id"], NOW)
        self.assertEqual(shown["status"], "rejected")
        with self.assertRaises(PlanRejected):
            self.approvals.approve_requirement(
                self.actor("os:paula"), "cmd-approve-req", plan["plan_id"], NOW
            )

    def test_approval_replay_is_idempotent(self):
        plan = self.create_plan()
        first = self.approvals.approve_requirement(
            self.actor("os:paula"), "cmd-approve-req", plan["plan_id"], NOW
        )
        second = self.approvals.approve_requirement(
            self.actor("os:paula"), "cmd-approve-req", plan["plan_id"], NOW
        )
        self.assertTrue(second["replayed"])
        self.assertEqual(second["grant_id"], first["grant_id"])


class CycleAndModeTest(ApprovalsTestCase):
    def test_cycle_and_unknown_dependency_rejected(self):
        cyclic = [
            {"work_id": "W1", "title": "a", "depends_on": ["W2"]},
            {"work_id": "W2", "title": "b", "depends_on": ["W1"]},
        ]
        with self.assertRaises(InvalidPayload):
            self.create_plan(work_items=cyclic)
        unknown = [{"work_id": "W1", "title": "a", "depends_on": ["W9"]}]
        with self.assertRaises(InvalidPayload):
            self.create_plan(command_id="cmd-plan-2", work_items=unknown)
        self_dep = [{"work_id": "W1", "title": "a", "depends_on": ["W1"]}]
        with self.assertRaises(InvalidPayload):
            self.create_plan(command_id="cmd-plan-3", work_items=self_dep)

    def test_advisory_mode_refuses_approvals(self):
        plan = self.create_plan(mode="advisory")
        with self.assertRaises(AdvisoryMode):
            self.approvals.approve_requirement(
                self.actor("os:paula"), "cmd-approve-req", plan["plan_id"], NOW
            )
        shown = self.approvals.get_plan(self.actor("os:carol"), plan["plan_id"], NOW)
        self.assertEqual(shown["status"], "proposed")

    def test_bounded_delegation_mode_refused_at_creation(self):
        with self.assertRaises(UnsupportedMode):
            self.create_plan(mode="bounded_delegation")


class AmendInvalidationTest(ApprovalsTestCase):
    def test_criterion_edit_invalidates_prior_approvals_but_keeps_them_readable(self):
        plan = self.create_plan()
        self.approve_through_plan(plan["plan_id"])
        self.approvals.approve_run(
            self.actor("os:olga"), "cmd-run-w1", plan["plan_id"], "W1", NOW
        )
        self.approvals.record_work_pass(self.actor("os:olga"), "cmd-pass-w1", plan["plan_id"], "W1", NOW)
        self.approvals.approve_run(
            self.actor("os:olga"), "cmd-run-w2", plan["plan_id"], "W2", NOW
        )
        self.assertTrue(self.approvals.run_authorization("W2", plan_id=plan["plan_id"])["authorized"])

        amended_semantic = semantic(
            criteria=["summary lines match name format first12", "storage unchanged", "extra criterion"]
        )
        amended_semantic["plan_id"] = plan["plan_id"]
        # Amend with the same work items; digests recomputed service-side.
        amended = self.approvals.amend_plan(
            self.actor("os:carol"), "cmd-amend-1", amended_semantic, NOW
        )
        self.assertEqual(amended["revision"], 2)

        # Prior approval remains readable but no longer authorizes.
        old = self.approvals.get_plan(self.actor("os:carol"), plan["plan_id"], NOW)
        self.assertEqual(old["status"], "superseded")
        self.assertTrue(any(g["kind"] == "run" for g in old["grants"]))
        authorization = self.approvals.run_authorization("W2", plan_id=plan["plan_id"])
        self.assertFalse(authorization["authorized"])
        # The old revision's grants no longer authorize (superseded),
        # and the latest revision has no approvals yet.
        self.assertEqual(authorization["reason"], "plan_superseded")
        latest = self.approvals.run_authorization("W2", plan_id=amended["plan_id"])
        self.assertEqual(latest["reason"], "missing_requirement_approval")
        self.assertEqual(latest["plan_revision"], 2)
        unscoped = self.approvals.run_authorization("W2")
        self.assertEqual(unscoped["reason"], "plan_id_required")

        # Approving the superseded revision directly is a stale conflict.
        with self.assertRaises(StaleVersion) as ctx:
            self.approvals.approve_plan(
                self.actor("os:leo"), "cmd-approve-old", plan["plan_id"], NOW
            )
        self.assertEqual(ctx.exception.fields["current_version"], 2)


class PassScopingTest(ApprovalsTestCase):
    def test_pass_does_not_carry_across_revisions(self):
        plan = self.create_plan()
        self.approve_through_plan(plan["plan_id"])
        self.approvals.approve_run(
            self.actor("os:olga"), "cmd-run-w1", plan["plan_id"], "W1", NOW
        )
        self.approvals.record_work_pass(
            self.actor("os:olga"), "cmd-pass-w1", plan["plan_id"], "W1", NOW
        )
        amended_semantic = semantic(
            criteria=["summary lines match name format first12", "storage unchanged", "extra"]
        )
        amended_semantic["plan_id"] = plan["plan_id"]
        amended = self.approvals.amend_plan(
            self.actor("os:carol"), "cmd-amend-1", amended_semantic, NOW
        )
        self.approvals.approve_requirement(
            self.actor("os:paula"), "cmd-approve-req-2", amended["plan_id"], NOW
        )
        self.approvals.approve_plan(
            self.actor("os:leo"), "cmd-approve-plan-2", amended["plan_id"], NOW
        )
        # r2's W1 has not passed: W2 run approval stays blocked.
        with self.assertRaises(DependenciesUnmet) as ctx:
            self.approvals.approve_run(
                self.actor("os:olga"), "cmd-run-w2-r2", amended["plan_id"], "W2", NOW
            )
        self.assertEqual(ctx.exception.fields["unmet"], ["W1"])
        shown = self.approvals.get_plan(
            self.actor("os:carol"), amended["plan_id"], NOW
        )
        states = {w["work_id"]: w["state"] for w in shown["work_items"]}
        self.assertEqual(states["W1"], "ready")

    def test_cross_kind_command_reuse_rejected(self):
        from factorist.store import ChangedPayload

        plan = self.create_plan()
        self.approvals.approve_requirement(
            self.actor("os:leo"), "cmd-shared", plan["plan_id"], NOW
        )
        with self.assertRaises(ChangedPayload):
            self.approvals.approve_plan(
                self.actor("os:leo"), "cmd-shared", plan["plan_id"], NOW
            )

    def test_approval_replay_after_rejection_reports_status(self):
        plan = self.create_plan()
        self.approvals.approve_requirement(
            self.actor("os:paula"), "cmd-req-1", plan["plan_id"], NOW
        )
        self.approvals.reject_plan(
            self.actor("os:paula"), "cmd-reject-1", plan["plan_id"], NOW
        )
        # Carol lacks approve_requirement? No: she has it (self-review
        # fixture) — replay must use Paula's original command.
        replayed = self.approvals.approve_requirement(
            self.actor("os:paula"), "cmd-req-1", plan["plan_id"], NOW
        )
        self.assertTrue(replayed["replayed"])
        self.assertEqual(replayed.get("plan_status"), "rejected")

    def test_specification_drift_rejected(self):
        self.store.register_source(
            self.actor("os:carol"),
            "cmd-reg-rule",
            {
                "source_id": "manifest-rule",
                "product_id": "factorist",
                "scope_type": "product",
                "locator": "file:rule.txt",
                "digest": hashlib.sha256(b"rule").hexdigest(),
                "authority_class": "mandatory",
                "custodian": "workspace-maintainers",
                "supersedes_revision": 0,
            },
            NOW,
        )
        drifted = semantic()
        drifted["specification_refs"] = [
            {
                "source_id": "manifest-rule",
                "revision": 1,
                "digest": hashlib.sha256(b"other").hexdigest(),
            }
        ]
        with self.assertRaises(InvalidPayload):
            self.approvals.create_plan(
                self.actor("os:carol"), "cmd-plan-drift", drifted, NOW
            )

    def test_amend_mode_change_rejected(self):
        plan = self.create_plan()
        changed = semantic(mode="advisory")
        changed["plan_id"] = plan["plan_id"]
        with self.assertRaises(InvalidPayload):
            self.approvals.amend_plan(
                self.actor("os:carol"), "cmd-amend-mode", changed, NOW
            )

    def test_empty_criteria_rejected(self):
        with self.assertRaises(InvalidPayload):
            self.create_plan(criteria=[])


class MigrationV5Test(ApprovalsTestCase):
    def test_v4_store_migrates_to_v5(self):
        self.create_plan()
        self.store.close()
        raw = __import__("sqlite3").connect(self.db)
        raw.execute("ALTER TABLE facts DROP COLUMN entity_id")
        raw.execute("PRAGMA user_version=4")
        raw.commit()
        raw.close()
        reopened = RequestStore(self.db)
        version = reopened._conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(version, 22)
        shown = ApprovalService(reopened).get_plan(
            self.actor("os:carol"), "R1-plan-r1", NOW
        )
        self.assertEqual(shown["revision"], 1)
        reopened.close()
        self.store = RequestStore(self.db)
        self.addCleanup(self.store.close)


class CliApprovalsTest(ApprovalsTestCase):
    def run_cli(self, *args):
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

    def test_cli_create_show_and_check_flow(self):
        payload_path = Path(self.tmp.name) / "plan.json"
        payload_path.write_text(json.dumps(semantic()), encoding="utf-8")
        created = self.run_cli(
            "--external-id", "os:carol",
            "create-plan",
            "--command-id", "cmd-plan-1",
            "--payload-file", str(payload_path),
        )
        self.assertEqual(created.returncode, 0, created.stdout + created.stderr)
        plan_id = json.loads(created.stdout)["plan_id"]
        shown = self.run_cli(
            "--external-id", "os:carol", "show-plan", "--plan-id", plan_id
        )
        self.assertEqual(shown.returncode, 0, shown.stdout + shown.stderr)
        self.assertEqual(json.loads(shown.stdout)["status"], "proposed")
        check = self.run_cli(
            "--external-id", "os:carol",
            "check-run-authorization",
            "--plan-id", plan_id,
            "--work-id", "W2",
        )
        self.assertEqual(check.returncode, 2, check.stdout + check.stderr)
        self.assertFalse(json.loads(check.stdout)["authorized"])


if __name__ == "__main__":
    unittest.main()
