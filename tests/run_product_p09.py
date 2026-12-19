#!/usr/bin/env python3
"""P09 measurement scenarios against the real CLIs (offline).

Executes one mock-ACP attempt through the real Delegist, confirms
the worker observation is recorded with honest unavailable token
metrics (the mock sends no usage), records a manual charge
observation, and verifies hand-computed summary dimensions.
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

from factorist.admission import AdmissionService, AllocistAdapter  # noqa: E402
from factorist.approvals import ApprovalService  # noqa: E402
from factorist.execution import DelegistAdapter, ExecutionService  # noqa: E402
from factorist.measurements import MeasurementService  # noqa: E402
from factorist.store import RequestStore, load_mapping, resolve_principal  # noqa: E402
from integration_host import write_mock_peer  # noqa: E402
from run_integration_clis import BINARIES, build_env, run  # noqa: E402

NOW = "2026-01-01T00:00:00Z"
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


def main(argv):
    keep = "--keep" in argv
    tmp = Path(tempfile.mkdtemp(prefix="factorist-p09-"))
    try:
        workspace = tmp / "ws"
        run(
            [sys.executable, str(ROOT / "scripts/fetch_workspace.py"), str(workspace)],
            label="fetch pinned workspace",
        )
        binaries = {}
        for component in ("Delegist", "Allocist"):
            target_dir = tmp / "build" / component
            run(
                ["cargo", "build", "--release", "--locked"],
                cwd=workspace / "sources" / component,
                env=build_env(target_dir),
                label=f"cargo build {component}",
            )
            binaries[component.lower()] = target_dir / "release" / BINARIES[component]

        target = tmp / "target"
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
                            + ["approve_run", "record_work_pass", "admit", "execute", "record_observation"],
                        ),
                    ]
                }
            ),
            encoding="utf-8",
        )

        def actor(external="os:olga"):
            return resolve_principal(load_mapping(mapping_path), external)

        store = RequestStore(tmp / "requests.sqlite")
        approvals = ApprovalService(store)
        admission_service = AdmissionService(
            store, AllocistAdapter(binaries["allocist"]), CATALOG
        , max_snapshot_age_seconds=3600)
        store.create_request(
            actor("os:carol"),
            "cmd-create-r1",
            {
                "request_id": "R1",
                "product_id": "factorist",
                "title": "Trial change",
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
                "criteria": ["summary stable"],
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
        fixture = json.loads(
            (ROOT / "tests/fixtures/allocist-selected.input.json").read_text(
                encoding="utf-8"
            )
        )
        admitted = admission_service.admit(
            actor(),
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
        write_mock_peer(mock_path, launch_log)
        service = ExecutionService(
            store,
            DelegistAdapter(binaries["delegist"]),
            target,
            mock_path,
            tmp / "workspaces",
         synthetic_clock=True)
        outcome = service.execute(
            actor(),
            "cmd-exec-1",
            {
                "admission_id": admitted["admission_id"],
                "plan_id": plan["plan_id"],
                "work_id": "W1",
                "product_id": "factorist",
                "selector": "demo/m",
                "expected_base_commit": base_commit,
                "target": {"repo": "factorist", "base_commit": base_commit},
                "allowed_paths": ["greeting.txt"],
                "freshness_evidence": {
                    "evaluated_at": 1767225000,
                    "availability": {"expires_at": 1767228600, "value": "ready"},
                    "discovery": {"expires_at": 1767228600},
                },
                "prompt": "Write the greeting file.\n",
            },
            NOW,
        )
        assert outcome["state"] == "completed", outcome
        assert launch_log.read_text(encoding="utf-8").count("\n") == 1

        observations = store.list_observations(actor(), "R1", NOW)
        worker_obs = [o for o in observations if o["role"] == "worker"]
        assert len(worker_obs) == 1, observations
        # The mock ACP peer sends no usage: tokens are honestly
        # unavailable (never fabricated zeros).
        assert worker_obs[0]["metrics"]["input_tokens"]["status"] == "unavailable"
        assert worker_obs[0]["metrics"]["charge"]["status"] == "unsupported"
        print("PASS worker-observation: recorded with unavailable token metrics")

        measurements = MeasurementService(store)
        measurements.record_observation(
            actor(),
            "cmd-obs-charge",
            {
                "attempt_id": outcome["attempt_id"],
                "request_id": "R1",
                "plan_id": plan["plan_id"],
                "work_id": "W1",
                "product_id": "factorist",
                "role": "worker",
                "evidence_source": "operator-attested-billing-export",
                "metrics": {
                    "charge": {
                        "value": 3,
                        "status": "measured",
                        "unit": "USD",
                        "scope": "attempt",
                        "source": "billing-export",
                        "observed_at": NOW,
                    }
                },
            },
            NOW,
        )
        summary = measurements.summarize(
            actor(),
            "factorist",
            "2025-01-01T00:00:00Z",
            "2027-01-01T00:00:00Z",
            NOW,
            staffed_hours=1.0,
        )
        dimensions = summary["dimensions"]
        assert dimensions["governance"]["attempts_linked_to_approval"]["value"] == 1.0, dimensions
        assert dimensions["reliability"]["duplicate_launches"] == 0, dimensions
        assert dimensions["reliability"]["unresolved_rate"]["value"] == 0.0, dimensions
        assert (
            dimensions["economics"]["charge_by_currency"]["USD"]["measured_total"] == 3
        ), dimensions
        assert summary["coverage"]["observations"] == 2, summary
        store.close()
        print("PASS summarize: governance/reliability/economics over recorded observations")

        print("PASS: all P09 measurement scenarios")
    finally:
        if keep:
            print(f"artifacts kept under {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
