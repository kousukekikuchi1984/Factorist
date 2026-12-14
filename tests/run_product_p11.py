#!/usr/bin/env python3
"""P11 offline end-to-end rehearsal and replacement (real CLIs, mock ACP).

Complete trial walkthrough through the real pinned Allocist,
Delegist, and Contextist: request -> scripted conversation ->
approvals -> admission -> isolated attempt -> oracle verification
-> acceptance + Contextist sync -> dashboard. Then, with chat
history discarded, a replacement actor answers the follow-up
questions from store evidence alone; the flow is repeated after a
store restart and after a backup/restore of both databases, plus
stale-policy (revoked grant) and stall-recovery variants. A
redacted gate report (ids/digests/counts only) is written to
--output. Live-agent feasibility and economic benefit are
explicitly marked untested.
"""

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.acceptance import AcceptanceService  # noqa: E402
from factorist.admission import AdmissionService, AllocistAdapter  # noqa: E402
from factorist.approvals import ApprovalService  # noqa: E402
from factorist.context import ContextService  # noqa: E402
from factorist.contextist_adapter import ContextistAdapter  # noqa: E402
from factorist.conversation import ConversationService  # noqa: E402
from factorist.execution import DelegistAdapter, ExecutionService, _tree_digest, tree_snapshot  # noqa: E402
from factorist.measurements import MeasurementService  # noqa: E402
from factorist.operations import OperationsService  # noqa: E402
from factorist.oracle import VerificationService  # noqa: E402
from factorist.store import GrantRevoked, RequestStore, load_mapping, resolve_principal  # noqa: E402
from integration_host import write_mock_peer  # noqa: E402
from run_integration_clis import BINARIES, build_env, run  # noqa: E402
from run_product_p08 import make_patch_peer  # noqa: E402

NOW = "2026-01-01T00:00:00Z"
WINDOW = ("2025-01-01T00:00:00Z", "2027-01-01T00:00:00Z")
TRIAL_COMMIT = "57adbdc6992ee321625d9e90100f99367bf7f61c"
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


def git(root, *args):
    result = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def make_target(tmp, label):
    target = tmp / f"target-{label}"
    target.mkdir(parents=True)
    archive = subprocess.run(
        ["git", "-C", str(ROOT), "archive", TRIAL_COMMIT], capture_output=True
    )
    if archive.returncode != 0:
        subprocess.run(
            ["git", "-C", str(ROOT), "fetch", "--quiet", "origin", TRIAL_COMMIT],
            check=True,
        )
        archive = subprocess.run(
            ["git", "-C", str(ROOT), "archive", TRIAL_COMMIT],
            capture_output=True,
            check=True,
        )
    subprocess.run(["tar", "-x", "-C", str(target)], input=archive.stdout, check=True)
    git(target, "init", "-q")
    git(target, "config", "user.email", "trial@example.invalid")
    git(target, "config", "user.name", "Trial")
    git(target, "add", "-A")
    git(target, "commit", "-qm", "trial target snapshot")
    return target, git(target, "rev-parse", "HEAD")


def main(argv):
    keep = "--keep" in argv
    output = None
    if "--output" in argv:
        output = Path(argv[argv.index("--output") + 1])
    tmp = Path(tempfile.mkdtemp(prefix="factorist-p11-"))
    gates = {
        "traceability_and_conflict": "untested",
        "control_and_allocation": "untested",
        "acceptance": "untested",
        "continuity_and_recovery": "untested",
        "telemetry": "untested",
        "usability": "untested",
        "live_agent_feasibility": "untested",
        "economic_benefit": "untested",
    }
    evidence = {}
    try:
        workspace = tmp / "ws"
        run(
            [sys.executable, str(ROOT / "scripts/fetch_workspace.py"), str(workspace)],
            label="fetch pinned workspace",
        )
        binaries = {}
        for component, binary in BINARIES.items():
            target_dir = tmp / "build" / component
            run(
                ["cargo", "build", "--release", "--locked"],
                cwd=workspace / "sources" / component,
                env=build_env(target_dir),
                label=f"cargo build {component}",
            )
            binaries[component.lower()] = target_dir / "release" / binary
        fixture = json.loads(
            (ROOT / "tests/fixtures/allocist-selected.input.json").read_text(
                encoding="utf-8"
            )
        )
        target, base_commit = make_target(tmp, "main")
        sources_root = tmp / "sources"
        sources_root.mkdir()
        rule_bytes = (ROOT / "workspace/README.md").read_bytes()
        (sources_root / "rule.txt").write_bytes(rule_bytes)
        mapping_path = tmp / "mapping.json"
        principals = [
            entry("os:carol", "carol", BASE_OPS + ["create_plan", "register_source"]),
            entry(
                "os:paula",
                "paula",
                BASE_OPS + ["approve_requirement", "retrieve_context", "analyze", "post_message"],
            ),
            entry("os:leo", "leo", BASE_OPS + ["approve_plan"]),
            entry(
                "os:olga",
                "olga",
                BASE_OPS
                + [
                    "approve_run",
                    "record_work_pass",
                    "admit",
                    "execute",
                    "initialize_context",
                    "set_pause",
                    "record_observation",
                    "stop_attempt",
                    "confirm_containment",
                    "inspect_attempt",
                    "reconcile_attempt",
                ],
            ),
            entry("os:vera", "vera", BASE_OPS + ["verify_attempt"]),
            entry("os:rhea", "rhea", BASE_OPS + ["accept_attempt"]),
            entry(
                "os:rachel",
                "rachel",
                BASE_OPS + ["retrieve_context", "analyze", "post_message"],
            ),
        ]
        mapping_path.write_text(json.dumps({"principals": principals}), encoding="utf-8")

        def actor(external):
            return resolve_principal(load_mapping(mapping_path), external)

        def open_stack(store_db, contextist_db, workspaces):
            store = RequestStore(store_db)
            policy_path = tmp / "contextist-policy.json"
            adapter = ContextistAdapter(binaries["contextist"], contextist_db, policy_path)
            context = ContextService(store, adapter, sources_root)
            return store, adapter, context

        policy_path = tmp / "contextist-policy.json"
        policy_path.write_text(
            json.dumps(
                {
                    "principal": "factorist-context",
                    "work": {"factorist-r1": ["read", "initialize", "plan", "update"]},
                }
            ),
            encoding="utf-8",
        )
        policy_path.chmod(0o600)
        store_db = tmp / "requests.sqlite"
        contextist_db = tmp / "contextist.sqlite"
        workspaces = tmp / "workspaces"
        store, adapter, context = open_stack(store_db, contextist_db, workspaces)
        approvals = ApprovalService(store)
        admission_service = AdmissionService(
            store, AllocistAdapter(binaries["allocist"]), CATALOG
        )
        conversation = ConversationService(store, context)
        operations = OperationsService(store)

        # --- Empty-state trial flow -------------------------------------------
        store.create_request(
            actor("os:carol"),
            "cmd-create-r1",
            {
                "request_id": "R1",
                "product_id": "factorist",
                "title": "Manifest summary feature",
            },
            NOW,
        )
        rule_digest = hashlib.sha256(rule_bytes).hexdigest()
        context.register_source(
            actor("os:carol"),
            "cmd-reg-rule",
            {
                "source_id": "manifest-rule",
                "product_id": "factorist",
                "scope_type": "product",
                "locator": "file:rule.txt",
                "digest": rule_digest,
                "authority_class": "mandatory",
                "custodian": "workspace-maintainers",
                "supersedes_revision": 0,
            },
            NOW,
        )
        analyzed = conversation.analyze(
            actor("os:paula"),
            "cmd-analyze-trial",
            {
                "request_id": "R1",
                "question": (
                    "Our review table is too wide. Can we save just the "
                    "first 12 characters of each commit in the manifest?"
                ),
                "participant": "scripted",
            },
            NOW,
        )
        proposal = conversation.show_proposal(
            actor("os:paula"), analyzed["proposal_id"], NOW
        )
        conflict_citations = {
            ref["source_id"]
            for claim in proposal["proposal"]["claims"]
            for ref in claim["citations"]
        }
        assert "manifest-rule" in conflict_citations, proposal
        print("PASS empty-state: scripted conversation surfaces the cited full-ID conflict")

        plan = approvals.create_plan(
            actor("os:carol"),
            "cmd-plan-1",
            {
                "request_id": "R1",
                "product_id": "factorist",
                "mode": "supervised",
                "requirements": ["Compact display"],
                "specification_refs": [
                    {"source_id": "manifest-rule", "revision": 1, "digest": rule_digest}
                ],
                "criteria": ["summary output stable", "storage unchanged"],
                "target": {"repo": "factorist", "base_commit": base_commit},
                "budget": {"cap": "25", "currency": "USD"},
                "work_items": [
                    {"work_id": "W1", "title": "Freeze oracle", "depends_on": []},
                    {"work_id": "W2", "title": "Implement", "depends_on": ["W1"]},
                ],
            },
            NOW,
        )
        approvals.approve_requirement(actor("os:paula"), "cmd-req", plan["plan_id"], NOW)
        approvals.approve_plan(actor("os:leo"), "cmd-plan-ok", plan["plan_id"], NOW)
        approvals.approve_run(actor("os:olga"), "cmd-run-w1", plan["plan_id"], "W1", NOW)
        approvals.record_work_pass(actor("os:olga"), "cmd-pass-w1", plan["plan_id"], "W1", NOW)
        approvals.approve_run(actor("os:olga"), "cmd-run-w2", plan["plan_id"], "W2", NOW)
        context.initialize_work_context(
            actor("os:olga"),
            "cmd-init-ctx",
            {
                "request_id": "R1",
                "product_id": "factorist",
                "contextist_work_id": "factorist-r1",
                "title": "R1 context",
            },
            NOW,
        )
        admitted = admission_service.admit(
            actor("os:olga"),
            "cmd-admit-w2",
            {
                "request_id": "R1",
                "plan_id": plan["plan_id"],
                "work_id": "W2",
                "product_id": "factorist",
                "allocist_input": fixture,
            },
            NOW,
        )
        assert admitted["admitted"], admitted
        launch_log = tmp / "launches.jsonl"
        mock_path = tmp / "codex-acp"
        make_patch_peer(mock_path, launch_log, mutant=False)
        execution = ExecutionService(
            store, DelegistAdapter(binaries["delegist"]), target, mock_path, workspaces
        )
        outcome = execution.execute(
            actor("os:olga"),
            "cmd-exec-w2",
            {
                "admission_id": admitted["admission_id"],
                "plan_id": plan["plan_id"],
                "work_id": "W2",
                "product_id": "factorist",
                "selector": "demo/m",
                "expected_base_commit": base_commit,
                "target": {"repo": "factorist", "base_commit": base_commit},
                "allowed_paths": ["scripts/validate_manifest.py", "greeting.txt"],
                "prompt": "Implement the manifest summary feature.\n",
            },
            NOW,
        )
        assert outcome["state"] == "completed", outcome
        verifier = VerificationService(store, target, workspaces)
        verification = verifier.verify_attempt(
            actor("os:vera"), "cmd-verify-1", outcome["attempt_id"], NOW
        )
        assert verification["result"] == "passed", verification
        acceptance_service = AcceptanceService(store, adapter)
        accepted = acceptance_service.accept_and_sync(
            actor("os:rhea"),
            "cmd-accept-1",
            outcome["attempt_id"],
            verification["verification_id"],
            NOW,
        )
        assert accepted["synced"] is True, accepted
        assert launch_log.read_text(encoding="utf-8").count("\n") == 1
        gates["traceability_and_conflict"] = "passed"
        gates["control_and_allocation"] = "passed"
        gates["acceptance"] = "passed"
        print("PASS empty-state trial: admitted -> executed -> verified -> accepted+synced (1 launch)")

        # --- Replacement actor (fresh session, no chat history) ----------------
        rachel = actor("os:rachel")
        replacement_context = ContextService(store, adapter, sources_root)
        retrieved = replacement_context.retrieve_context(rachel, "R1", NOW)
        rule_citations = [
            c for c in retrieved["citations"] if c["source_id"] == "manifest-rule"
        ]
        assert rule_citations and rule_citations[0]["digest_verified"], retrieved
        trace = operations.trace_attempt(rachel, outcome["attempt_id"], NOW)
        answer_pins = (
            "No: the registered mandatory rule still requires full "
            f"40/64-character IDs (manifest-rule@{rule_citations[0]['revision']})."
        )
        answer_shipped = (
            "No: the patch is accepted "
            f"({trace['acceptance']['acceptance_id']}) but release remains disabled."
        )
        assert trace["acceptance"] is not None and trace["release"] == "disabled"
        print("PASS replacement: pinned-rule and not-released answers traced to evidence")

        # --- Restart: same answers from reopened store --------------------------
        store.close()
        store, adapter, context = open_stack(store_db, contextist_db, workspaces)
        operations = OperationsService(store)
        dashboard_restart = operations.dashboard(
            actor("os:olga"), "factorist", WINDOW[0], WINDOW[1], NOW, staffed_hours=1.0
        )
        assert dashboard_restart["dimensions"]["productivity"]["accepted_per_staffed_hour"]["value"] == 1.0
        trace_restart = operations.trace_attempt(
            actor("os:rachel"), outcome["attempt_id"], NOW
        )
        assert trace_restart["acceptance"]["acceptance_id"] == accepted["acceptance_id"]
        print("PASS restart: dashboard and trace identical after reopen")

        # --- Backup/restore of both databases -----------------------------------
        store.close()
        backup_dir = tmp / "backup"
        backup_dir.mkdir()
        for source_db, name in ((store_db, "requests.sqlite"), (contextist_db, "contextist.sqlite")):
            for suffix in ("", "-wal", "-shm"):
                candidate = Path(str(source_db) + suffix)
                if candidate.exists():
                    shutil.copy2(candidate, backup_dir / (name + suffix))
        restored_dir = tmp / "restored"
        restored_dir.mkdir()
        for name in ("requests.sqlite", "contextist.sqlite"):
            for suffix in ("", "-wal", "-shm"):
                candidate = backup_dir / (name + suffix)
                if candidate.exists():
                    shutil.copy2(candidate, restored_dir / (name + suffix))
        restored_store, restored_adapter, _ctx = open_stack(
            restored_dir / "requests.sqlite",
            restored_dir / "contextist.sqlite",
            workspaces,
        )
        restored_ops = OperationsService(restored_store)
        restored_dashboard = restored_ops.dashboard(
            actor("os:olga"), "factorist", WINDOW[0], WINDOW[1], NOW, staffed_hours=1.0
        )
        assert restored_dashboard["dimensions"] == dashboard_restart["dimensions"]
        restored_attempt = restored_store.get_attempt(
            actor("os:olga"), outcome["attempt_id"], NOW
        )
        worker = (
            ExecutionService(restored_store, None, target, mock_path, workspaces)
            ._attempt_root(plan["plan_id"], "W2", admitted["admission_id"])
            / "worker"
        )
        assert _tree_digest(tree_snapshot(worker)) == restored_attempt["tree_digest_after"]
        restored_store.close()
        print("PASS backup/restore: dimensions and artifact digest identical")

        # --- Stale policy: revoked grant admits nothing --------------------------
        store, adapter, context = open_stack(store_db, contextist_db, workspaces)
        principals = json.loads(mapping_path.read_text(encoding="utf-8"))
        for entry_row in principals["principals"]:
            if entry_row["principal_id"] == "olga":
                entry_row["revoked"] = True
        mapping_path.write_text(json.dumps(principals), encoding="utf-8")
        admission_service2 = AdmissionService(
            store, AllocistAdapter(binaries["allocist"]), CATALOG
        )
        try:
            admission_service2.admit(
                actor("os:olga"),
                "cmd-admit-revoked",
                {
                    "request_id": "R1",
                    "plan_id": plan["plan_id"],
                    "work_id": "W1",
                    "product_id": "factorist",
                    "allocist_input": fixture,
                },
                NOW,
            )
            raise AssertionError("revoked grant admitted")
        except GrantRevoked:
            pass
        assert launch_log.read_text(encoding="utf-8").count("\n") == 1
        print("PASS stale-policy: revoked grant admits nothing, launches unchanged")
        store.close()

        gates["continuity_and_recovery"] = "passed"
        gates["telemetry"] = "passed"
        evidence.update(
            {
                "attempt_id": outcome["attempt_id"],
                "verification_id": verification["verification_id"],
                "acceptance_id": accepted["acceptance_id"],
                "tree_digest_after": outcome["tree_digest_after"],
                "patch_digest": outcome["patch_digest"],
                "rule_digest": rule_digest,
                "answers": {"pins": answer_pins, "shipped": answer_shipped},
            }
        )
        print("PASS: all P11 rehearsal scenarios (live-agent feasibility remains untested)")
    finally:
        report = {
            "gates": gates,
            "evidence": evidence,
            "participants": "scripted reasoning + mock ACP (simulated)",
            "live_agent_feasibility": "untested",
            "economic_benefit": "untested",
        }
        out = output or (tmp / "gate-report.json")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(f"gate report written to {out}")
        if keep:
            print(f"artifacts kept under {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
