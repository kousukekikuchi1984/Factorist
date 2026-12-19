#!/usr/bin/env python3
"""P07 stop-and-reconcile scenarios against the real CLIs (offline).

Fetches/builds pinned Allocist + Delegist, admits through the real
Allocist, executes against the mock ACP peer in an isolated trial
copy, then exercises operator hold, containment, inspection, and
explicit reconciliation:

- unauthorized held attempt: stop -> contain -> inspect (draft from
  the workspace, launches attested from the mock log) -> quarantine
  reconcile; residuals move to quarantine and the slot frees;
- killed/unknown attempt (mock stalls, host timeout): held with the
  original unknown outcome preserved through accept_outcome
  reconciliation after restart, zero blind retries.

Usage: python3 tests/run_product_p07.py [--keep]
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
    tmp = Path(tempfile.mkdtemp(prefix="factorist-p07-"))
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
        fixture = json.loads(
            (ROOT / "tests/fixtures/allocist-selected.input.json").read_text(
                encoding="utf-8"
            )
        )

        def ready_case(label, artifact_mode="good"):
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
                                + [
                                    "approve_run",
                                    "record_work_pass",
                                    "admit",
                                    "execute",
                                    "stop_attempt",
                                    "confirm_containment",
                                    "inspect_attempt",
                                    "reconcile_attempt",
                                ],
                            ),
                        ]
                    }
                ),
                encoding="utf-8",
            )

            def actor(external="os:olga"):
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
                        {"work_id": "W1", "title": "Implement", "depends_on": []},
                        {"work_id": "W2", "title": "Follow-up", "depends_on": ["W1"]},
                    ],
                },
                NOW,
            )
            approvals.approve_requirement(actor("os:paula"), "cmd-req", plan["plan_id"], NOW)
            approvals.approve_plan(actor("os:leo"), "cmd-plan-ok", plan["plan_id"], NOW)
            approvals.approve_run(actor("os:olga"), "cmd-run-w1", plan["plan_id"], "W1", NOW)
            approvals.record_work_pass(
                actor("os:olga"), "cmd-pass-w1", plan["plan_id"], "W1", NOW
            )
            approvals.approve_run(actor("os:olga"), "cmd-run-w2", plan["plan_id"], "W2", NOW)

            def admit(work_id, command_id):
                return admission_service.admit(
                    actor(),
                    command_id,
                    {
                        "request_id": "R1",
                        "plan_id": plan["plan_id"],
                        "work_id": work_id,
                        "product_id": "factorist",
                        "allocist_input": fixture,
                        "required_account": "acct",
                    },
                    NOW,
                )

            launch_log = case_tmp / "launches.jsonl"
            mock_path = case_tmp / "codex-acp"
            write_mock_peer(mock_path, launch_log, artifact_mode=artifact_mode)
            service = ExecutionService(
                store,
                DelegistAdapter(binaries["delegist"]),
                target,
                mock_path,
                case_tmp / "workspaces",
             synthetic_clock=True)
            return store, service, admission_service, actor, plan, base_commit, launch_log

        def launch_count(log):
            if not log.exists():
                return 0
            return len([l for l in log.read_text(encoding="utf-8").splitlines() if l])

        def exec_payload(admission, base_commit, plan_id, **overrides):
            payload = {
                "admission_id": admission["admission_id"],
                "plan_id": plan_id,
                "work_id": "W1",
                "product_id": "factorist",
                "selector": "demo/m",
                "expected_base_commit": base_commit,
                "target": {"repo": "factorist", "base_commit": base_commit},
                "allowed_paths": [],
                "freshness_evidence": {
                    "evaluated_at": 1767225000,
                    "availability": {"expires_at": 1767228600, "value": "ready"},
                    "discovery": {"expires_at": 1767228600},
                },
                "prompt": "Write the greeting file.\n",
            }
            payload.update(overrides)
            return payload

        # --- Unauthorized held attempt: quarantine + slot release ------------
        store, service, admission_service, actor, plan, base, log = ready_case("quarantine")
        admitted = admission_service.admit(
            actor(), "cmd-admit-w1", {
                "request_id": "R1", "plan_id": plan["plan_id"], "work_id": "W1",
                "product_id": "factorist", "allocist_input": fixture,
                "required_account": "acct",
            }, NOW,
        )
        outcome = service.execute(
            actor(), "cmd-exec-w1", exec_payload(admitted, base, plan["plan_id"]), NOW
        )
        assert outcome["state"] == "held" and "unauthorized_paths" in outcome["hold_reasons"], outcome
        attempt_id = outcome["attempt_id"]
        service.request_stop(actor(), "cmd-stop", attempt_id, NOW)
        service.confirm_containment(actor(), "cmd-contain", attempt_id, True, NOW)
        draft = service.inspect_attempt_draft(actor(), attempt_id, NOW)
        inspection = {
            "launches": launch_count(log),
            "descendants": draft["inspection"]["descendants"],
            "changed_paths": draft["inspection"]["changed_paths"],
            "report_present": draft["inspection"]["report_present"],
            "external_effects_checked": True,
        }
        assert inspection["launches"] == 1 and inspection["changed_paths"] == ["greeting.txt"], inspection
        service.record_inspection(actor(), "cmd-inspect", attempt_id, inspection, NOW)
        reconciled = service.reconcile(actor(), "cmd-reconcile", attempt_id, "quarantined", NOW)
        assert reconciled["disposition"] == "quarantined", reconciled
        assert reconciled["quarantined_paths"] == ["greeting.txt"], reconciled
        worker_greeting = (
            service._attempt_root(plan["plan_id"], "W1", admitted["admission_id"])
            / "worker" / "greeting.txt"
        )
        assert not worker_greeting.exists()
        follow_up = admission_service.admit(
            actor(), "cmd-admit-w2", {
                "request_id": "R1", "plan_id": plan["plan_id"], "work_id": "W2",
                "product_id": "factorist", "allocist_input": fixture,
                "required_account": "acct",
            }, NOW,
        )
        assert follow_up["admitted"], follow_up
        store.close()
        print("PASS quarantine: held -> stop/contain/inspect -> quarantined, slot freed")

        # --- Killed/unknown attempt: held across restart, then reconciled ----
        store, service, admission_service, actor, plan, base, log = ready_case(
            "killed", artifact_mode="stall"
        )
        admitted = admission_service.admit(
            actor(), "cmd-admit-w1", {
                "request_id": "R1", "plan_id": plan["plan_id"], "work_id": "W1",
                "product_id": "factorist", "allocist_input": fixture,
                "required_account": "acct",
            }, NOW,
        )
        outcome = service.execute(
            actor(),
            "cmd-exec-stall",
            exec_payload(admitted, base, plan["plan_id"], timeout_seconds=3),
            NOW,
        )
        assert outcome["state"] == "held", outcome
        assert "unknown_outcome" in outcome["hold_reasons"], outcome
        attempt_id = outcome["attempt_id"]
        # The stalled mock survives the Delegist timeout kill as an
        # orphan; terminate it before attesting containment honestly.
        import os as _os
        import signal as _signal

        pid_path = tmp / "killed" / "mock.pid"
        if pid_path.is_file():
            pid = int(pid_path.read_text(encoding="utf-8").strip())
            try:
                _os.kill(pid, _signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        store.close()
        # Restart: the held attempt and slot survive; no blind retry exists.
        store = RequestStore(tmp / "killed" / "requests.sqlite")
        service = ExecutionService(
            store, DelegistAdapter(binaries["delegist"]), tmp / "killed" / "x",
            tmp / "killed" / "codex-acp", tmp / "killed" / "workspaces",
         synthetic_clock=True)
        service.request_stop(actor(), "cmd-stop-2", attempt_id, NOW)
        service.confirm_containment(actor(), "cmd-contain-2", attempt_id, True, NOW)
        draft_inspection = {
            "launches": launch_count(log),
            "descendants": [],
            "changed_paths": outcome["patch_paths"],
            "report_present": outcome["report_ref"] is not None,
            "external_effects_checked": True,
        }
        service.record_inspection(actor(), "cmd-inspect-2", attempt_id, draft_inspection, NOW)
        reconciled = service.reconcile(
            actor(), "cmd-reconcile-2", attempt_id, "accept_outcome", NOW
        )
        assert reconciled["disposition"] == "accept_outcome", reconciled
        assert reconciled["receipt_status"] == outcome["receipt_status"], reconciled
        assert launch_count(log) == 1, "exactly one launch, no blind retry"
        store.close()
        print("PASS killed-attempt: held across restart, reconciled with original outcome preserved")

        print("PASS: all P07 stop-and-reconcile scenarios")
    finally:
        if keep:
            print(f"artifacts kept under {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
