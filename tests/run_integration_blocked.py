#!/usr/bin/env python3
"""Blocked-launch integration scenarios for the real CLIs (F06).

For every case the host runs the real Allocist binary on a fixed,
mutated fixture, applies host admission/reservation, and asserts the
launch count observed by the mock ACP peer (via its launch log and the
untouched stale worker artifact). Cases:

- deferred / rejected (strict model) / rejected (empty catalog):
  Allocist itself does not select a resource.
- invalid input and unenforceable discovery: Allocist exits 2.
- stale facts: Allocist defers; the host freshness check also blocks.
- unsupported binding: Selected, but no host catalog entry.
- cheaper prohibited route: Allocist excludes the prohibited resource
  and selects the allowed one (decision-level check, no launch).
- reservation failure: admission succeeds, reservation fails, and the
  host does not switch to the next candidate (zero launches).
- provider switch: a fresh routing evaluation with the new provider's
  catalog/account/selector, launched exactly once with that selector.
- model substitution after execution: Delegist completes, but the
  report shows a different selected model; publication is blocked and
  the artifact is quarantined.

Usage: python3 tests/run_integration_blocked.py [--keep]
"""

import copy
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "scripts"))

import integration_host as host  # noqa: E402
from run_integration_clis import BINARIES, build_env, run  # noqa: E402

BASE_INPUT = ROOT / "tests/fixtures/allocist-selected.input.json"


def mutated(mutate):
    data = json.loads(BASE_INPUT.read_text(encoding="utf-8"))
    mutate(data)
    return data


def route(allocist, input_data, policy=None):
    """Return (stage, detail, decision_or_none, admission_or_none)."""
    code, decision = host.run_allocist_raw(allocist, json.dumps(input_data).encode())
    if code != 0 or decision is None:
        return ("allocist-invalid", f"exit {code}", None, None)
    kind = decision.get("outcome", {}).get("kind")
    if kind != "Selected":
        return ("allocist", kind, decision, None)
    try:
        admission = host.admit(decision, input_data, policy=policy)
    except host.HostError as exc:
        return ("host-admission", str(exc), decision, None)
    return ("admitted", kind, decision, admission)


def prepare_worker(case_root):
    worker = case_root / "worker"
    worker.mkdir(parents=True, exist_ok=True)
    (worker / host.ARTIFACT_NAME).write_text("stale\n", encoding="utf-8")
    return worker


def assert_zero_launches(case_root, label):
    worker = case_root / "worker"
    assert (worker / host.ARTIFACT_NAME).read_text(encoding="utf-8") == "stale\n", (
        f"{label}: worker artifact changed despite blocked launch"
    )
    log = case_root / "launches.jsonl"
    assert not log.exists() or not log.read_text(encoding="utf-8").strip(), (
        f"{label}: mock peer observed a launch"
    )


def blocked_case(name, allocist, input_data, policy=None):
    case_root = Path(tempfile.mkdtemp(prefix=f"factorist-f06-{name}-"))
    prepare_worker(case_root)
    stage, detail, decision, admission = route(allocist, input_data, policy)
    assert admission is None, f"{name}: unexpectedly admitted: {admission}"
    assert_zero_launches(case_root, name)
    print(f"PASS {name}: blocked at {stage} ({detail}); launches=0")
    shutil.rmtree(case_root, ignore_errors=True)
    return stage, detail


def main(argv):
    keep = "--keep" in argv
    tmp = Path(tempfile.mkdtemp(prefix="factorist-f06-"))
    try:
        workspace = tmp / "ws"
        run(
            [sys.executable, str(ROOT / "scripts/fetch_workspace.py"), str(workspace)],
            label="fetch pinned workspace",
        )
        binaries = {}
        for component, binary in BINARIES.items():
            target = tmp / "build" / component
            run(
                ["cargo", "build", "--release", "--locked"],
                cwd=workspace / "sources" / component,
                env=build_env(target),
                label=f"cargo build {component}",
            )
            binaries[component.lower()] = target / "release" / binary
        allocist = binaries["allocist"]
        delegist = binaries["delegist"]

        # --- Allocist-level blocks (zero launches) -------------------------
        blocked_case(
            "deferred",
            allocist,
            mutated(
                lambda d: d["state"]["resources"]["A"]["availability"].update(
                    value={"busy": True, "next_check": 105}
                )
            ),
        )
        blocked_case(
            "rejected-strict-model",
            allocist,
            mutated(lambda d: d["policies"]["baseline"]["hard"].update(strict_model=True)),
        )

        def empty(d):
            d["resources"] = {}
            d["state"]["resources"] = {}
            d["policies"]["baseline"]["hard"]["allow"] = []

        stage, detail = blocked_case("rejected-empty", allocist, mutated(empty))
        assert detail == "Rejected", detail

        blocked_case(
            "invalid-input",
            allocist,
            mutated(lambda d: d.update(evaluated_at="100")),
        )
        def stale_facts(d):
            d.update(evaluated_at=120)
            for kind in ("availability", "discovery"):
                d["state"]["resources"]["A"][kind]["expires_at"] = 110
                d["state"]["resources"]["A"][kind]["as_of"] = 90

        blocked_case(
            "stale-facts",
            allocist,
            mutated(stale_facts),
        )
        blocked_case(
            "unenforceable-discovery",
            allocist,
            mutated(
                lambda d: d["state"]["resources"]["A"]["discovery"]["value"].update(
                    selection_supported=False
                )
            ),
        )

        # --- Host-admission block: unsupported binding ----------------------
        stage, detail = blocked_case(
            "unsupported-binding",
            allocist,
            mutated(lambda d: d.update(catalog_revision="rX")),
        )
        assert stage == "host-admission" and "unsupported binding" in detail, (stage, detail)

        # --- Cheaper prohibited route is excluded ---------------------------
        def cheaper(d):
            b = copy.deepcopy(d["resources"]["A"])
            b["selector"] = "demo/cheap"
            d["resources"]["B"] = b
            sb = copy.deepcopy(d["state"]["resources"]["A"])
            sb["discovery"]["value"]["advertised"] = ["demo/cheap"]
            d["state"]["resources"]["B"] = sb

        stage, _kind, decision, admission = route(allocist, mutated(cheaper))
        assert admission is not None and admission["resource"] == "A", admission
        evals = {e["resource"]: e for e in decision["evaluations"]}
        assert evals["B"]["disposition"] == "excluded", evals["B"]
        assert "CONTRACT_DENIED" in [r["code"] for r in evals["B"]["reasons"]]
        print("PASS cheaper-prohibited: B excluded (CONTRACT_DENIED), binding stays A")

        # --- Reservation failure: no automatic switch to the next candidate -
        def two(d):
            cheaper(d)
            d["resources"]["B"]["selector"] = "demo/b"
            d["state"]["resources"]["B"]["discovery"]["value"]["advertised"] = ["demo/b"]
            d["policies"]["baseline"]["hard"]["allow"] = ["A", "B"]

        case_root = tmp / "reservation"
        prepare_worker(case_root)
        _s, _k, _dec, admission = route(allocist, mutated(two))
        assert admission["resource"] == "A", admission
        try:
            host.reserve(admission, unavailable_resources={"A"})
            raise AssertionError("reservation unexpectedly succeeded")
        except host.HostError as exc:
            assert "reservation failed" in str(exc) and "not switching" in str(exc), exc
        assert_zero_launches(case_root, "reservation-failed")
        print("PASS reservation-failed: blocked, no switch to B, launches=0")

        # --- Provider switch: fresh routing evaluation, new selector --------
        def provider_b(d):
            # Switch the mock provider (and selector/catalog) while
            # keeping the approved account: Allocist accepts this
            # shape (provider change on the existing account), and the
            # host must re-route instead of reusing the r1 decision.
            d["snapshot_id"] = "factorist-f05-provider-b"
            d["catalog_revision"] = "r2"
            d["providers"]["vendor-b"] = {"service": "inference"}
            d["accounts"]["acct"]["provider"] = "vendor-b"
            d["resources"]["A"]["provider"] = "vendor-b"
            d["resources"]["A"]["selector"] = "demo/m2"
            d["state"]["resources"]["A"]["discovery"]["value"]["advertised"] = ["demo/m2"]

        policy_b = {
            "required_account": "acct",
            "catalog": {
                "r2": {
                    "agent1": {
                        "launcher_agent": "codex",
                        "adapter_executable": "codex-acp",
                        "adapter_version": host.ADAPTER_VERSION,
                        "selector": "demo/m2",
                    }
                }
            },
        }
        _s, _k, _dec, admission_b = route(allocist, mutated(provider_b), policy_b)
        assert admission_b["selector"] == "demo/m2" and admission_b["provider"] == "vendor-b", admission_b
        host.reserve(admission_b)
        launched = host.launch_once(
            delegist,
            tmp / "provider-b",
            admission_b,
            models=[("Default", "demo/default"), ("MockB", "demo/m2")],
            current_model="demo/default",
        )
        assert launched["receipt"]["status"] == "completed", launched["receipt"]
        assert launched["launches"] == 1
        log_line = json.loads(launched["launch_log"].read_text(encoding="utf-8").strip())
        assert log_line["model_at_prompt"] == "demo/m2", log_line
        verdict = host.independent_verdict(
            launched["worker"] / host.ARTIFACT_NAME, host.EXPECTED_TEXT
        )
        assert verdict["verdict"] == "pass", verdict
        check = host.post_execution_check(launched["report"], admission_b)
        assert not check["publication_blocked"], (launched["report"], check)
        print("PASS provider-switch: re-routed to vendor-b/demo/m2, launched once, published")

        # --- Substitution after execution blocks publication ----------------
        case_root = tmp / "substitution"
        _s, _k, _dec, admission = route(allocist, mutated(lambda d: None))
        host.reserve(admission)
        launched = host.launch_once(
            delegist,
            case_root,
            admission,
            models=[("Default", "demo/default"), ("Mock", "demo/m"), ("Other", "demo/other")],
            current_model="demo/default",
            substitute_to="demo/other",
        )
        assert launched["receipt"]["status"] == "completed", launched["receipt"]
        assert launched["launches"] == 1
        verdict = host.independent_verdict(
            launched["worker"] / host.ARTIFACT_NAME, host.EXPECTED_TEXT
        )
        check = host.post_execution_check(launched["report"], admission)
        assert check["substitution_detected"] and check["publication_blocked"], (
            launched["report"],
            check,
        )
        quarantine = case_root / "quarantine"
        quarantine.mkdir(exist_ok=True)
        shutil.move(
            str(launched["worker"] / host.ARTIFACT_NAME),
            str(quarantine / host.ARTIFACT_NAME),
        )
        print(
            "PASS substitution: completed execution quarantined, "
            f"publication blocked (verdict={verdict['verdict']}, reasons={check['reasons']})"
        )

        print("PASS: all F06 blocked-launch scenarios")
    finally:
        if keep:
            print(f"artifacts kept under {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
