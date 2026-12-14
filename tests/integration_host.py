#!/usr/bin/env python3
"""Small test host connecting the three real component CLIs offline.

Scenario (normal path only, F05):

1. Contextist (temp SQLite DB, agent protocol over stdio): initialize a
   work item and record the objective and constraints.
2. Allocist (fixed input fixture): obtain a routing decision.
3. Host admission: the decision must be Selected and its binding must
   resolve through the host's trusted catalog to a Delegist launcher,
   exact selector, and pinned adapter version.
4. Delegist: one launch against a mock ACP peer (no live credentials,
   inference, or charges) that produces a known-good artifact.
5. Independent verdict: the artifact is re-read and compared with the
   expected digest without trusting the receipt; execution status and
   verdict are recorded separately.
6. Contextist: register an evidence reference for the attempt, record
   the observation, and read the evidence reference back.

The returned summary correlates work ID/revision, routing decision,
admission, attempt, actual receipt, artifact digest, and independent
verdict. Later steps (F06+) reuse this host for failure scenarios.
"""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

WORK = "factorist-integration"
PRINCIPAL = "factorist-host"
TASK_ALIAS = "factorist-f05"
ATTEMPT_ID = "attempt-001"
ARTIFACT_NAME = "greeting.txt"
EXPECTED_TEXT = "hello from the mock ACP peer\n"
ADAPTER_VERSION = "2.13.0"
SELECTOR = "demo/m"
CURRENT_MODEL = "demo/default"

# The host's trusted catalog, keyed by Allocist catalog_revision.
# Allocist's own "agent1" is not a Delegist agent name; the host must
# resolve it to the launcher agent and pass the exact selector through.
CATALOG = {
    "r1": {
        "agent1": {
            "launcher_agent": "codex",
            "adapter_executable": "codex-acp",
            "adapter_version": ADAPTER_VERSION,
            "selector": SELECTOR,
        }
    }
}


class HostError(Exception):
    pass


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


def artifact_digest(path):
    return sha256_hex(Path(path).read_bytes())


def independent_verdict(path, expected_text):
    """Re-read the artifact from disk; never trust the receipt."""
    path = Path(path)
    actual = path.read_bytes() if path.exists() else b""
    expected = expected_text.encode()
    return {
        "verdict": "pass" if actual == expected else "fail",
        "artifact": path.name,
        "sha256": sha256_hex(actual),
        "expected_sha256": sha256_hex(expected),
    }


def admit(decision, allocist_input, catalog=CATALOG):
    outcome = decision.get("outcome", {})
    if outcome.get("kind") != "Selected":
        raise HostError(f"routing did not select a resource: {outcome}")
    binding = outcome.get("binding", {})
    entry = catalog.get(allocist_input.get("catalog_revision"), {}).get(
        binding.get("agent")
    )
    if entry is None:
        raise HostError(f"no catalog entry for agent {binding.get('agent')!r}")
    if binding.get("selector") != entry["selector"]:
        raise HostError(
            f"selector mismatch: decision {binding.get('selector')!r} "
            f"!= catalog {entry['selector']!r}"
        )
    resource = allocist_input["resources"][binding["resource"]]
    advertised = (
        allocist_input["state"]["resources"][binding["resource"]]["discovery"][
            "value"
        ]["advertised"]
    )
    if binding["selector"] not in advertised:
        raise HostError(f"selector {binding['selector']} not advertised for resource")
    if resource["agent"] != binding["agent"]:
        raise HostError("binding agent does not match the selected resource")
    return {
        "admitted": True,
        "launcher_agent": entry["launcher_agent"],
        "adapter_executable": entry["adapter_executable"],
        "adapter_version": entry["adapter_version"],
        "agent": binding["agent"],
        "model": binding["model"],
        "selector": binding["selector"],
        "provider": binding["provider"],
        "account": binding["account"],
        "profile": binding["profile"],
        "resource": binding["resource"],
    }


class ContextistClient:
    def __init__(self, binary, db_path, policy_path):
        self.binary = str(binary)
        self.db_path = str(db_path)
        self.policy_path = str(policy_path)

    def call(self, operation):
        message = {"protocol": 1, "operation": operation}
        result = subprocess.run(
            [self.binary, "agent", self.db_path, self.policy_path],
            input=json.dumps(message),
            capture_output=True,
            text=True,
            env={"PATH": os.environ.get("PATH", "")},
        )
        try:
            reply = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise HostError(f"Contextist reply is not JSON: {result.stdout!r} ({exc})")
        if result.stderr:
            raise HostError(f"Contextist wrote to stderr: {result.stderr}")
        if reply.get("ok") is not True or result.returncode != 0:
            raise HostError(f"Contextist rejected {operation.get('op')}: {reply}")
        return reply["result"]

    def commit(self, head, command_id, change):
        result = self.call(
            {
                "op": "commit",
                "work": WORK,
                "expected": head,
                "command_id": command_id,
                "change": change,
            }
        )
        return result["head"]


def run_allocist(binary, input_path):
    data = Path(input_path).read_bytes()
    result = subprocess.run(
        [str(binary)],
        input=data,
        capture_output=True,
        env={"PATH": os.environ.get("PATH", "")},
    )
    if result.returncode != 0:
        raise HostError(
            f"Allocist exited {result.returncode}: {result.stderr.decode(errors='replace')}"
        )
    return json.loads(result.stdout)


MOCK_TEMPLATE = r'''
import json
import os
import sys
from pathlib import Path

EXPECTED_TEXT = __EXPECTED_TEXT__
ARTIFACT_NAME = __ARTIFACT_NAME__
CURRENT_MODEL = __CURRENT_MODEL__
SELECTOR = __SELECTOR__
LAUNCH_LOG = __LAUNCH_LOG__


def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def selector(current):
    return {
        "id": "backend.choice",
        "type": "select",
        "category": "model",
        "name": "Model",
        "currentValue": current,
        "options": [
            {
                "group": "g",
                "name": "Group",
                "options": [
                    {"name": "Default", "value": CURRENT_MODEL},
                    {"name": "Mock", "value": SELECTOR},
                ],
            }
        ],
    }


if sys.argv[1:] == ["--version"]:
    print("2.13.0")
    raise SystemExit(0)

work = None
for line in sys.stdin:
    request = json.loads(line)
    method = request.get("method")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": request["id"], "result": {"protocolVersion": 1}})
    elif method == "session/new":
        work = Path(request["params"]["cwd"])
        send({"jsonrpc": "2.0", "id": request["id"],
              "result": {"sessionId": "factorist-fixture",
                         "configOptions": [selector(CURRENT_MODEL)]}})
    elif method == "session/set_config_option":
        assert request["params"]["value"] == SELECTOR, request
        send({"jsonrpc": "2.0", "id": request["id"],
              "result": {"configOptions": [selector(SELECTOR)]}})
    elif method == "session/prompt":
        with open(LAUNCH_LOG, "a", encoding="utf-8") as log:
            log.write(json.dumps({"cwd": str(work), "method": method}) + "\n")
        (work / ARTIFACT_NAME).write_text(EXPECTED_TEXT, encoding="utf-8")
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": "factorist-fixture",
            "update": {"sessionUpdate": "agent_message_chunk",
                       "content": {"type": "text", "text": "mock done"}}}})
        send({"jsonrpc": "2.0", "id": request["id"], "result": {"stopReason": "end_turn"}})
    elif method == "session/cancel":
        continue
    else:
        send({"jsonrpc": "2.0", "id": request.get("id"),
              "error": {"code": -32601, "message": f"unsupported method {method}"}})
'''


def write_mock_peer(path, launch_log):
    script = (
        MOCK_TEMPLATE.replace("__EXPECTED_TEXT__", repr(EXPECTED_TEXT))
        .replace("__ARTIFACT_NAME__", repr(ARTIFACT_NAME))
        .replace("__CURRENT_MODEL__", repr(CURRENT_MODEL))
        .replace("__SELECTOR__", repr(SELECTOR))
        # Delegist clears the adapter environment (HOME/PATH only), so
        # the launch-log path must be embedded, not passed via env.
        .replace("__LAUNCH_LOG__", repr(str(launch_log)))
    )
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\n" + script.lstrip("\n"), encoding="utf-8")
    path.chmod(0o755)
    return path


def run_scenario(binaries, root, allocist_input):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    home = root / "home"
    bin_dir = root / "bin"
    worker = root / "worker"
    db_path = root / "contextist.db"
    policy_path = root / "host-policy.json"
    prompt_path = root / "prompt.txt"
    launch_log = root / "launches.jsonl"
    for directory in (home, bin_dir, worker):
        directory.mkdir(parents=True, exist_ok=True)
    policy_path.write_text(
        json.dumps(
            {
                "principal": PRINCIPAL,
                "work": {WORK: ["read", "initialize", "plan", "update"]},
            }
        ),
        encoding="utf-8",
    )

    # --- Contextist: work, objective, constraints -------------------------
    client = ContextistClient(binaries["contextist"], db_path, policy_path)
    initialized = client.call(
        {
            "op": "initialize",
            "work": WORK,
            "title": "Factorist F05 offline integration",
            "command_id": "f05-initialize",
        }
    )
    head = initialized["head"]
    initial_head = dict(head)
    head = client.commit(
        head,
        "f05-objective",
        {
            "type": "register_objective",
            "id": "goal",
            "text": "Exercise Delegist, Allocist, and Contextist together "
            "offline with a mock ACP peer, exactly one launch, and a "
            "known-good artifact.",
        },
    )
    head = client.commit(
        head,
        "f05-constraint-offline",
        {
            "type": "register_constraint",
            "id": "offline-only",
            "text": "Mock ACP peer only: no live credentials, inference, "
            "charges, or provider sends.",
        },
    )
    head = client.commit(
        head,
        "f05-constraint-verdict",
        {
            "type": "register_constraint",
            "id": "separate-verdict",
            "text": "Execution status and independent verdict are recorded "
            "separately; a receipt alone never proves acceptance.",
        },
    )
    context = client.call({"op": "read", "work": WORK})
    if "known-good artifact" not in json.dumps(context.get("mandatory", {})):
        raise HostError("objective was not read back from Contextist mandatory context")

    # --- Allocist + host admission -----------------------------------------
    allocist_input_data = json.loads(Path(allocist_input).read_text(encoding="utf-8"))
    decision = run_allocist(binaries["allocist"], allocist_input)
    admission = admit(decision, allocist_input_data)

    # --- Attempt record (persisted before launch) ---------------------------
    attempt = {
        "attempt_id": ATTEMPT_ID,
        "work_id": WORK,
        "contextist_revision": head["revision"],
        "task_alias": TASK_ALIAS,
        "routing": decision["outcome"],
        "admission": admission,
    }
    (root / "attempt.json").write_text(json.dumps(attempt, indent=2) + "\n", encoding="utf-8")

    # --- Delegist with mock ACP peer: exactly one launch --------------------
    peer = write_mock_peer(bin_dir / admission["adapter_executable"], launch_log)
    if subprocess.run([str(peer), "--version"], capture_output=True, text=True).stdout.strip() != ADAPTER_VERSION:
        raise HostError("mock peer does not report the pinned adapter version")
    (worker / ARTIFACT_NAME).write_text("stale\n", encoding="utf-8")
    prompt_path.write_text(
        f"Set {ARTIFACT_NAME} to the correct greeting.\n", encoding="utf-8"
    )
    env = {
        "HOME": str(home),
        "PATH": str(bin_dir),
        "FACTORIST_LAUNCH_LOG": str(launch_log),
    }
    result = subprocess.run(
        [
            str(binaries["delegist"]),
            "run",
            "--agent",
            admission["launcher_agent"],
            "--task",
            TASK_ALIAS,
            "--cwd",
            str(worker),
            "--prompt-file",
            str(prompt_path),
            "--model",
            admission["selector"],
        ],
        capture_output=True,
        text=True,
        env=env,
    )
    try:
        receipt = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise HostError(f"Delegist receipt is not JSON: {result.stdout!r} ({exc})")
    launches = (
        len(launch_log.read_text(encoding="utf-8").strip().splitlines())
        if launch_log.exists() and launch_log.read_text(encoding="utf-8").strip()
        else 0
    )
    if launches != 1:
        raise HostError(
            f"expected exactly one launch, mock peer observed {launches}; "
            f"receipt={receipt} exit={result.returncode} stderr={result.stderr!r}"
        )

    # --- Artifact digest + independent verdict (separate from receipt) -----
    artifact_path = worker / ARTIFACT_NAME
    digest = artifact_digest(artifact_path)
    verdict = independent_verdict(artifact_path, EXPECTED_TEXT)

    # --- Contextist: evidence reference, observation, read-back ------------
    evidence_id = "attempt-001-evidence"
    evidence_source = f"factorist:{ATTEMPT_ID}/artifact/sha256:{digest}"
    head = client.commit(
        head,
        "f05-evidence",
        {"type": "register_evidence", "id": evidence_id, "source": evidence_source},
    )
    head = client.commit(
        head,
        "f05-observation",
        {
            "type": "record_observation",
            "id": "attempt-001-result",
            "text": f"Delegist receipt status={receipt.get('status')} "
            f"exit={result.returncode}; launches={launches}; "
            f"artifact sha256={digest}; independent verdict={verdict['verdict']}.",
            "category": "progress",
            "evidence": evidence_id,
        },
    )
    head = client.commit(
        head,
        "f05-checkpoint",
        {
            "type": "save_checkpoint",
            "id": "handoff",
            "next_step": "F05 normal path recorded; proceed to F06.",
        },
    )
    evidence = client.call({"op": "read_evidence", "work": WORK, "id": evidence_id})
    read_back_source = evidence["evidence"]["?source"]
    if read_back_source != evidence_source:
        raise HostError(
            f"evidence read-back mismatch: {read_back_source!r} != {evidence_source!r}"
        )

    return {
        "work_id": WORK,
        "contextist": {
            "initial_head": initial_head,
            "final_head": head,
            "evidence_id": evidence_id,
            "evidence_source": evidence_source,
            "evidence_read_back": read_back_source,
        },
        "routing": {
            "snapshot_id": decision["snapshot_id"],
            "task_id": decision["task_id"],
            "catalog_revision": decision["catalog_revision"],
            "outcome": decision["outcome"]["kind"],
            "binding": decision["outcome"]["binding"],
        },
        "admission": admission,
        "attempt": {
            "attempt_id": ATTEMPT_ID,
            "task_alias": TASK_ALIAS,
            "contextist_revision": attempt["contextist_revision"],
        },
        "execution": {
            "status": receipt.get("status"),
            "exit_code": result.returncode,
            "receipt_id": receipt.get("id"),
            "stderr_empty": result.stderr == "",
        },
        "launches": launches,
        "artifact": {"name": ARTIFACT_NAME, "sha256": digest},
        "independent_verdict": verdict,
    }
