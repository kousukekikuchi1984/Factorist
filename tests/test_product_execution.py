import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from factorist.admission import AdmissionService  # noqa: E402
from factorist.approvals import ApprovalService  # noqa: E402
from factorist.execution import ExecutionService, HostAdapterBinding  # noqa: E402
from factorist.store import (  # noqa: E402
    AdmissionDenied,
    DuplicateRequest,
    RequestStore,
    SelectorMismatch,
    load_mapping,
    resolve_principal,
)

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


class FakeAllocist:
    def route(self, document):
        binding = {
            "resource": "A",
            "agent": "agent1",
            "model": "m",
            "selector": "demo/m",
            "provider": "vendor",
            "account": "acct",
            "profile": "isolated",
        }
        return (0, {"outcome": {"kind": "Selected", "binding": binding}}, "")


class CompletedProcess:
    def __init__(self, returncode, stdout, stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class FakeDelegist:
    """Simulates Delegist + mock ACP: edits cwd files per scenario."""

    def __init__(self, binary, log_path, modifies=None, receipt=None,
                 report=None, exit_code=0, stdout_override=None,
                 report_layout="direct", decoy_report=False, symlink=None,
                 git_hook=False):
        self.binary = str(binary)
        self.log_path = Path(log_path)
        self.report_layout = report_layout
        self.decoy_report = decoy_report
        self.symlink = symlink
        self.git_hook = git_hook
        self.modifies = modifies or {"scripts/validate_manifest.py": "# patched\n"}
        self.receipt = receipt if receipt is not None else {
            "status": "completed",
            "id": "exec-1",
            "report": "exec-1/report.json",
        }
        self.report = report if report is not None else {
            # Pinned Delegist model_selection shape (explicit runs).
            "model_selection": {
                "version": 1,
                "requested": "demo/m",
                "selected_before": "demo/m",
                "selected_after": "demo/m",
                "selection_changed": False,
                "dispatch_attempted": True,
                "effective": None,
                "effective_source": None,
                "first_effective_mismatch": None,
                "compliance": "unverified",
                "strict_enforcement": False,
            },
            "exit_code": 0,
        }
        self.exit_code = exit_code
        self.stdout_override = stdout_override
        self.calls = 0
        # P12-AC01: synthetic mediated adapter (one internal send
        # per invocation routed through the trusted sender), version-bound
        # to the catalog adapter version used by the fixtures.
        self.fanout_enforcement = "mediated"
        self.adapter_version = "2.13.0"
        self._internal_sender = None

    def set_internal_sender(self, sender):
        self._internal_sender = sender

    def run_once(self, argv, env, timeout=600):
        self.calls += 1
        if self._internal_sender is not None:
            self._internal_sender("req-1")
        with self.log_path.open("a", encoding="utf-8") as handle:
            handle.write("launch\n")
        cwd = Path(argv[argv.index("--cwd") + 1])
        home = Path(env["HOME"])
        for relative, content in self.modifies.items():
            target = cwd / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if content is None:
                target.unlink(missing_ok=True)
            else:
                target.write_text(content, encoding="utf-8")
        if self.symlink is not None:
            relative, target = self.symlink
            link_path = cwd / relative
            link_path.parent.mkdir(parents=True, exist_ok=True)
            link_path.symlink_to(target)
        if self.git_hook:
            hook_path = cwd / ".git" / "hooks" / "pre-commit"
            hook_path.parent.mkdir(parents=True, exist_ok=True)
            hook_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        if self.report is not None and self.receipt.get("report"):
            if self.report_layout == "platform":
                report_path = home / ".local" / "share" / "delegist" / self.receipt["report"]
            else:
                report_path = home / self.receipt["report"]
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_text(json.dumps(self.report), encoding="utf-8")
            if self.decoy_report:
                decoy = home / ".config" / "delegist" / self.receipt["report"]
                decoy.parent.mkdir(parents=True, exist_ok=True)
                decoy.write_text(
                    json.dumps(
                        {
                            "model_selection": {
                                "requested": "demo/m",
                                "selected_after": "demo/m",
                                "compliance": "unverified",
                            },
                            "exit_code": 0,
                        }
                    ),
                    encoding="utf-8",
                )
        stdout = self.stdout_override
        if stdout is None:
            stdout = json.dumps(self.receipt)
        return CompletedProcess(self.exit_code, stdout)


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


BASE_OPS = ["create_request", "read_request"]


class ExecutionTestCase(unittest.TestCase):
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
                        entry("os:carol", "carol", BASE_OPS + ["create_plan", "amend_plan"]),
                        entry(
                            "os:paula",
                            "paula",
                            BASE_OPS + ["approve_requirement"],
                        ),
                        entry("os:leo", "leo", BASE_OPS + ["approve_plan"]),
                        entry(
                            "os:olga",
                            "olga",
                            BASE_OPS
                            + ["approve_run", "record_work_pass", "admit", "execute", "set_pause", "record_observation", "reconcile_attempt", "stop_attempt", "confirm_containment", "inspect_attempt"],
                        ),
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
        self.fake = FakeDelegist(
            self.adapter_path, root / "launches.log"
        )
        # TB03: host binding names the concrete catalog identity
        # exactly as admission persists it (launcher/executable/
        # version); FakeDelegist is the host-owned mediated double.
        self.host_binding = HostAdapterBinding(
            launcher_agent="codex", adapter_executable="codex-acp",
            adapter_version="2.13.0", fanout_enforcement="mediated")
        self.service = ExecutionService(
            self.store, self.fake, self.target, self.adapter_path, root / "workspaces",
            max_snapshot_age_seconds=3600,
         synthetic_clock=True, host_adapter_binding=self.host_binding)
        self.prepare_plan_admission()

    def _git(self, *args):
        result = subprocess.run(
            ["git", "-C", str(self.target), *args],
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip()

    def actor(self, external="os:olga"):
        return resolve_principal(load_mapping(self.mapping_path), external)

    def prepare_plan_admission(self):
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
                "target": {"repo": "factorist", "base_commit": self.base_commit, "allowed_paths": ["scripts/validate_manifest.py"]},
                "budget": {"cap": "25", "currency": "USD"},
                "allowance_exempt": True,
                "route_authority": {"approved_account": "acct", "permitted_bindings": [{"resource": "A", "selector": "demo/m"}]},
                "work_items": [
                    {"work_id": "W1", "title": "Implement", "depends_on": []}
                ],
            },
            NOW,
        )
        self.plan_id = plan["plan_id"]
        self.approvals.approve_requirement(
            self.actor("os:paula"), "cmd-req", self.plan_id, NOW
        )
        self.approvals.approve_plan(
            self.actor("os:leo"), "cmd-plan-ok", self.plan_id, NOW
        )
        self.approvals.approve_run(
            self.actor("os:olga"), "cmd-run-w1", self.plan_id, "W1", NOW
        )
        self.admission_result = self.admission.admit(
            self.actor(),
            "cmd-admit-1",
            {
                "request_id": "R1",
                "plan_id": self.plan_id,
                "work_id": "W1",
                "product_id": "factorist",
                "allocist_input": FIXTURE,
                "required_account": "acct",
            },
            NOW,
        )

    def execute_payload(self, **overrides):
        payload = {
            "admission_id": self.admission_result["admission_id"],
            "plan_id": self.plan_id,
            "work_id": "W1",
            "product_id": "factorist",
            "selector": "demo/m",
            "expected_base_commit": self.base_commit,
            "target": {"repo": "factorist", "base_commit": self.base_commit, "allowed_paths": ["scripts/validate_manifest.py"]},
            "allowed_paths": ["scripts/validate_manifest.py"],
            "freshness_evidence": {
                "evaluated_at": FIXTURE["evaluated_at"],
                "availability": FIXTURE["state"]["resources"]["A"]["availability"],
                "discovery": FIXTURE["state"]["resources"]["A"]["discovery"],
            },
        }
        payload.update(overrides)
        return payload

    def launches(self):
        log = Path(self.tmp.name) / "launches.log"
        if not log.exists():
            return 0
        return len([line for line in log.read_text(encoding="utf-8").splitlines() if line])

    def test_happy_path_completed_one_launch(self):
        outcome = self.service.execute(
            self.actor(), "cmd-exec-1", self.execute_payload(), NOW
        )
        self.assertEqual(outcome["state"], "completed")
        self.assertEqual(outcome["receipt_status"], "completed")
        self.assertEqual(outcome["dispatcher_exit"], 0)
        self.assertEqual(outcome["adapter_exit"], 0)
        self.assertEqual(outcome["identity_evidence"], "present")
        self.assertEqual(outcome["patch_paths"], ["scripts/validate_manifest.py"])
        self.assertEqual(outcome["hold_reasons"], [])
        # Digests are independently recomputed, not merely present.
        from factorist.execution import _tree_digest, tree_snapshot

        self.assertEqual(
            outcome["tree_digest_before"], _tree_digest(tree_snapshot(self.target))
        )
        self.assertNotEqual(
            outcome["tree_digest_before"], outcome["tree_digest_after"]
        )
        expected_patch_digest = hashlib.sha256(
            json.dumps(
                [
                    {
                        "path": "scripts/validate_manifest.py",
                        "before": hashlib.sha256(b"# original validator\n").hexdigest(),
                        "after": hashlib.sha256(b"# patched\n").hexdigest(),
                    }
                ],
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        self.assertEqual(outcome["patch_digest"], expected_patch_digest)
        self.assertEqual(self.launches(), 1)
        # Original pinned target untouched (worker is an isolated copy).
        status = self._git("status", "--porcelain")
        self.assertEqual(status, "")
        report_ref = outcome["report_ref"]
        self.assertEqual(report_ref, "exec-1/report.json")
        self.assertFalse(Path(report_ref).is_absolute())

    def test_replay_does_not_relaunch(self):
        first = self.service.execute(
            self.actor(), "cmd-exec-1", self.execute_payload(), NOW
        )
        second = self.service.execute(
            self.actor(), "cmd-exec-1", self.execute_payload(), NOW
        )
        self.assertTrue(second["replayed"])
        self.assertEqual(second["attempt_id"], first["attempt_id"])
        self.assertEqual(self.launches(), 1)

    def test_selector_mismatch_rejected_before_launch(self):
        with self.assertRaises(SelectorMismatch):
            self.service.execute(
                self.actor(),
                "cmd-exec-bad-selector",
                self.execute_payload(selector="demo/other"),
                NOW,
            )
        self.assertEqual(self.launches(), 0)
        self.assertIsNone(self.store.find_attempt_by_work(self.plan_id, "W1"))

    def test_unauthorized_path_held(self):
        self.fake.modifies = {"README.md": "tampered\n"}
        outcome = self.service.execute(
            self.actor(), "cmd-exec-unauth", self.execute_payload(), NOW
        )
        self.assertEqual(outcome["state"], "held")
        self.assertIn("unauthorized_paths", outcome["hold_reasons"])
        self.assertEqual(outcome["unauthorized_paths"], ["README.md"])

    def test_missing_identity_evidence_held(self):
        self.fake.report = None
        outcome = self.service.execute(
            self.actor(), "cmd-exec-noid", self.execute_payload(), NOW
        )
        self.assertEqual(outcome["state"], "held")
        self.assertIn("missing_identity_evidence", outcome["hold_reasons"])

    def test_model_substitution_held(self):
        self.fake.report = {
            "model_selection": {
                "requested": "demo/m",
                "selected_after": "demo/other",
                "compliance": "unverified",
            },
            "exit_code": 0,
        }
        outcome = self.service.execute(
            self.actor(), "cmd-exec-sub", self.execute_payload(), NOW
        )
        self.assertEqual(outcome["state"], "held")
        self.assertIn("model_substitution", outcome["hold_reasons"])

    def test_effective_model_mismatch_held(self):
        self.fake.report = {
            "model_selection": {
                "requested": "demo/m",
                "selected_after": "demo/m",
                "effective": "demo/other",
                "first_effective_mismatch": True,
                "compliance": "unverified",
            },
            "exit_code": 0,
        }
        outcome = self.service.execute(
            self.actor(), "cmd-exec-effmismatch", self.execute_payload(), NOW
        )
        self.assertEqual(outcome["state"], "held")
        self.assertIn("model_substitution", outcome["hold_reasons"])

    def test_usage_requested_model_mismatch_held(self):
        self.fake.report = {
            "model_selection": {
                "requested": "demo/m",
                "selected_after": "demo/m",
                "compliance": "unverified",
            },
            "worker_usage": {"requested_model": "demo/other"},
            "exit_code": 0,
        }
        outcome = self.service.execute(
            self.actor(), "cmd-exec-usagemismatch", self.execute_payload(), NOW
        )
        self.assertEqual(outcome["state"], "held")
        self.assertIn("model_substitution", outcome["hold_reasons"])

    def test_report_without_model_selection_held_insufficient(self):
        # P12-Q/D4: a present report with no model_selection is
        # insufficient proof (held), never a completion.
        self.fake.report = {"exit_code": 0}
        outcome = self.service.execute(
            self.actor(), "cmd-exec-nomodelsel", self.execute_payload(), NOW
        )
        self.assertEqual(outcome["identity_evidence"], "present")
        self.assertEqual(outcome["state"], "held")
        self.assertIn("missing_identity_evidence", outcome["hold_reasons"])
        self.assertEqual(outcome["receipt_status"], "completed")

    def test_selected_before_mismatch_held_violation(self):
        # P12-Q/D4: selected_before is compared like selected_after.
        self.fake.report = {
            "model_selection": {
                "requested": "demo/m",
                "selected_before": "demo/other",
                "selected_after": "demo/m",
                "compliance": "unverified",
            },
            "exit_code": 0,
        }
        outcome = self.service.execute(
            self.actor(), "cmd-exec-selbefore", self.execute_payload(), NOW
        )
        self.assertEqual(outcome["state"], "held")
        self.assertIn("model_substitution", outcome["hold_reasons"])
        self.assertIn("selected_before_mismatch", outcome["hold_reasons"])
        self.assertEqual(outcome["receipt_status"], "completed")

    def test_unknown_receipt_held(self):
        self.fake.stdout_override = "not json at all"
        self.fake.exit_code = 2
        outcome = self.service.execute(
            self.actor(), "cmd-exec-unknown", self.execute_payload(), NOW
        )
        self.assertEqual(outcome["state"], "held")
        self.assertIn("unknown_outcome", outcome["hold_reasons"])
        self.assertEqual(outcome["dispatcher_exit"], 2)
        self.assertIsNone(outcome["adapter_exit"])

    def test_freshness_expired_by_dispatch_denied_no_launch(self):
        # P12-N: evidence fresh at admission but expired by the
        # later dispatch time denies before launch; the prepared
        # intent remains for the never-started path, no attempt.
        # Exactly at fixture expiry (age == bound, so not stale):
        # expiry-at-admission is the isolating reason.
        later = "2026-01-01T00:50:00Z"
        with self.assertRaises(AdmissionDenied) as ctx:
            self.service.execute(
                self.actor(), "cmd-exec-stale-dispatch", self.execute_payload(), later
            )
        self.assertEqual(
            ctx.exception.fields["reason"], "availability_expired_by_admission"
        )
        self.assertEqual(self.launches(), 0)
        self.assertIsNone(self.store.find_attempt_by_work(self.plan_id, "W1"))
        # The prepared intent is preserved for never-started proof.
        intent = self.store.get_intent_by_admission(
            self.admission_result["admission_id"]
        )
        self.assertEqual(intent["state"], "prepared")
        # The admitted bound is persisted on the admission record.
        admission = self.store.get_admission(
            self.actor(), self.admission_result["admission_id"], NOW
        )
        self.assertEqual(admission["max_snapshot_age_seconds"], 3600)

    def test_persisted_admission_bound_applies_without_service_bound(self):
        # The bound recorded on the admission (schema v12) governs
        # dispatch even when this service instance has none.
        unbound = ExecutionService(
            self.store, self.fake, self.target, self.adapter_path,
            Path(self.tmp.name) / "workspaces-unbound",
         synthetic_clock=True)
        outcome = unbound.execute(
            self.actor(), "cmd-exec-persisted-bound", self.execute_payload(), NOW
        )
        self.assertEqual(outcome["state"], "completed")
        self.assertEqual(self.launches(), 1)

    def test_missing_freshness_evidence_denied_when_bound_configured(self):
        payload = self.execute_payload()
        del payload["freshness_evidence"]
        with self.assertRaises(AdmissionDenied) as ctx:
            self.service.execute(
                self.actor(), "cmd-exec-nofresh", payload, NOW
            )
        self.assertEqual(
            ctx.exception.fields["reason"], "freshness_evidence_missing"
        )
        self.assertEqual(self.launches(), 0)
        self.assertIsNone(self.store.find_attempt_by_work(self.plan_id, "W1"))

    def test_fanout_above_bound_denied_before_sender(self):
        # P12-P: admission records request_bound=1; a dispatch
        # declaring 2 internal calls is denied before any launch.
        # Free the single slot first: execute + reconcile the
        # harness's rev1 W1 admission.
        first = self.service.execute(
            self.actor(), "cmd-exec-w1-prelude", self.execute_payload(), NOW
        )
        self.assertEqual(first["state"], "completed")
        self.service.reconcile(
            self.actor(), "cmd-reconcile-w1", first["attempt_id"],
            "accept_outcome", NOW,
        )
        # Add W2 by amending the plan (revision bump), then
        # authorize it so the allowance admission can target it.
        amended = self.approvals.amend_plan(
            self.actor("os:carol"),
            "cmd-plan-amend-w2",
            {
                "plan_id": self.plan_id,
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
                "target": {"repo": "factorist", "base_commit": self.base_commit, "allowed_paths": ["scripts/validate_manifest.py"]},
                "budget": {"cap": "25", "currency": "USD"},
                "allowance_policy": {
                    "mode": "windowed",
                    "allowance_key": "allowance:synthetic-shared-001",
                    "sharing": "shared",
                    "scope_id": "scope:factorist",
                    "unit": "request",
                    "denominator": 100,
                    "window": {
                        "kind": "fixed",
                        "start": "2025-01-01T00:00:00Z",
                        "end": "2030-01-01T00:00:00Z",
                    },
                    "enforcement": "provider_enforced",
                    "budget_revision_digest": self.store.get_plan(
                        self.actor(), self.plan_id, NOW
                    )["budget_digest"],
                    "max_requests_per_operation": 3,
                },
                "work_items": [
                    {"work_id": "W1", "title": "Implement", "depends_on": []},
                    {"work_id": "W2", "title": "Follow-up", "depends_on": ["W1"]},
                ],
            },
            NOW,
        )
        new_plan_id = amended["plan_id"]
        self.approvals.approve_requirement(
            self.actor("os:paula"), "cmd-req-w2", new_plan_id, NOW
        )
        self.approvals.approve_plan(
            self.actor("os:leo"), "cmd-planok-w2", new_plan_id, NOW
        )
        self.approvals.approve_run(
            self.actor("os:olga"), "cmd-run-w1-rev2", new_plan_id, "W1", NOW
        )
        self.approvals.record_work_pass(
            self.actor("os:olga"), "cmd-pass-w1", new_plan_id, "W1", NOW
        )
        self.approvals.approve_run(
            self.actor("os:olga"), "cmd-run-w2", new_plan_id, "W2", NOW
        )
        policy = {
            "mode": "windowed",
            "allowance_key": "allowance:synthetic-shared-001",
            "sharing": "shared",
            "scope_id": "scope:factorist",
            "unit": "request",
            "denominator": 100,
            "window": {
                "kind": "fixed",
                "start": "2025-01-01T00:00:00Z",
                "end": "2030-01-01T00:00:00Z",
            },
            "enforcement": "provider_enforced",
            "budget_revision_digest": self.store.get_plan(
                self.actor(), new_plan_id, NOW
            )["budget_digest"],
            "max_requests_per_operation": 3,
        }
        evidence = {
            "status": "measured",
            "value": 1,
            "unit": "request",
            "coverage": "whole_attempt",
            "source_kind": "provider_entitlement",
            "observed_at": "2025-12-31T00:00:00Z",
            "expires_at": "2027-01-01T00:00:00Z",
            "other_consumption": 0,
        }
        admitted = self.admission.admit(
            self.actor(),
            "cmd-admit-w2-fanout",
            {
                "request_id": "R1",
                "plan_id": new_plan_id,
                "work_id": "W2",
                "product_id": "factorist",
                "required_account": "acct",
                "allocist_input": FIXTURE,
                "allowance_policy": policy,
                "allowance_evidence": evidence,
                "allowance_operation": {
                    "operation_id": "op-fanout-1",
                    "max_bound": 10,
                    "request_bound": 1,
                },
            },
            NOW,
        )
        self.assertTrue(admitted["admitted"], admitted)
        payload = self.execute_payload(
            admission_id=admitted["admission_id"], plan_id=new_plan_id,
            work_id="W2", internal_calls=2,
        )
        # P12-RM06: the caller estimate (2) is no longer consulted
        # as proof — the trusted CountingSender enforces bound 1
        # at the adapter boundary, so this dispatches exactly
        # once with internal_calls observed == 1. The bound is
        # proven by the reservation row, not the payload field.
        outcome = self.service.execute(self.actor(), "cmd-exec-fanout", payload, NOW)
        self.assertEqual(outcome["state"], "completed", outcome)
        self.assertEqual(outcome["internal_calls"], 1)
        # Prelude W1 + this dispatch = 2 launches, 1 internal call.
        self.assertEqual(self.launches(), 2)

    def test_paused_denied_before_launch(self):
        self.admission.set_pause(self.actor(), "cmd-pause", "factorist", True, NOW)
        with self.assertRaises(AdmissionDenied) as ctx:
            self.service.execute(
                self.actor(), "cmd-exec-paused", self.execute_payload(), NOW
            )
        self.assertEqual(ctx.exception.fields["reason"], "paused")
        self.assertEqual(self.launches(), 0)

    def test_dirty_target_denied_before_launch(self):
        (self.target / "README.md").write_text("dirty\n", encoding="utf-8")
        with self.assertRaises(AdmissionDenied) as ctx:
            self.service.execute(
                self.actor(), "cmd-exec-dirty", self.execute_payload(), NOW
            )
        self.assertEqual(ctx.exception.fields["reason"], "target_not_clean")
        self.assertEqual(self.launches(), 0)

    def test_base_commit_mismatch_denied(self):
        with self.assertRaises(AdmissionDenied) as ctx:
            self.service.execute(
                self.actor(),
                "cmd-exec-base",
                self.execute_payload(
                    expected_base_commit="0" * 40,
                    target={"repo": "factorist", "base_commit": "0" * 40},
                ),
                NOW,
            )
        self.assertEqual(ctx.exception.fields["reason"], "target_mismatch")
        self.assertEqual(self.launches(), 0)

    def test_symlink_and_git_hook_changes_held(self):
        outside = Path(self.tmp.name) / "outside.txt"
        outside.write_text("outside\n", encoding="utf-8")
        self.fake.symlink = ("link-out", str(outside))
        outcome = self.service.execute(
            self.actor(), "cmd-exec-link", self.execute_payload(), NOW
        )
        self.assertEqual(outcome["state"], "held")
        self.assertIn("link-out", outcome["patch_paths"])

    def test_git_hook_tamper_held(self):
        self.fake.git_hook = True
        outcome = self.service.execute(
            self.actor(), "cmd-exec-hook", self.execute_payload(), NOW
        )
        self.assertEqual(outcome["state"], "held")
        self.assertIn(".git", outcome["patch_paths"])

    def test_allowed_file_prefix_trick_held(self):
        self.fake.modifies = {
            "scripts/validate_manifest.py": None,
            "scripts/validate_manifest.py/evil.py": "evil\n",
        }
        outcome = self.service.execute(
            self.actor(), "cmd-exec-prefix", self.execute_payload(), NOW
        )
        self.assertEqual(outcome["state"], "held")
        self.assertIn(
            "scripts/validate_manifest.py/evil.py", outcome["unauthorized_paths"]
        )

    def test_contradictory_report_status_held_unknown(self):
        self.fake.report = {
            "status": "failed",
            "model_selection": {
                "requested": "demo/m",
                "selected_after": "demo/m",
                "compliance": "unverified",
            },
            "exit_code": 0,
        }
        outcome = self.service.execute(
            self.actor(), "cmd-exec-contra", self.execute_payload(), NOW
        )
        self.assertEqual(outcome["state"], "held")
        self.assertIn("unknown_outcome", outcome["hold_reasons"])

    def test_platform_report_layout_preferred_over_decoy(self):
        self.fake.report_layout = "platform"
        self.fake.decoy_report = True
        self.fake.report = {
            "model_selection": {
                "requested": "demo/m",
                "selected_after": "demo/other",
                "compliance": "unverified",
            },
            "exit_code": 0,
        }
        outcome = self.service.execute(
            self.actor(), "cmd-exec-platform", self.execute_payload(), NOW
        )
        self.assertEqual(outcome["state"], "held")
        self.assertIn("model_substitution", outcome["hold_reasons"])
        self.assertTrue(
            outcome["report_ref"].startswith(".local/share/delegist/"),
            outcome["report_ref"],
        )

    def test_target_mismatch_denied_before_launch(self):
        with self.assertRaises(AdmissionDenied) as ctx:
            self.service.execute(
                self.actor(),
                "cmd-exec-target",
                self.execute_payload(
                    target={"repo": "factorist", "base_commit": "0" * 40}
                ),
                NOW,
            )
        self.assertEqual(ctx.exception.fields["reason"], "target_mismatch")
        self.assertEqual(self.launches(), 0)

    def test_bad_prompt_does_not_brick_work_item(self):
        from factorist.store import InvalidPayload

        with self.assertRaises(InvalidPayload):
            self.service.execute(
                self.actor(),
                "cmd-exec-badprompt",
                self.execute_payload(prompt=123),
                NOW,
            )
        outcome = self.service.execute(
            self.actor(), "cmd-exec-badprompt", self.execute_payload(), NOW
        )
        self.assertEqual(outcome["state"], "completed")

    def test_pause_rechecked_after_prepared(self):
        store = self.store

        def hook(point):
            if point == "before_commit":
                store._conn.execute(
                    "INSERT INTO pauses (product_id, paused, updated_by, updated_at)"
                    " VALUES ('factorist', 1, 'hook', '2026-01-01T00:00:00Z')"
                    " ON CONFLICT(product_id) DO UPDATE SET paused = 1"
                )

        original = store._fault_hook
        store._fault_hook = hook
        try:
            outcome = self.service.execute(
                self.actor(), "cmd-exec-pausecheck", self.execute_payload(), NOW
            )
        finally:
            store._fault_hook = original
        self.assertEqual(outcome["state"], "held")
        self.assertIn("paused_before_launch", outcome["hold_reasons"])
        self.assertEqual(self.launches(), 0)

    def test_allowlist_mismatch_denied_before_launch(self):
        with self.assertRaises(AdmissionDenied) as ctx:
            self.service.execute(
                self.actor(),
                "cmd-exec-allowlist",
                self.execute_payload(allowed_paths=["greeting.txt"]),
                NOW,
            )
        self.assertEqual(ctx.exception.fields["reason"], "allowlist_mismatch")
        self.assertEqual(self.launches(), 0)

    def test_second_execute_new_command_rejected_duplicate(self):
        self.service.execute(
            self.actor(), "cmd-exec-1", self.execute_payload(), NOW
        )
        with self.assertRaises(DuplicateRequest):
            self.service.execute(
                self.actor(), "cmd-exec-2", self.execute_payload(), NOW
            )
        self.assertEqual(self.launches(), 1)


if __name__ == "__main__":
    unittest.main()
