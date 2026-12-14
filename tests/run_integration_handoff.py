#!/usr/bin/env python3
"""Agent-handoff recovery scenarios for the real CLIs (F09).

Outer-loop agent A initializes the work in Contextist, records the
mandatory context (objective, constraints, evidence, an open question,
a checkpoint), and starts an attempt whose receipt is lost (the F08
unresolved case). A's session directory is then discarded. A different
principal B, with its own restricted policy, recovers from the work ID
and the host's protected attempt records only:

- mandatory objective/constraints/evidence/question/checkpoint are
  restored by reading Contextist (no chat history is transferred);
- B cannot use permissions it was not granted (plan writes and other
  works are forbidden);
- stale expected heads and invalid command_id reuse are rejected,
  while an identical replay does not duplicate records;
- a failed Contextist write is retained as a pending write and
  retried after re-reading, without relaunching the worker;
- B completes the attempt record (verdict, observation, resolved
  question, checkpoint) with the launch count still exactly 1.

Usage: python3 tests/run_integration_handoff.py [--keep]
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
OBJECTIVE = "Verify the handoff recovers the attempt without relaunching."
CONSTRAINT = "Reconcile the lost receipt before any new dispatch."
QUESTION = "Which acceptance check should run first?"
EVIDENCE_SOURCE = (
    "https://github.com/kousukekikuchi1984/Delegist/blob/"
    "fafc9aabac3a890d990171e2d7a3becee2d7a40d447a06fe9a59742a31633e1a/docs/architecture.md"
)


def write_policy(path, principal, permissions):
    path.write_text(
        json.dumps({"principal": principal, "work": {host.WORK: permissions}}),
        encoding="utf-8",
    )
    return path


def error_text(client, operation):
    try:
        client.call(operation)
    except host.HostError as exc:
        return str(exc)
    raise AssertionError(f"operation unexpectedly succeeded: {operation}")


def main(argv):
    keep = "--keep" in argv
    tmp = Path(tempfile.mkdtemp(prefix="factorist-f09-"))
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

        data = json.loads(BASE_INPUT.read_text(encoding="utf-8"))
        _s, _k, _d, admission = route(allocist, data)
        assert admission is not None
        host.reserve(admission)

        # --- Agent A: mandatory context + unresolved attempt ------------------
        db_path = tmp / "context.db"
        policy_a = write_policy(
            tmp / "agent-a.json", "agent-a", ["read", "initialize", "plan", "update"]
        )
        client_a = host.ContextistClient(binaries["contextist"], db_path, policy_a)
        head = client_a.call(
            {
                "op": "initialize",
                "work": host.WORK,
                "title": "F09 handoff",
                "command_id": "a-init",
            }
        )["head"]
        head = client_a.commit_for(
            host.WORK, head, "a-objective",
            {"type": "register_objective", "id": "goal", "text": OBJECTIVE},
        )
        head = client_a.commit_for(
            host.WORK, head, "a-constraint",
            {"type": "register_constraint", "id": "reconcile-first", "text": CONSTRAINT},
        )
        head = client_a.commit_for(
            host.WORK, head, "a-evidence",
            {"type": "register_evidence", "id": "delegist-contract", "source": EVIDENCE_SOURCE},
        )
        head = client_a.commit_for(
            host.WORK, head, "a-observation",
            {
                "type": "record_observation",
                "id": "contract-reviewed",
                "text": "Delegist contract reviewed at the pinned revision.",
                "category": "progress",
                "evidence": "delegist-contract",
            },
        )
        head = client_a.commit_for(
            host.WORK, head, "a-question",
            {"type": "register_question", "id": "host-verifier", "text": QUESTION},
        )
        head = client_a.commit_for(
            host.WORK, head, "a-checkpoint",
            {
                "type": "save_checkpoint",
                "id": "handoff",
                "next_step": "B: reconcile attempt-001 and record the verdict.",
            },
        )
        a_head_stale = {"revision": 1, "generation": 1}

        session_a = tmp / "agent-a-session"
        session_a.mkdir()
        (session_a / "chat-history.json").write_text(
            json.dumps({"marker": "A-CHAT-ONLY", "history": ["private reasoning"]}),
            encoding="utf-8",
        )
        case = tmp / "attempt-case"
        intent = host.write_intent(case, admission)
        launched = host.launch_once(delegist, case, admission, drop_receipt=True)
        assert launched["receipt_missing"] and launched["launches"] == 1

        # Discard A's session entirely; B gets only the work ID and the
        # host's protected attempt records (intent + case inspection).
        shutil.rmtree(session_a)
        assert not session_a.exists()

        # --- Agent B: recover with B's own permissions --------------------------
        policy_b = write_policy(tmp / "agent-b.json", "agent-b", ["read", "update"])
        client_b = host.ContextistClient(binaries["contextist"], db_path, policy_b)
        read_result = client_b.call({"op": "read", "work": host.WORK})
        summary = host.resume_summary(read_result)
        assert summary["objectives"] == [OBJECTIVE], summary
        assert summary["constraints"] == [CONSTRAINT], summary
        assert summary["evidence_sources"] == [EVIDENCE_SOURCE], summary
        assert summary["open_questions"] == [QUESTION], summary
        assert summary["checkpoint"] == "B: reconcile attempt-001 and record the verdict.", summary
        head = summary["head"]
        print("PASS handoff-restore: mandatory context recovered by B, no chat history")

        # B's permissions are its own: no plan writes, no other works.
        text = error_text(
            client_b,
            {
                "op": "commit",
                "work": host.WORK,
                "expected": head,
                "command_id": "b-plan-attempt",
                "change": {
                    "type": "register_constraint",
                    "id": "b-constraint",
                    "text": "B must not be able to plan.",
                },
            },
        )
        assert "forbidden" in text, text
        text = error_text(client_b, {"op": "read", "work": "other-work"})
        assert "forbidden" in text or "not_found" in text, text
        print("PASS handoff-permissions: B plan write and other-work read are forbidden")

        # --- Stale head and command_id reuse -------------------------------------
        text = error_text(
            client_b,
            {
                "op": "commit",
                "work": host.WORK,
                "expected": a_head_stale,
                "command_id": "b-stale-checkpoint",
                "change": {
                    "type": "save_checkpoint",
                    "id": "handoff",
                    "next_step": "Stale write must be rejected.",
                },
            },
        )
        assert "stale" in text, text

        text = error_text(
            client_a,
            {
                "op": "commit",
                "work": host.WORK,
                "expected": head,
                "command_id": "a-objective",
                "change": {
                    "type": "register_objective",
                    "id": "goal-rewritten",
                    "text": "Different payload under a reused command_id.",
                },
            },
        )
        assert "command_conflict" in text or "invalid_change" in text, text
        assert client_b.call({"op": "read", "work": host.WORK})["head"] == head
        print("PASS stale-and-reuse: stale head and reused command_id rejected")

        # Identical replay by B must not duplicate the record/revision.
        try:
            replayed = client_b.commit_for(
                host.WORK,
                a_head_stale,
                "a-objective",
                {"type": "register_objective", "id": "goal", "text": OBJECTIVE},
            )
            outcome = f"returned head {replayed}"
            assert replayed["revision"] == 2, replayed
        except host.HostError as exc:
            outcome = f"rejected ({exc})"
            # B lacks the plan permission for this change type, so the
            # replay is forbidden; under the owning principal the
            # identical-replay idempotence is covered in F08.
            assert any(
                code in str(exc)
                for code in (
                    "command_conflict",
                    "invalid_change",
                    "stale",
                    "already_exists",
                    "forbidden",
                )
            ), exc
        assert (
            client_b.call({"op": "read", "work": host.WORK})["head"] == head
        )
        print(f"PASS identical-replay: no duplication ({outcome})")

        # --- Failed write retained, retried after re-read, no relaunch ---------
        pending = {
            "command_id": "b-observation-1",
            "change": {
                "type": "record_observation",
                "id": "attempt-001-result",
                "text": "B recovered attempt-001; verdict recorded without relaunch.",
                "category": "progress",
                "evidence": "delegist-contract",
            },
        }
        host.save_pending_write(case, pending)
        text = error_text(
            client_b,
            {
                "op": "commit",
                "work": host.WORK,
                "expected": a_head_stale,
                "command_id": pending["command_id"],
                "change": pending["change"],
            },
        )
        assert "stale" in text, text
        retained = host.load_pending_write(case)
        assert retained == pending
        head_now = client_b.call({"op": "read", "work": host.WORK})["head"]
        head = client_b.commit_for(
            host.WORK, head_now, "b-observation-2", retained["change"]
        )
        inspection = host.inspect_case(case)
        assert inspection["launches"] == 1, inspection
        print("PASS failed-write-recovery: pending write retained and retried, launches=1")

        # --- B completes the attempt record --------------------------------------
        verdict = host.independent_verdict(
            launched["worker"] / host.ARTIFACT_NAME, host.EXPECTED_TEXT
        )
        assert verdict["verdict"] == "pass", verdict
        head = client_b.commit_for(
            host.WORK,
            head,
            "b-resolve-question",
            {"type": "resolve_question", "id": "host-verifier"},
        )
        head = client_b.commit_for(
            host.WORK,
            head,
            "b-checkpoint",
            {
                "type": "save_checkpoint",
                "id": "handoff",
                "next_step": "Attempt-001 recovered by B; proceed to F10.",
            },
        )
        final = host.resume_summary(client_b.call({"op": "read", "work": host.WORK}))
        assert final["open_questions"] == [], final
        assert final["checkpoint"] == "Attempt-001 recovered by B; proceed to F10.", final
        assert final["head"] == head
        assert host.inspect_case(case)["launches"] == 1
        assert intent["attempt_id"] == host.ATTEMPT_ID
        print("PASS handoff-complete: question resolved, checkpoint updated, launches=1")

        print("PASS: all F09 handoff scenarios")
    finally:
        if keep:
            print(f"artifacts kept under {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
