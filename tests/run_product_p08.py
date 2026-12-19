#!/usr/bin/env python3
"""P08 verification/acceptance/sync scenarios against the real CLIs (offline).

Fetches and builds pinned Delegist, Allocist, and Contextist. Each
case executes one Mock-ACP attempt in an isolated copy of the
57adbdc trial tree, then runs the protected oracle:

- happy: the mock peer applies the reference --summary patch; the
  oracle passes, a separate reviewer accepts, and Contextist sync
  survives an interrupted first delivery without duplicate
  observations or dispatches;
- no-op: greeting-only patch verifies failed despite a completed
  receipt, and acceptance is refused;
- mutant: a patch that accepts abbreviated pins verifies failed.

Usage: python3 tests/run_product_p08.py [--keep]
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
from factorist.contextist_adapter import ContextistAdapter, ContextistAdapterError  # noqa: E402
from factorist.execution import DelegistAdapter, ExecutionService  # noqa: E402
from factorist.oracle import VerificationService  # noqa: E402
from factorist.store import PrerequisiteMissing, RequestStore, load_mapping, resolve_principal  # noqa: E402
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
SUMMARY_SNIPPET = '''    if "--summary" in argv:
        _idx = argv.index("--summary")
        _path = argv[_idx + 1] if len(argv) > _idx + 1 else "workspace/manifest.json"
        try:
            _data = json.loads(Path(_path).read_text(encoding="utf-8"))
        except Exception as _exc:
            print(str(_exc), file=sys.stderr)
            return 1
        _errors = validate(_data)
        if _errors:
            for _err in _errors:
                print(_err, file=sys.stderr)
            return 1
        for _comp in _data["components"]:
            print(f"{_comp['name']} {_comp['object_format']} {_comp['commit'][:12]}")
        return 0
'''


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


def make_patch_peer(path, launch_log, mutant=False):
    """Mock peer that applies the reference --summary patch on prompt."""
    write_mock_peer(path, launch_log)
    script = path.read_text(encoding="utf-8")
    needle = '(work / ARTIFACT_NAME).write_text(EXPECTED_TEXT, encoding="utf-8")'
    assert needle in script
    import base64

    snippet_b64 = base64.b64encode(SUMMARY_SNIPPET.encode("utf-8")).decode("ascii")
    replacement = (
        "vp = work / 'scripts' / 'validate_manifest.py'\n"
        "            _text = vp.read_text(encoding='utf-8')\n"
    )
    if mutant:
        replacement += (
            "            _text = _text.replace('len(commit) != LENGTHS[fmt]', 'False')\n"
        )
    replacement += (
        "            _text = _text.replace('def main(argv):\\n', 'def main(argv):\\n'"
        " + __import__('base64').b64decode('" + snippet_b64 + "').decode('utf-8'), 1)\n"
        "            vp.write_text(_text, encoding='utf-8')\n"
        "            (work / ARTIFACT_NAME).write_text(EXPECTED_TEXT, encoding='utf-8')"
    )
    script = script.replace(needle, replacement)
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)
    return path


class FlakyAdapter:
    """Delegates to the real adapter; fails the first observation commit."""

    def __init__(self, inner):
        self.inner = inner
        self.armed = True

    def read(self, work_id, supplemental_limit=100):
        return self.inner.read(work_id, supplemental_limit=supplemental_limit)

    def initialize(self, work_id, title, command_id):
        return self.inner.initialize(work_id, title, command_id)

    def read_evidence(self, work_id, evidence_id):
        return self.inner.read_evidence(work_id, evidence_id)

    def commit(self, work_id, expected, command_id, change):
        if self.armed and command_id.endswith("-observation"):
            self.armed = False
            raise ContextistAdapterError("busy", "simulated interrupted sync")
        return self.inner.commit(work_id, expected, command_id, change)


def launch_count(log):
    if not log.exists():
        return 0
    return len([l for l in log.read_text(encoding="utf-8").splitlines() if l])


def main(argv):
    keep = "--keep" in argv
    tmp = Path(tempfile.mkdtemp(prefix="factorist-p08-"))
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

        def ready_case(label, mock_kind):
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
                                + ["approve_run", "record_work_pass", "admit", "execute", "initialize_context"],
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

            store = RequestStore(case_tmp / "requests.sqlite")
            approvals = ApprovalService(store)
            admission_service = AdmissionService(
                store, AllocistAdapter(binaries["allocist"]), CATALOG
            , max_snapshot_age_seconds=3600)
            policy_path = case_tmp / "contextist-policy.json"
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
            real_adapter = ContextistAdapter(
                binaries["contextist"], case_tmp / "contextist.sqlite", policy_path
            )
            context = ContextService(store, real_adapter, case_tmp)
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
            launch_log = case_tmp / "launches.jsonl"
            mock_path = case_tmp / "codex-acp"
            if mock_kind == "reference":
                make_patch_peer(mock_path, launch_log, mutant=False)
                allowed = ["scripts/validate_manifest.py", "greeting.txt"]
            elif mock_kind == "mutant":
                make_patch_peer(mock_path, launch_log, mutant=True)
                allowed = ["scripts/validate_manifest.py", "greeting.txt"]
            else:
                write_mock_peer(mock_path, launch_log)
                allowed = ["greeting.txt"]
            service = ExecutionService(
                store,
                DelegistAdapter(binaries["delegist"]),
                target,
                mock_path,
                case_tmp / "workspaces",
             synthetic_clock=True)
            verifier = VerificationService(store, target, case_tmp / "workspaces")
            payload = {
                "admission_id": admitted["admission_id"],
                "plan_id": plan["plan_id"],
                "work_id": "W1",
                "product_id": "factorist",
                "selector": "demo/m",
                "expected_base_commit": base_commit,
                "target": {"repo": "factorist", "base_commit": base_commit},
                "allowed_paths": allowed,
                "freshness_evidence": {
                    "evaluated_at": 1767225000,
                    "availability": {"expires_at": 1767228600, "value": "ready"},
                    "discovery": {"expires_at": 1767228600},
                },
                "prompt": "Implement the manifest summary feature.\n",
            }
            return store, service, verifier, actor, payload, launch_log, real_adapter

        # Happy path with interrupted sync retry.
        store, service, verifier, actor, payload, log, real_adapter = ready_case(
            "happy", "reference"
        )
        outcome = service.execute(actor("os:olga"), "cmd-exec-1", payload, NOW)
        assert outcome["state"] == "completed", outcome
        verification = verifier.verify_attempt(
            actor("os:vera"), "cmd-verify-1", outcome["attempt_id"], NOW
        )
        assert verification["result"] == "passed", verification
        flaky = FlakyAdapter(real_adapter)
        acceptance = AcceptanceService(store, flaky)
        first = acceptance.accept_and_sync(
            actor("os:rhea"),
            "cmd-accept-1",
            outcome["attempt_id"],
            verification["verification_id"],
            NOW,
        )
        assert first["synced"] is False, first
        retry = acceptance.sync_acceptance(actor("os:rhea"), first["acceptance_id"], NOW)
        assert retry["synced"] is True, retry
        read_back = real_adapter.read("factorist-r1")
        observations = (read_back.get("supplemental") or {}).get("observations") or []
        acceptance_observations = [
            o for o in observations if "acceptance-" in str(o.get("?observation", ""))
        ]
        assert len(acceptance_observations) == 1, read_back
        assert launch_count(log) == 1
        store.close()
        print("PASS happy: oracle passed, accepted, sync retried once-only observation")

        # No-op patch: completed receipt but oracle fails; acceptance refused.
        store, service, verifier, actor, payload, log, real_adapter = ready_case(
            "noop", "noop"
        )
        outcome = service.execute(actor("os:olga"), "cmd-exec-1", payload, NOW)
        assert outcome["state"] == "completed", outcome
        verification = verifier.verify_attempt(
            actor("os:vera"), "cmd-verify-1", outcome["attempt_id"], NOW
        )
        assert verification["result"] == "failed", verification
        acceptance = AcceptanceService(store, real_adapter)
        try:
            acceptance.accept(
                actor("os:rhea"),
                "cmd-accept-noop",
                outcome["attempt_id"],
                verification["verification_id"],
                NOW,
            )
            raise AssertionError("no-op accepted")
        except PrerequisiteMissing:
            pass
        store.close()
        print("PASS no-op control: completed receipt still fails oracle; acceptance refused")

        # Mutant patch accepting abbreviated pins.
        store, service, verifier, actor, payload, log, real_adapter = ready_case(
            "mutant", "mutant"
        )
        outcome = service.execute(actor("os:olga"), "cmd-exec-1", payload, NOW)
        assert outcome["state"] == "completed", outcome
        verification = verifier.verify_attempt(
            actor("os:vera"), "cmd-verify-1", outcome["attempt_id"], NOW
        )
        assert verification["result"] == "failed", verification
        failed_ids = [c["id"] for c in verification["checks"] if c["status"] == "failed"]
        assert "abbreviated_storage_rejected" in failed_ids, verification["checks"]
        store.close()
        print("PASS mutant control: abbreviated-pin acceptance caught by oracle")

        print("PASS: all P08 verification/acceptance scenarios")
    finally:
        if keep:
            print(f"artifacts kept under {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
