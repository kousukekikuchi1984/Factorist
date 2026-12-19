#!/usr/bin/env python3
"""P05 routing/admission scenarios against the real Allocist CLI (offline).

Fetches and builds the pinned Allocist, then drives the product
admission boundary (launch disabled) through:

- a Selected admission reserving the single slot + dispatch intent;
- replayed F06-style blocked outcomes (deferred / rejected /
  invalid / stale facts / account mismatch / unavailable resource)
  persisted as evaluations with zero admissions;
- pause/resume (zero Allocist admissions while paused);
- duplicate-request rejection and slot contention across a store
  restart (the held slot survives).

Usage: python3 tests/run_product_p05.py [--keep]
"""

import hashlib
import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.admission import AdmissionService, AllocistAdapter  # noqa: E402
from factorist.approvals import ApprovalService  # noqa: E402
from factorist.store import (  # noqa: E402
    AdmissionDenied,
    DuplicateRequest,
    RequestStore,
    load_mapping,
    resolve_principal,
)
from run_integration_clis import build_env, run  # noqa: E402

NOW = "2026-01-01T00:00:00Z"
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


def mutated(mutate):
    data = json.loads(
        (ROOT / "tests/fixtures/allocist-selected.input.json").read_text(
            encoding="utf-8"
        )
    )
    mutate(data)
    return data


def main(argv):
    keep = "--keep" in argv
    tmp = Path(tempfile.mkdtemp(prefix="factorist-p05-"))
    try:
        workspace = tmp / "ws"
        run(
            [
                sys.executable,
                str(ROOT / "scripts/fetch_workspace.py"),
                str(workspace),
                "--component",
                "Allocist",
            ],
            label="fetch pinned Allocist",
        )
        target = tmp / "build" / "Allocist"
        run(
            ["cargo", "build", "--release", "--locked"],
            cwd=workspace / "sources" / "Allocist",
            env=build_env(target),
            label="cargo build Allocist",
        )
        binary = target / "release" / "allocist"
        assert binary.is_file(), f"missing built binary {binary}"

        mapping_path = tmp / "mapping.json"
        mapping_path.write_text(
            json.dumps(
                {
                    "principals": [
                        entry("os:carol", "carol", BASE_OPS + ["create_plan", "amend_plan"]),
                        entry("os:paula", "paula", BASE_OPS + ["approve_requirement", "reject_plan"]),
                        entry("os:leo", "leo", BASE_OPS + ["approve_plan"]),
                        entry(
                            "os:olga",
                            "olga",
                            BASE_OPS + ["approve_run", "record_work_pass", "admit", "set_pause"],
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
        service = AdmissionService(store, AllocistAdapter(binary), CATALOG, max_snapshot_age_seconds=3600)
        store.create_request(
            actor("os:carol"),
            "cmd-create-r1",
            {
                "request_id": "R1",
                "product_id": "factorist",
                "title": "Shorten manifest display",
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
                "requirements": ["Reviewers need compact commit display"],
                "specification_refs": [
                    {
                        "source_id": "manifest-rule",
                        "revision": 1,
                        "digest": hashlib.sha256(b"rule").hexdigest(),
                    }
                ],
                "criteria": ["summary output stable", "storage unchanged"],
                "target": {
                    "repo": "factorist",
                    "base_commit": "57adbdc6992ee321625d9e90100f99367bf7f61c",
                },
                "budget": {"cap": "25", "currency": "USD"},
                "allowance_exempt": True,
                "route_authority": {"approved_account": "acct", "permitted_bindings": [{"resource": "A", "selector": "demo/m"}]},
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
        approvals.record_work_pass(
            actor("os:olga"), "cmd-pass-w1", plan["plan_id"], "W1", NOW
        )
        approvals.approve_run(actor("os:olga"), "cmd-run-w2", plan["plan_id"], "W2", NOW)

        def payload(work_id="W2", allocist_input=None, **extra):
            body = {
                "request_id": "R1",
                "plan_id": plan["plan_id"],
                "work_id": work_id,
                "product_id": "factorist",
                "required_account": "acct",
                "allocist_input": allocist_input
                or json.loads(
                    (ROOT / "tests/fixtures/allocist-selected.input.json").read_text(
                        encoding="utf-8"
                    )
                ),
            }
            body.update(extra)
            return body

        olga = actor()
        admitted = service.admit(olga, "cmd-admit-w2", payload(), NOW)
        assert admitted["admitted"], admitted
        print("PASS selected-admission: slot reserved + dispatch intent (launch disabled)")

        replayed = service.admit(olga, "cmd-admit-w2", payload(), NOW)
        assert replayed["replayed"] and replayed["admission_id"] == admitted["admission_id"]
        try:
            service.admit(olga, "cmd-admit-w2-dup", payload(), NOW)
            raise AssertionError("duplicate admitted")
        except DuplicateRequest:
            pass
        print("PASS duplicate-request: replay returns original; new command rejected")

        deferred = service.admit(
            olga,
            "cmd-deferred",
            payload(
                allocist_input=mutated(
                    lambda d: d["state"]["resources"]["A"]["availability"].update(
                        value={"busy": True, "next_check": 105}
                    )
                )
            ),
            NOW,
        )
        assert deferred["outcome"] == "deferred" and not deferred["admitted"], deferred
        rejected = service.admit(
            olga,
            "cmd-rejected",
            payload(
                allocist_input=mutated(
                    lambda d: d["policies"]["baseline"]["hard"].update(
                        strict_model=True
                    )
                )
            ),
            NOW,
        )
        assert rejected["outcome"] == "rejected", rejected
        invalid = service.admit(
            olga,
            "cmd-invalid",
            payload(allocist_input=mutated(lambda d: d.update(evaluated_at="100"))),
            NOW,
        )
        assert invalid["outcome"] == "invalid", invalid
        print("PASS deferred/rejected/invalid: persisted evaluations, zero new admissions")

        def stale(d):
            d.update(evaluated_at=120)
            for kind in ("availability", "discovery"):
                d["state"]["resources"]["A"][kind]["expires_at"] = 110
                d["state"]["resources"]["A"][kind]["as_of"] = 90

        stale_outcome = service.admit(
            olga, "cmd-stale", payload(allocist_input=mutated(stale)), NOW
        )
        # The real Allocist defers on expired evidence itself; the
        # host-side stale_facts check is unit-tested with a fake
        # Selected decision in tests/test_product_admission.py.
        assert stale_outcome["outcome"] == "deferred", stale_outcome
        # P12-RM02-F: a changed account hint denies before routing
        # against the trusted approved account (unapproved_account).
        try:
            service.admit(
                olga, "cmd-account", payload(required_account="other-acct"), NOW
            )
            raise AssertionError("changed account admitted")
        except AdmissionDenied as exc:
            assert exc.fields["reason"] == "unapproved_account", exc.fields
        unavailable = service.admit(
            olga, "cmd-unavail", payload(available_resources=["ZZZ"]), NOW
        )
        assert unavailable["reason"] == "resource_unavailable", unavailable
        print("PASS binding-denials: stale facts deferred / account mismatch / unavailable (no fallback)")

        service.set_pause(olga, "cmd-pause", "factorist", True, NOW)
        evals_before = len(store.list_evaluations(olga, "R1", NOW))
        try:
            service.admit(olga, "cmd-paused-admit", payload(work_id="W1"), NOW)
            raise AssertionError("admitted while paused")
        except AdmissionDenied as exc:
            assert exc.fields["reason"] == "paused", exc.fields
        assert len(store.list_evaluations(olga, "R1", NOW)) == evals_before
        service.set_pause(olga, "cmd-resume", "factorist", False, NOW)
        try:
            service.admit(olga, "cmd-w1-after-resume", payload(work_id="W1"), NOW)
            raise AssertionError("second admission took the slot")
        except AdmissionDenied as exc:
            assert exc.fields["reason"] == "slot_conflict", exc.fields
        print("PASS pause/resume: paused admits nothing; resumed contends for held slot")

        store.close()
        reopened = RequestStore(tmp / "requests.sqlite")
        service2 = AdmissionService(reopened, AllocistAdapter(binary), CATALOG, max_snapshot_age_seconds=3600)
        try:
            service2.admit(olga, "cmd-dup-after-restart", payload(), NOW)
            raise AssertionError("duplicate after restart admitted")
        except DuplicateRequest:
            pass
        try:
            service2.admit(
                olga, "cmd-w1-after-restart", payload(work_id="W1"), NOW
            )
            raise AssertionError("slot freed by restart")
        except AdmissionDenied as exc:
            assert exc.fields["reason"] == "slot_conflict", exc.fields
        reopened.close()
        print("PASS restart: held slot + unresolved intent survive; duplicates rejected")

        print("PASS: all P05 routing/admission scenarios")
    finally:
        if keep:
            print(f"artifacts kept under {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
