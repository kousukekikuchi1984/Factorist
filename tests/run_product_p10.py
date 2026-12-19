#!/usr/bin/env python3
"""P10 operations-view scenarios against the real CLIs (offline).

Builds pinned Delegist/Allocist/Contextist, executes one accepted
attempt through the real chain (Allocist admission -> Delegist
mock-ACP attempt -> oracle verification -> acceptance + Contextist
sync), then verifies the operations view: seven dimensions with
drill-down to source rows, full evidence trace, pause/resume across
views on the same head sequence, and stale-action refusal.

Usage: python3 tests/run_product_p10.py [--keep]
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
from factorist.execution import DelegistAdapter, ExecutionService  # noqa: E402
from factorist.operations import OperationsService  # noqa: E402
from factorist.oracle import VerificationService  # noqa: E402
from factorist.store import RequestStore, StaleVersion, load_mapping, resolve_principal  # noqa: E402
from integration_host import write_mock_peer  # noqa: E402
from run_integration_clis import BINARIES, build_env, run  # noqa: E402
from run_product_p08 import make_patch_peer  # noqa: E402

NOW = "2026-01-01T00:00:00Z"
WINDOW = ("2025-01-01T00:00:00Z", "2027-01-01T00:00:00Z")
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


def main(argv):
    keep = "--keep" in argv
    tmp = Path(tempfile.mkdtemp(prefix="factorist-p10-"))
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

        target = tmp / "target"
        target.mkdir(parents=True)
        archive = subprocess.run(
            ["git", "-C", str(ROOT), "archive", "57adbdc6992ee321625d9e90100f99367bf7f61c"],
            capture_output=True,
        )
        if archive.returncode != 0:
            subprocess.run(
                [
                    "git", "-C", str(ROOT), "fetch", "--quiet", "origin",
                    "57adbdc6992ee321625d9e90100f99367bf7f61c",
                ],
                check=True,
            )
            archive = subprocess.run(
                ["git", "-C", str(ROOT), "archive", "57adbdc6992ee321625d9e90100f99367bf7f61c"],
                capture_output=True,
                check=True,
            )
        subprocess.run(["tar", "-x", "-C", str(target)], input=archive.stdout, check=True)
        git(target, "init", "-q")
        git(target, "config", "user.email", "trial@example.invalid")
        git(target, "config", "user.name", "Trial")
        git(target, "add", "-A")
        git(target, "commit", "-qm", "trial target snapshot")
        base_commit = git(target, "rev-parse", "HEAD")

        mapping_path = tmp / "mapping.json"
        mapping_path.write_text(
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
                                "admit",
                                "execute",
                                "initialize_context",
                                "set_pause",
                                "record_observation",
                            ],
                        ),
                        entry("os:vera", "vera", BASE_OPS + ["verify_attempt"]),
                        entry("os:rhea", "rhea", BASE_OPS + ["accept_attempt"]),
                    ]
                }
            ),
            encoding="utf-8",
        )

        def actor(external):
            return resolve_principal(load_mapping(mapping_path), external)

        store = RequestStore(tmp / "requests.sqlite")
        approvals = ApprovalService(store)
        admission_service = AdmissionService(
            store, AllocistAdapter(binaries["allocist"]), CATALOG
        , max_snapshot_age_seconds=3600)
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
        adapter = ContextistAdapter(
            binaries["contextist"], tmp / "contextist.sqlite", policy_path
        )
        context = ContextService(store, adapter, tmp)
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
        plan = approvals.create_plan(
            actor("os:carol"),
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
                "criteria": ["summary output stable", "storage unchanged"],
                "target": {"repo": "factorist", "base_commit": base_commit},
                "budget": {"cap": "25", "currency": "USD"},
                "allowance_exempt": True,
                "route_authority": {"approved_account": "acct", "permitted_bindings": [{"resource": "A", "selector": "demo/m"}]},
                "work_items": [
                    {"work_id": "W1", "title": "Implement", "depends_on": []}
                ],
            },
            NOW,
        )
        approvals.approve_requirement(actor("os:paula"), "cmd-req", plan["plan_id"], NOW)
        approvals.approve_plan(actor("os:leo"), "cmd-plan-ok", plan["plan_id"], NOW)
        approvals.approve_run(actor("os:olga"), "cmd-run-w1", plan["plan_id"], "W1", NOW)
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
            "cmd-admit-1",
            {
                "request_id": "R1",
                "plan_id": plan["plan_id"],
                "work_id": "W1",
                "product_id": "factorist",
                "allocist_input": fixture,
                "required_account": "acct",
            },
            NOW,
        )
        assert admitted["admitted"], admitted
        launch_log = tmp / "launches.jsonl"
        mock_path = tmp / "codex-acp"
        make_patch_peer(mock_path, launch_log, mutant=False)
        execution = ExecutionService(
            store,
            DelegistAdapter(binaries["delegist"]),
            target,
            mock_path,
            tmp / "workspaces",
         synthetic_clock=True)
        outcome = execution.execute(
            actor("os:olga"),
            "cmd-exec-1",
            {
                "admission_id": admitted["admission_id"],
                "plan_id": plan["plan_id"],
                "work_id": "W1",
                "product_id": "factorist",
                "selector": "demo/m",
                "expected_base_commit": base_commit,
                "target": {"repo": "factorist", "base_commit": base_commit},
                "allowed_paths": ["scripts/validate_manifest.py", "greeting.txt"],
                "freshness_evidence": {
                    "evaluated_at": 1767225000,
                    "availability": {"expires_at": 1767228600, "value": "ready"},
                    "discovery": {"expires_at": 1767228600},
                },
                "prompt": "Implement the manifest summary feature.\n",
            },
            NOW,
        )
        assert outcome["state"] == "completed", outcome
        verifier = VerificationService(store, target, tmp / "workspaces")
        verification = verifier.verify_attempt(
            actor("os:vera"), "cmd-verify-1", outcome["attempt_id"], NOW
        )
        assert verification["result"] == "passed", verification
        acceptance = AcceptanceService(store, adapter)
        accepted = acceptance.accept_and_sync(
            actor("os:rhea"),
            "cmd-accept-1",
            outcome["attempt_id"],
            verification["verification_id"],
            NOW,
        )
        assert accepted["synced"] is True, accepted
        print("PASS seed: accepted attempt verified and synced through real CLIs")

        operations = OperationsService(store)
        olga = actor("os:olga")
        dashboard = operations.dashboard(
            olga, "factorist", WINDOW[0], WINDOW[1], NOW, staffed_hours=1.0
        )
        dims = dashboard["dimensions"]
        assert dims["productivity"]["accepted_per_staffed_hour"]["value"] == 1.0, dims
        assert dims["quality"]["first_pass_rate"]["value"] == 1.0, dims
        assert dims["governance"]["attempts_linked_to_approval"]["value"] == 1.0, dims
        assert dims["reliability"]["unresolved_rate"]["value"] == 0.0, dims
        assert dims["autonomy"]["human_minutes_per_request"]["value"] is None, dims
        assert dashboard["coverage"]["attempts"] == 1, dashboard
        drill = operations.drill_down(
            olga, "quality.first_pass_rate", "factorist", WINDOW[0], WINDOW[1], NOW
        )
        assert [r["id"] for r in drill["rows"]] == [verification["verification_id"]], drill
        trace = operations.trace_attempt(olga, outcome["attempt_id"], NOW)
        assert trace["acceptance"] is not None
        assert trace["release"] == "disabled"
        assert any(g["kind"] == "run" for g in trace["grants"])
        print("PASS dashboard+trace: seven dimensions, drill-down to verification row")

        head_before = dashboard["head_sequence"]
        conversation = operations.conversation_view(olga, "R1", NOW)
        assert conversation["head_sequence"] == head_before
        operations.pause(
            olga, "cmd-pause-ops", "factorist", True, NOW,
            expected_head_sequence=head_before,
        )
        assert store.is_paused("factorist")
        try:
            operations.pause(
                olga, "cmd-pause-stale", "factorist", False, NOW,
                expected_head_sequence=head_before,
            )
            raise AssertionError("stale pause accepted")
        except StaleVersion:
            pass
        assert store.is_paused("factorist")
        admission_service.set_pause(olga, "cmd-resume-adm", "factorist", False, NOW)
        assert not store.is_paused("factorist")
        after = operations.dashboard(olga, "factorist", WINDOW[0], WINDOW[1], NOW)
        assert after["head_sequence"] > head_before
        assert launch_log.read_text(encoding="utf-8").count("\n") == 1
        store.close()
        print("PASS cross-view pause/resume: stale head refused, one launch total")

        print("PASS: all P10 operations-view scenarios")
    finally:
        if keep:
            print(f"artifacts kept under {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
