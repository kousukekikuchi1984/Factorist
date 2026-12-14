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


def observation_ids(read_result):
    rows = (read_result.get("supplemental") or {}).get("observations") or []
    return [row.get("?observation") for row in rows if isinstance(row, dict)]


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
        head_before_objective = head
        objective_change = {
            "type": "register_objective",
            "id": "goal",
            "text": OBJECTIVE,
        }
        head = client_a.commit_for(
            host.WORK, head_before_objective, "a-objective", objective_change
        )
        head_after_objective = head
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
        # An identical resend by the owning principal (same command_id,
        # payload, and original expected head) returns the original head
        # and does not duplicate the objective.
        replayed = client_a.commit_for(
            host.WORK, head_before_objective, "a-objective", objective_change
        )
        assert replayed == head_after_objective, (replayed, head_after_objective)
        before_handoff = host.resume_summary(
            client_a.call({"op": "read", "work": host.WORK, "supplemental_limit": 100})
        )
        assert before_handoff["objectives"] == [OBJECTIVE], before_handoff
        assert before_handoff["head"]["revision"] == head["revision"], before_handoff

        # Reusing a successful command_id with a different payload is
        # rejected rather than applied.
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
        assert "command_conflict" in text, text
        assert client_a.call({"op": "read", "work": host.WORK})["head"] == head
        print("PASS identical-replay: original head returned, objective not duplicated")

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

        # B recovers the unresolved attempt from the host's protected
        # records; nothing is taken from A's discarded session.
        protected_intent = host.load_intent(case)
        assert protected_intent == intent
        assert protected_intent["state"] == "prepared", protected_intent
        unresolved = host.inspect_case(case)
        assert unresolved["launches"] == 1 and unresolved["report_present"], unresolved

        # --- Agent B: recover with B's own permissions --------------------------
        policy_b = write_policy(tmp / "agent-b.json", "agent-b", ["read", "update"])
        client_b = host.ContextistClient(binaries["contextist"], db_path, policy_b)
        read_result = client_b.call(
            {"op": "read", "work": host.WORK, "supplemental_limit": 100}
        )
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
        assert "forbidden" in text, text
        print("PASS handoff-permissions: B plan write and other-work read are forbidden")

        # --- Stale revision and stale generation ---------------------------------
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
            client_b,
            {
                "op": "commit",
                "work": host.WORK,
                "expected": {
                    "revision": head["revision"],
                    "generation": head["generation"] + 1,
                },
                "command_id": "b-stale-generation",
                "change": {
                    "type": "save_checkpoint",
                    "id": "handoff",
                    "next_step": "Stale generation must be rejected.",
                },
            },
        )
        assert "stale" in text, text
        assert client_b.call({"op": "read", "work": host.WORK})["head"] == head
        print("PASS stale-head: stale revision and stale generation rejected")

        # --- Failed write retained, retried after re-read, no relaunch ---------
        verdict = host.independent_verdict(
            launched["worker"] / host.ARTIFACT_NAME, host.EXPECTED_TEXT
        )
        assert verdict["verdict"] == "pass", verdict
        pending_change = {
            "type": "record_observation",
            "id": "attempt-001-result",
            "text": (
                "B recovered attempt-001; independent verdict "
                f"{verdict['verdict']} recorded without relaunch."
            ),
            "category": "progress",
            "evidence": "delegist-contract",
        }
        failed_write = {
            "op": "commit",
            "work": host.WORK,
            "expected": a_head_stale,
            "command_id": "b-observation-1",
            "change": pending_change,
        }
        try:
            host.commit_retaining_pending(case, client_b, failed_write)
        except host.HostError as exc:
            text = str(exc)
        else:
            raise AssertionError("stale write unexpectedly accepted")
        assert "stale" in text, text
        retained = host.load_pending_write(case)
        assert retained["command_id"] == failed_write["command_id"], retained
        assert retained["expected"] == a_head_stale, retained
        assert retained["change"] == pending_change, retained
        assert client_b.call({"op": "read", "work": host.WORK})["head"] == head
        before_retry = client_b.call(
            {"op": "read", "work": host.WORK, "supplemental_limit": 100}
        )
        assert "attempt-001-result" not in observation_ids(before_retry), before_retry
        head = client_b.commit_for(
            host.WORK, head, "b-observation-2", retained["change"]
        )
        host.discard_pending_write(case)
        assert not (case / "pending-write.json").exists()
        after_retry = client_b.call(
            {"op": "read", "work": host.WORK, "supplemental_limit": 100}
        )
        assert observation_ids(after_retry).count("attempt-001-result") == 1, after_retry
        inspection = host.inspect_case(case)
        assert inspection["launches"] == 1, inspection
        print(
            "PASS failed-write-recovery: pending write retained, retried once, "
            "landed once, launches=1"
        )

        # --- B completes the attempt record --------------------------------------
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
        final = host.resume_summary(
            client_b.call(
                {"op": "read", "work": host.WORK, "supplemental_limit": 100}
            )
        )
        assert final["open_questions"] == [], final
        assert final["checkpoint"] == "Attempt-001 recovered by B; proceed to F10.", final
        assert final["head"] == head
        assert host.inspect_case(case)["launches"] == 1
        outcome = {
            "attempt_id": protected_intent["attempt_id"],
            "principal": "agent-b",
            "status": "recovered",
            "receipt": "missing",
            "verdict": verdict["verdict"],
            "launches": inspection["launches"],
            "contextist_head": final["head"],
        }
        host.record_attempt_outcome(case, outcome)
        assert host.load_attempt_outcome(case) == outcome
        assert outcome["attempt_id"] == host.ATTEMPT_ID
        print(
            "PASS handoff-complete: unresolved attempt restored and completed, "
            "question resolved, checkpoint updated, launches=1"
        )

        print("PASS: all F09 handoff scenarios")
    finally:
        if keep:
            print(f"artifacts kept under {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
