#!/usr/bin/env python3
"""Safe-recovery scenarios for lost receipts and interruptions (F08).

Dispatch intent is persisted before every launch. Cases:

- lost-receipt: Delegist completes but the receipt body is lost at the
  host; the outcome stays unresolved, retries stay at zero, and only
  verification of the identifiable artifact resumes (the original
  unknown outcome remains in the record).
- malformed-receipt: the peer emits a non-JSON frame; Delegist reports
  unknown and the host holds unresolved with zero retries.
- contradictory-records: receipt and report disagree; unresolved.
- killed-after-prompt: Delegist is killed after the prompt was sent;
  unresolved, residual artifact quarantined, orphaned mock stopped.
- failed-child: a failed/unknown run leaves a residual change and the
  mock spawns a descendant process; host inspection records the
  descendant (Delegist's containment reaps the adapter's process tree,
  so it must be found dead, not alive) and the residual artifact is
  quarantined (Git-state equivalent: worker file digests vs snapshot).
- never-started: intent persisted, nothing launched; a new attempt is
  allowed only with fresh authorization, then launches exactly once.
- contextist-append: resending the same command_id/payload returns the
  original head (no duplicate revision); a stale-head write is
  rejected and must be retried with a new command after re-reading.

Usage: python3 tests/run_integration_recovery.py [--keep]
"""

import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "scripts"))

import integration_host as host  # noqa: E402
from run_integration_blocked import route  # noqa: E402
from run_integration_clis import BINARIES, build_env, run  # noqa: E402

BASE_INPUT = ROOT / "tests/fixtures/allocist-selected.input.json"


def admitted(allocist):
    data = json.loads(BASE_INPUT.read_text(encoding="utf-8"))
    _stage, _kind, _decision, admission = route(allocist, data)
    assert admission is not None
    host.reserve(admission)
    return admission


def verdict_of(path):
    return host.independent_verdict(path, host.EXPECTED_TEXT)


def assert_unresolved(decision, label):
    assert decision["state"] == "unresolved", (label, decision)
    assert not decision["may_retry"], (label, decision)
    assert not decision["may_new_attempt"], (label, decision)


def main(argv):
    keep = "--keep" in argv
    tmp = Path(tempfile.mkdtemp(prefix="factorist-f08-"))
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
        admission = admitted(allocist)

        # --- Lost receipt: unresolved, verify-only resume -------------------
        case = tmp / "lost-receipt"
        intent = host.write_intent(case, admission)
        launched = host.launch_once(delegist, case, admission, drop_receipt=True)
        assert launched["receipt_missing"] and launched["launches"] == 1
        outcome = host.receipt_outcome(None, launched["exit_code"])
        decision = host.reconcile(intent, outcome, host.inspect_case(case))
        assert_unresolved(decision, "lost-receipt")
        assert decision["verification_resume_allowed"]
        verdict = verdict_of(launched["worker"] / host.ARTIFACT_NAME)
        assert verdict["verdict"] == "pass", verdict
        acceptance = host.acceptance_decision(outcome["status"], verdict, evidence_ok=False)
        assert not acceptance["accepted"], acceptance
        assert host.inspect_case(case)["launches"] == 1
        print("PASS lost-receipt: unresolved, retries=0, verification resumed alone")

        # --- Malformed receipt -----------------------------------------------
        case = tmp / "malformed"
        intent = host.write_intent(case, admission)
        launched = host.launch_once(delegist, case, admission, artifact_mode="malformed")
        outcome = host.receipt_outcome(launched["stdout"], launched["exit_code"])
        assert outcome["status"] == "unknown", (outcome, launched["receipt"])
        decision = host.reconcile(intent, outcome, host.inspect_case(case))
        assert_unresolved(decision, "malformed")
        assert launched["launches"] == 1
        print(f"PASS malformed-receipt: Delegist/host hold unknown ({outcome['reason']})")

        # --- Contradictory receipt vs report ----------------------------------
        case = tmp / "contradictory"
        intent = host.write_intent(case, admission)
        launched = host.launch_once(delegist, case, admission)
        assert launched["receipt"]["status"] == "completed"
        report_path = next((case / "home").rglob("report.json"))
        report = json.loads(report_path.read_text(encoding="utf-8"))
        report["status"] = "failed"
        report_path.write_text(json.dumps(report), encoding="utf-8")
        reason = host.check_receipt_report_consistency(launched["receipt"], report)
        assert reason is not None and "contradictory" in reason
        outcome = {"status": "unknown", "receipt": launched["receipt"], "reason": reason}
        decision = host.reconcile(intent, outcome, host.inspect_case(case))
        assert_unresolved(decision, "contradictory")
        print("PASS contradictory-records: receipt/report mismatch held unresolved")

        # --- Killed after prompt (interruption around dispatch) -------------- -
        case = tmp / "killed"
        intent = host.write_intent(case, admission)
        launched = host.launch_once(
            delegist, case, admission, artifact_mode="stall", kill_after_prompt=True
        )
        assert launched["killed"] and launched["launches"] == 1, launched
        outcome = host.receipt_outcome(None, launched["exit_code"])
        inspection = host.inspect_case(case)
        decision = host.reconcile(intent, outcome, inspection)
        assert_unresolved(decision, "killed")
        result = host.quarantine_residual(case, launched["worker"])
        assert host.ARTIFACT_NAME in result["quarantined"]
        after = host.inspect_case(case)
        assert not after["pids"]["mock"]["alive"], after
        quarantined = case / "quarantine" / host.ARTIFACT_NAME
        assert verdict_of(quarantined)["verdict"] == "pass"
        print("PASS killed-after-prompt: unresolved, quarantined, mock descendant stopped")

        # --- Failed run: residual change + lingering descendant ---------------
        case = tmp / "failed-child"
        intent = host.write_intent(case, admission)
        launched = host.launch_once(delegist, case, admission, artifact_mode="failed-child")
        assert launched["launches"] == 1
        outcome = host.receipt_outcome(launched["stdout"], launched["exit_code"])
        assert outcome["status"] in ("failed", "unknown"), outcome
        inspection = host.inspect_case(case)
        decision = host.reconcile(intent, outcome, inspection)
        assert decision["state"] in ("failed", "unresolved"), decision
        assert not decision["may_retry"] and not decision["may_new_attempt"]
        assert host.ARTIFACT_NAME in decision["residual_files"], decision
        # Delegist containment reaps the adapter's process tree: the
        # descendant must be recorded by inspection and found dead.
        # (A descendant that outlives Delegist itself is covered by
        # the killed-after-prompt case above, where the host stops it.)
        assert "child" in inspection["pids"], inspection
        assert not inspection["pids"]["child"]["alive"], inspection
        assert decision["descendants_alive"] == [], decision
        result = host.quarantine_residual(case, launched["worker"])
        assert result["quarantined"] == [host.ARTIFACT_NAME], result
        after = host.inspect_case(case)
        assert not after["pids"]["child"]["alive"], after
        assert not (launched["worker"] / host.ARTIFACT_NAME).exists()
        quarantined = case / "quarantine" / host.ARTIFACT_NAME
        assert quarantined.read_text(encoding="utf-8") == host.WRONG_TEXT
        print(
            f"PASS failed-child: receipt={outcome['status']}, residual quarantined, "
            "descendant recorded by inspection and verified not alive"
        )

        # --- Never started: new attempt only with fresh authorization ---------
        case = tmp / "never-started"
        intent = host.write_intent(case, admission)
        worker = case / "worker"
        worker.mkdir(parents=True, exist_ok=True)
        (worker / host.ARTIFACT_NAME).write_text("stale\n", encoding="utf-8")
        (worker / "criteria.txt").write_text(host.EXPECTED_TEXT, encoding="utf-8")
        outcome = host.receipt_outcome(None, None)
        decision = host.reconcile(intent, outcome, host.inspect_case(case))
        assert decision["state"] == "not_started" and decision["never_started"], decision
        assert not decision["may_new_attempt"], decision
        fresh = admitted(allocist)
        host.write_intent(case, fresh, attempt_id="attempt-002")
        decision = host.reconcile(
            intent, outcome, host.inspect_case(case), fresh_authorization=True
        )
        assert decision["may_new_attempt"], decision
        launched = host.launch_once(delegist, case, fresh)
        assert launched["receipt"]["status"] == "completed"
        assert launched["launches"] == 1, launched
        print("PASS never-started: new attempt only after fresh authorization, total launches=1")

        # --- Contextist append-only failure: idempotent resend ------------------
        case = tmp / "contextist-append"
        case.mkdir(parents=True, exist_ok=True)
        db_path = case / "context.db"
        policy_path = case / "policy.json"
        policy_path.write_text(
            json.dumps(
                {
                    "principal": host.PRINCIPAL,
                    "work": {host.WORK: ["read", "initialize", "plan", "update"]},
                }
            ),
            encoding="utf-8",
        )
        client = host.ContextistClient(binaries["contextist"], db_path, policy_path)
        head1 = client.call(
            {
                "op": "initialize",
                "work": host.WORK,
                "title": "F08 append recovery",
                "command_id": "f08-init",
            }
        )["head"]
        change = {
            "type": "register_objective",
            "id": "goal",
            "text": "Recover appends idempotently after a lost response.",
        }
        head2 = client.commit(head1, "f08-objective", change)
        assert head2["revision"] == 2
        # Exact resend (same command_id and payload): original head, no duplicate.
        resent = client.commit(head1, "f08-objective", change)
        assert resent == head2, (resent, head2)
        # Stale head with a new command is rejected; re-read and retry fresh.
        try:
            client.commit(
                head1,
                "f08-objective-2",
                {
                    "type": "save_checkpoint",
                    "id": "handoff",
                    "next_step": "Retry after re-reading the head.",
                },
            )
            raise AssertionError("stale commit unexpectedly accepted")
        except host.HostError as exc:
            assert "stale" in str(exc), exc
        current = client.call({"op": "read", "work": host.WORK})["head"]
        assert current == head2
        head3 = client.commit(
            current,
            "f08-checkpoint",
            {
                "type": "save_checkpoint",
                "id": "handoff",
                "next_step": "Retry after re-reading the head.",
            },
        )
        assert head3["revision"] == 3
        print("PASS contextist-append: same-command resend is idempotent; stale rejected then retried")

        print("PASS: all F08 safe-recovery scenarios")
    finally:
        if keep:
            print(f"artifacts kept under {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
