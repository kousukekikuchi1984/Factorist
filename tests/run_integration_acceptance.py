#!/usr/bin/env python3
"""Independent-acceptance scenarios for the real CLIs (F07).

Each case launches Delegist once against the mock peer (or not at all
where noted), then checks acceptance independently of the receipt:

- missing-edit: receipt completed, but the required edit never
  happened; the independent verdict fails. A tamper variant also
  rewrites the worker-visible criteria copy; the host-held expected
  digest is unaffected and acceptance still fails.
- evidence-substitution: re-registering the same evidence ID with a
  different digest is rejected by Contextist, and a substitute source
  fails digest verification against the artifact.
- cross-work-evidence: evidence registered under another work item
  cannot be read back (not_found) for this work item.
- verifier-interruption: an interrupted verifier yields inconclusive
  (distinct from success); rechecking the same digest afterwards
  passes without relaunching the worker.
- recheck-no-relaunch: repeated verification never relaunches.

Usage: python3 tests/run_integration_acceptance.py [--keep]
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
OTHER_WORK = "other-work"
EVIDENCE_ID = "attempt-001-evidence"


def admitted(allocist):
    data = json.loads(BASE_INPUT.read_text(encoding="utf-8"))
    _stage, _kind, _decision, admission = route(allocist, data)
    assert admission is not None
    host.reserve(admission)
    return admission


def launch_count(case_root):
    log = Path(case_root) / "launches.jsonl"
    if not log.exists() or not log.read_text(encoding="utf-8").strip():
        return 0
    return len(log.read_text(encoding="utf-8").strip().splitlines())


def recheck_without_relaunch(worker, case_root, expected_launches=1):
    for _ in range(2):
        host.independent_verdict(worker / host.ARTIFACT_NAME, host.EXPECTED_TEXT)
        host.verify_artifact_subprocess(worker / host.ARTIFACT_NAME, host.EXPECTED_TEXT)
    assert launch_count(case_root) == expected_launches, (
        f"rechecking relaunched the worker: {launch_count(case_root)}"
    )


def make_client(contextist_binary, root):
    db_path = root / "context.db"
    policy_path = root / "policy.json"
    policy_path.write_text(
        json.dumps(
            {
                "principal": host.PRINCIPAL,
                "work": {
                    host.WORK: ["read", "initialize", "plan", "update"],
                    OTHER_WORK: ["read", "initialize", "plan", "update"],
                },
            }
        ),
        encoding="utf-8",
    )
    return host.ContextistClient(contextist_binary, db_path, policy_path)


def initialize(client, work):
    return client.call(
        {
            "op": "initialize",
            "work": work,
            "title": f"work {work}",
            "command_id": f"init-{work}",
        }
    )["head"]


def commit(client, work, head, command_id, change):
    return client.call(
        {
            "op": "commit",
            "work": work,
            "expected": head,
            "command_id": command_id,
            "change": change,
        }
    )["head"]


def main(argv):
    keep = "--keep" in argv
    tmp = Path(tempfile.mkdtemp(prefix="factorist-f07-"))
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

        # --- Completed receipt, missing required edit -----------------------
        for mode, label in (("missing", "missing-edit"), ("tamper", "criteria-tamper")):
            case_root = tmp / label
            launched = host.launch_once(
                delegist, case_root, admission, artifact_mode=mode
            )
            assert launched["receipt"]["status"] == "completed", launched["receipt"]
            assert launched["launches"] == 1
            expected_digest = host.sha256_hex(host.EXPECTED_TEXT.encode())
            verdict = host.independent_verdict(
                launched["worker"] / host.ARTIFACT_NAME, host.EXPECTED_TEXT
            )
            assert verdict["verdict"] == "fail", verdict
            assert verdict["sha256"] != expected_digest
            if mode == "tamper":
                criteria = (launched["worker"] / "criteria.txt").read_text(encoding="utf-8")
                assert criteria == host.WRONG_TEXT, "worker tampered its criteria copy"
                assert host.sha256_hex(host.EXPECTED_TEXT.encode()) == expected_digest
            decision = host.acceptance_decision("completed", verdict, evidence_ok=True)
            assert not decision["accepted"], decision
            recheck_without_relaunch(launched["worker"], case_root)
            print(
                f"PASS {label}: receipt completed but independent acceptance "
                f"fails (verdict=fail, launches=1 after rechecks)"
            )

        # --- Evidence substitution ------------------------------------------
        case_root = tmp / "evidence"
        launched = host.launch_once(delegist, case_root, admission)
        assert launched["receipt"]["status"] == "completed"
        digest = host.artifact_digest(launched["worker"] / host.ARTIFACT_NAME)
        source = f"factorist:{host.ATTEMPT_ID}/artifact/sha256:{digest}"
        client = make_client(binaries["contextist"], case_root)
        head = initialize(client, host.WORK)
        head = commit(
            client,
            host.WORK,
            head,
            "f07-evidence",
            {"type": "register_evidence", "id": EVIDENCE_ID, "source": source},
        )
        wrong_source = (
            f"factorist:{host.ATTEMPT_ID}/artifact/sha256:"
            f"{host.sha256_hex(host.WRONG_TEXT.encode())}"
        )
        try:
            commit(
                client,
                host.WORK,
                head,
                "f07-evidence-substitute",
                {"type": "register_evidence", "id": EVIDENCE_ID, "source": wrong_source},
            )
            substituted = client.call(
                {"op": "read_evidence", "work": host.WORK, "id": EVIDENCE_ID}
            )["evidence"]["?source"]
            reason = host.verify_evidence_source(substituted, digest)
            assert reason is not None, "substituted evidence was accepted"
            how = "substitution replaced the source and digest verification caught it"
        except host.HostError as exc:
            text = str(exc)
            assert any(code in text for code in ("already_exists", "invalid_change")), text
            how = "Contextist rejected re-registering the evidence ID"
            reason = host.verify_evidence_source(wrong_source, digest)
            assert reason is not None and "substitution" in reason
        read_back = client.call(
            {"op": "read_evidence", "work": host.WORK, "id": EVIDENCE_ID}
        )["evidence"]["?source"]
        assert read_back == source, read_back
        assert host.verify_evidence_source(read_back, digest) is None
        print(f"PASS evidence-substitution: {how}; original evidence intact")

        # --- Cross-work evidence reference ----------------------------------
        other_root = tmp / "cross-work"
        other_root.mkdir(parents=True, exist_ok=True)
        client2 = make_client(binaries["contextist"], other_root)
        other_head = initialize(client2, OTHER_WORK)
        client2_head = commit(
            client2,
            OTHER_WORK,
            other_head,
            "f07-other-evidence",
            {"type": "register_evidence", "id": EVIDENCE_ID, "source": source},
        )
        assert client2_head["revision"] == 2
        # The evidence exists, but only under OTHER_WORK.
        found = client2.call(
            {"op": "read_evidence", "work": OTHER_WORK, "id": EVIDENCE_ID}
        )
        assert found["evidence"]["?source"] == source
        try:
            client2.call({"op": "read_evidence", "work": host.WORK, "id": EVIDENCE_ID})
            raise AssertionError("cross-work evidence was accepted for the wrong work")
        except host.HostError as exc:
            assert "not_found" in str(exc), exc
        print("PASS cross-work-evidence: other work's evidence is not_found here")

        # --- Verifier interruption, then recheck without relaunch -----------
        case_root = tmp / "interrupted"
        launched = host.launch_once(delegist, case_root, admission)
        assert launched["receipt"]["status"] == "completed" and launched["launches"] == 1
        artifact = launched["worker"] / host.ARTIFACT_NAME
        interrupted = host.verify_artifact_subprocess(
            artifact, host.EXPECTED_TEXT, timeout=1, delay=30
        )
        assert interrupted["verdict"] == "inconclusive", interrupted
        decision = host.acceptance_decision("completed", interrupted, evidence_ok=True)
        assert not decision["accepted"]
        assert any("inconclusive" in r for r in decision["reasons"])
        rechecked = host.verify_artifact_subprocess(artifact, host.EXPECTED_TEXT)
        assert rechecked["verdict"] == "pass", rechecked
        decision = host.acceptance_decision("completed", rechecked, evidence_ok=True)
        assert decision["accepted"], decision
        recheck_without_relaunch(launched["worker"], case_root)
        print(
            "PASS verifier-interruption: inconclusive is not success; "
            "same-digest recheck passes with launches=1"
        )

        print("PASS: all F07 independent-acceptance scenarios")
    finally:
        if keep:
            print(f"artifacts kept under {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
