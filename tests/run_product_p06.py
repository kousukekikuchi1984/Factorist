#!/usr/bin/env python3
"""P06 one-isolated-attempt scenarios against the real Delegist (offline).

Fetches and builds the pinned Delegist and Allocist, admits through
the real Allocist, then executes one attempt per case against a
mock ACP peer in an isolated copy of the trial target (the
57adbdc tree, committed fresh in the copy):

- happy path: exactly one externally counted launch, completed
  classification, greeting patch digests, clean pinned original;
- selector mismatch: rejected before any launch;
- unauthorized path: held with `unauthorized_paths`.

Usage: python3 tests/run_product_p06.py [--keep]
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
from factorist.store import RequestStore, SelectorMismatch, load_mapping, resolve_principal  # noqa: E402
from integration_host import EXPECTED_TEXT, write_mock_peer  # noqa: E402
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


def make_target(tmp, label):
    target = tmp / f"target-{label}"
    target.mkdir(parents=True)
    archive = subprocess.run(
        ["git", "-C", str(ROOT), "archive", TRIAL_COMMIT],
        capture_output=True,
    )
    if archive.returncode != 0:
        # Shallow CI checkouts may lack the trial commit; fetch it.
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
    tmp = Path(tempfile.mkdtemp(prefix="factorist-p06-"))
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

        def ready_case(label):
            case_tmp = tmp / label
            case_tmp.mkdir(parents=True)
            target, base_commit = make_target(case_tmp, label)
            mapping_path = case_tmp / "mapping.json"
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
                                + ["approve_run", "record_work_pass", "admit", "execute"],
                            ),
                        ]
                    }
                ),
                encoding="utf-8",
            )

            def actor(external):
                return resolve_principal(load_mapping(mapping_path), external)

            store = RequestStore(case_tmp / "requests.sqlite")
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
            approvals.approve_requirement(
                actor("os:paula"), "cmd-req", plan["plan_id"], NOW
            )
            approvals.approve_plan(actor("os:leo"), "cmd-plan-ok", plan["plan_id"], NOW)
            approvals.approve_run(
                actor("os:olga"), "cmd-run-w1", plan["plan_id"], "W1", NOW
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
            launch_log = case_tmp / "launches.jsonl"
            mock_path = case_tmp / "codex-acp"
            write_mock_peer(mock_path, launch_log)
            service = ExecutionService(
                store,
                DelegistAdapter(binaries["delegist"]),
                target,
                mock_path,
                case_tmp / "workspaces",
             synthetic_clock=True)
            payload = {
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
            }
            return store, service, actor("os:olga"), payload, launch_log, target

        def launch_count(log):
            if not log.exists():
                return 0
            return len([l for l in log.read_text(encoding="utf-8").splitlines() if l])

        store, service, olga, payload, log, target = ready_case("happy")
        outcome = service.execute(olga, "cmd-exec-happy", payload, NOW)
        assert outcome["state"] == "completed", outcome
        assert outcome["patch_paths"] == ["greeting.txt"], outcome
        expected_patch_digest = hashlib.sha256(
            json.dumps(
                [
                    {
                        "path": "greeting.txt",
                        "before": None,
                        "after": hashlib.sha256(
                            EXPECTED_TEXT.encode()
                        ).hexdigest(),
                    }
                ],
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        assert outcome["patch_digest"] == expected_patch_digest, outcome
        assert outcome["tree_digest_before"] != outcome["tree_digest_after"], outcome
        assert outcome["dispatcher_exit"] == 0, outcome
        assert outcome["adapter_exit"] == 0, outcome
        assert outcome["identity_evidence"] == "present", outcome
        assert launch_count(log) == 1, "outside-host launch count"
        assert git(target, "status", "--porcelain") == "", "pinned copy must stay clean"
        store.close()
        print("PASS happy: one launch, completed, greeting patch, pinned copy clean")

        store, service, olga, payload, log, target = ready_case("selector")
        payload["selector"] = "demo/other"
        try:
            service.execute(olga, "cmd-exec-selector", payload, NOW)
            raise AssertionError("selector mismatch admitted")
        except SelectorMismatch:
            pass
        assert launch_count(log) == 0
        store.close()
        print("PASS selector-mismatch: rejected before launch, launches=0")

        store, service, olga, payload, log, target = ready_case("unauthorized")
        payload["allowed_paths"] = []
        outcome = service.execute(olga, "cmd-exec-unauth", payload, NOW)
        assert outcome["state"] == "held", outcome
        assert "unauthorized_paths" in outcome["hold_reasons"], outcome
        assert launch_count(log) == 1
        store.close()
        print("PASS unauthorized-path: held, exactly one launch counted outside host")

        print("PASS: all P06 isolated-attempt scenarios")
    finally:
        if keep:
            print(f"artifacts kept under {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
