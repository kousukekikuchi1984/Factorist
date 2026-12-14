#!/usr/bin/env python3
"""Single-host contention scenarios for the real CLIs (F10).

Three controlled-order scenarios use the real Allocist admission and
real Delegist launches against the mock ACP peer. Actual launch counts
come from each case's mock launch log, never from a ledger counter.

- duplicate-request: two synchronized submissions of one logical
  request produce one attempt and one reservation; a late duplicate
  still does not create another attempt or launch. The attempt's
  receipt is lost, so it remains unresolved.
- last-slot: two synchronized submissions of different requests
  compete for one slot; exactly one reservation is granted and only
  that request launches.
- interrupted-slot: an attempt interrupted after the prompt keeps the
  slot. Advancing time releases nothing, a competing request stays
  blocked with zero launches, and the slot is released only after
  host inspection/quarantine and an explicit recovery. The competing
  request may then reserve and launch.

Usage: python3 tests/run_integration_contention.py [--keep]
"""

import json
import shutil
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "scripts"))

import integration_host as host  # noqa: E402
from contention_host import ContentionError, SlotLedger  # noqa: E402
from run_integration_blocked import route  # noqa: E402
from run_integration_clis import BINARIES, build_env, run  # noqa: E402

BASE_INPUT = ROOT / "tests/fixtures/allocist-selected.input.json"


def logical_request(objective):
    """A logical request identity derived from the work and objective."""
    return f"{host.WORK}:sha256:{host.sha256_hex(objective.encode())}"


def concurrent_submits(ledger, submissions):
    """Submit at a barrier so the contention order is reproducible."""
    barrier = threading.Barrier(len(submissions))
    results = {}
    errors = []

    def worker(submission):
        try:
            barrier.wait(timeout=10)
            results[submission["submission_id"]] = ledger.submit(
                submission["logical_id"],
                submission["submission_id"],
                submission["now"],
            )
        except BaseException as exc:  # noqa: BLE001 - re-raised on this thread
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(submission,))
        for submission in submissions
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    if any(thread.is_alive() for thread in threads):
        raise AssertionError("submission workers did not finish")
    if errors:
        raise errors[0]
    return results


def reserved_and_other(results):
    reserved = [
        (submission_id, result)
        for submission_id, result in results.items()
        if result["kind"] == "reserved"
    ]
    assert len(reserved) == 1, results
    submission_id, result = reserved[0]
    others = [
        (other_id, other)
        for other_id, other in results.items()
        if other_id != submission_id
    ]
    return submission_id, result, others


def launch_granted(delegist_binary, case_root, admission, ledger, submission_id):
    grant = ledger.authorize_launch(submission_id)
    intent = host.write_intent(
        case_root, admission, attempt_id=grant["attempt_id"]
    )
    launched = host.launch_once(delegist_binary, case_root, admission)
    inspection = host.inspect_case(case_root)
    assert inspection["launches"] == 1, inspection
    ledger.record_launch(submission_id, inspection["launches"])
    return grant, intent, launched, inspection


def assert_launch_denied(ledger, submission_id, label):
    try:
        ledger.authorize_launch(submission_id)
    except ContentionError:
        return
    raise AssertionError(f"{label} unexpectedly received a launch grant")


def main(argv):
    keep = "--keep" in argv
    tmp = Path(tempfile.mkdtemp(prefix="factorist-f10-"))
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
        delegist = binaries["delegist"]

        data = json.loads(BASE_INPUT.read_text(encoding="utf-8"))
        _s, _k, _d, admission = route(binaries["allocist"], data)
        assert admission is not None
        host.reserve(admission)

        # --- Duplicate submissions of one logical request ----------------------
        ledger = SlotLedger(capacity=1, path=tmp / "duplicate-ledger.json")
        logical_id = logical_request("produce the verified greeting once")
        results = concurrent_submits(
            ledger,
            [
                {
                    "logical_id": logical_id,
                    "submission_id": "dup-a",
                    "now": 0.0,
                },
                {
                    "logical_id": logical_id,
                    "submission_id": "dup-b",
                    "now": 0.0,
                },
            ],
        )
        winner, grant, others = reserved_and_other(results)
        duplicate_id, duplicate = others[0]
        assert duplicate["kind"] == "duplicate", results
        assert_launch_denied(ledger, duplicate_id, "duplicate submission")

        case = tmp / "duplicate-case"
        authorized = ledger.authorize_launch(winner)
        assert authorized["attempt_id"] == grant["attempt"]["attempt_id"], authorized
        intent = host.write_intent(case, admission, attempt_id=authorized["attempt_id"])
        launched = host.launch_once(delegist, case, admission, drop_receipt=True)
        inspection = host.inspect_case(case)
        assert inspection["launches"] == 1, inspection
        ledger.record_launch(winner, inspection["launches"])
        decision = host.reconcile(
            intent, host.receipt_outcome(None, None), inspection
        )
        assert decision["state"] == "unresolved", decision
        assert not decision["may_retry"] and not decision["may_new_attempt"], decision
        ledger.mark_unresolved(winner, decision["reasons"][0])

        late = ledger.submit(logical_id, "dup-late", now=120.0)
        assert late["kind"] == "duplicate", late
        assert_launch_denied(ledger, "dup-late", "late duplicate")
        state = ledger.snapshot()
        assert state["counts"]["attempts"] == 1, state
        assert state["counts"]["unresolved_attempts"] == 1, state
        assert state["counts"]["active_reservations"] == 1, state
        assert host.inspect_case(case)["launches"] == 1, "actual launches changed"
        print(
            "PASS duplicate-request: synchronized duplicate + late duplicate, "
            "attempts=1, unresolved=1, actual launches=1"
        )

        # --- Different requests competing for the last slot -------------------
        ledger = SlotLedger(capacity=1, path=tmp / "last-slot-ledger.json")
        results = concurrent_submits(
            ledger,
            [
                {
                    "logical_id": logical_request("request alpha"),
                    "submission_id": "alpha",
                    "now": 0.0,
                },
                {
                    "logical_id": logical_request("request beta"),
                    "submission_id": "beta",
                    "now": 0.0,
                },
            ],
        )
        winner, grant, others = reserved_and_other(results)
        blocked_id, blocked = others[0]
        assert blocked["kind"] == "blocked", results
        assert_launch_denied(ledger, blocked_id, "blocked request")

        case = tmp / "last-slot-case"
        grant, intent, launched, inspection = launch_granted(
            delegist, case, admission, ledger, winner
        )
        decision = host.reconcile(
            intent, host.receipt_outcome(launched["stdout"], launched["exit_code"]), inspection
        )
        assert decision["state"] == "completed", decision
        ledger.complete(winner, "artifact verified", now=10.0)
        state = ledger.snapshot()
        assert state["counts"]["attempts"] == 1, state
        assert state["counts"]["active_reservations"] == 0, state
        assert state["counts"]["blocked_submissions"] == 1, state
        assert host.inspect_case(case)["launches"] == 1
        print(
            "PASS last-slot: synchronized different requests, reservations=1, "
            "blocked=1, actual launches=1"
        )

        # --- Interruption does not release the slot by elapsed time -----------
        ledger = SlotLedger(capacity=1, path=tmp / "interrupted-ledger.json")
        first = ledger.submit(
            logical_request("interrupt after the prompt"), "interrupted", now=0.0
        )
        assert first["kind"] == "reserved", first
        case = tmp / "interrupted-case"
        intent = host.write_intent(
            case, admission, attempt_id=first["attempt"]["attempt_id"]
        )
        ledger.authorize_launch("interrupted")
        launched = host.launch_once(
            delegist, case, admission, artifact_mode="stall", kill_after_prompt=True
        )
        inspection = host.inspect_case(case)
        assert inspection["launches"] == 1, inspection
        ledger.record_launch("interrupted", inspection["launches"])
        outcome = host.receipt_outcome(None, launched["exit_code"])
        decision = host.reconcile(intent, outcome, inspection)
        assert decision["state"] == "unresolved", decision
        ledger.mark_unresolved("interrupted", "killed after prompt; receipt missing")

        released = ledger.release_expired(now=10_000.0)
        assert released == [], released
        blocked = ledger.submit(
            logical_request("run after the interrupted slot"), "next-blocked", now=10_000.0
        )
        assert blocked["kind"] == "blocked", blocked
        assert_launch_denied(ledger, "next-blocked", "blocked after interruption")
        state = ledger.snapshot()
        assert state["counts"]["unresolved_attempts"] == 1, state
        assert state["counts"]["active_reservations"] == 1, state

        quarantine = host.quarantine_residual(case, launched["worker"])
        assert host.ARTIFACT_NAME in quarantine["quarantined"], quarantine
        after_quarantine = host.inspect_case(case)
        assert not after_quarantine["pids"]["mock"]["alive"], after_quarantine
        assert not (launched["worker"] / host.ARTIFACT_NAME).exists(), after_quarantine
        ledger.recover(
            "interrupted",
            f"quarantined={quarantine['quarantined']},"
            f"terminated={quarantine['descendants_terminated']}",
            now=10_001.0,
        )
        assert ledger.snapshot()["counts"]["active_reservations"] == 0
        retried = ledger.submit(
            logical_request("run after the interrupted slot"), "next-retry", now=10_002.0
        )
        assert retried["kind"] == "reserved", retried
        next_case = tmp / "next-case"
        grant, intent, launched, inspection = launch_granted(
            delegist, next_case, admission, ledger, "next-retry"
        )
        ledger.complete("next-retry", "artifact verified after slot release", now=10_003.0)
        state = ledger.snapshot()
        assert state["counts"]["attempts"] == 2, state
        assert state["counts"]["active_reservations"] == 0, state
        assert host.inspect_case(case)["launches"] == 1, "interrupted case relaunched"
        assert host.inspect_case(next_case)["launches"] == 1, "next case launch count"
        print(
            "PASS interrupted-slot: elapsed time released 0, blocked denied, "
            "explicit recovery then 1 launch"
        )

        print("PASS: all F10 contention scenarios")
    finally:
        if keep:
            print(f"artifacts kept under {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
