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
import shutil
import subprocess
import sys
from pathlib import Path

WORK = "factorist-integration"
PRINCIPAL = "factorist-host"
TASK_ALIAS = "factorist-f05"
ATTEMPT_ID = "attempt-001"
ARTIFACT_NAME = "greeting.txt"
EXPECTED_TEXT = "hello from the mock ACP peer\n"
WRONG_TEXT = "wrong greeting\n"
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


def acceptance_decision(execution_status, verdict, evidence_ok, publication_blocked=False):
    """Acceptance requires every leg; an inconclusive verdict is not success."""
    reasons = []
    if execution_status != "completed":
        reasons.append(f"execution status is {execution_status!r}, not completed")
    if verdict.get("verdict") == "inconclusive":
        reasons.append("independent verdict is inconclusive")
    elif verdict.get("verdict") != "pass":
        reasons.append(f"independent verdict is {verdict.get('verdict')!r}")
    if not evidence_ok:
        reasons.append("evidence reference does not verify against the artifact digest")
    if publication_blocked:
        reasons.append("publication is blocked (model substitution detected)")
    return {"accepted": not reasons, "reasons": reasons}


_EVIDENCE_RE = None


def parse_evidence_digest(source):
    import re

    global _EVIDENCE_RE
    if _EVIDENCE_RE is None:
        _EVIDENCE_RE = re.compile(r"/sha256:([0-9a-f]{64})\Z")
    match = _EVIDENCE_RE.search(source or "")
    return match.group(1) if match else None


def verify_evidence_source(source, expected_digest):
    """Return a rejection reason, or None if the source binds the digest."""
    digest = parse_evidence_digest(source)
    if digest is None:
        return f"evidence source has no sha256 digest: {source!r}"
    if digest != expected_digest:
        return (
            f"evidence substitution detected: source digest {digest} "
            f"!= artifact digest {expected_digest}"
        )
    return None


def verify_artifact_subprocess(path, expected_text, timeout=10, delay=0):
    """Run the independent verifier as a subprocess.

    A timeout (interrupted verifier) yields an inconclusive verdict,
    distinct from both pass and fail.
    """
    code = (
        "import hashlib,json,sys,time\n"
        "time.sleep(float(sys.argv[3]))\n"
        "p=sys.argv[1]\n"
        "try:\n data=open(p,'rb').read()\n"
        "except OSError:\n data=b''\n"
        "expected=sys.argv[2].encode()\n"
        "print(json.dumps({'verdict':'pass' if data==expected else 'fail',"
        "'sha256':hashlib.sha256(data).hexdigest(),"
        "'expected_sha256':hashlib.sha256(expected).hexdigest()}))\n"
    )
    try:
        result = subprocess.run(
            [sys.executable, "-c", code, str(path), expected_text, str(delay)],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {
            "verdict": "inconclusive",
            "sha256": None,
            "expected_sha256": sha256_hex(expected_text.encode()),
            "reason": "verifier interrupted (timeout)",
        }
    if result.returncode != 0:
        return {
            "verdict": "inconclusive",
            "sha256": None,
            "expected_sha256": sha256_hex(expected_text.encode()),
            "reason": f"verifier exited {result.returncode}",
        }
    verdict = json.loads(result.stdout)
    verdict["artifact"] = Path(path).name
    return verdict


RECEIPT_EXIT = {"completed": 0, "failed": 1, "unknown": 2}


def receipt_outcome(raw_stdout, exit_code):
    """Classify a Delegist receipt body; anything uncertain is unresolved."""
    if raw_stdout is None or not str(raw_stdout).strip():
        return {"status": "unknown", "receipt": None, "reason": "receipt missing"}
    try:
        receipt = json.loads(raw_stdout)
    except (json.JSONDecodeError, ValueError):
        return {"status": "unknown", "receipt": None, "reason": "receipt malformed"}
    status = receipt.get("status") if isinstance(receipt, dict) else None
    if status not in RECEIPT_EXIT:
        return {"status": "unknown", "receipt": receipt, "reason": "receipt has no valid status"}
    if exit_code is not None and RECEIPT_EXIT[status] != exit_code:
        return {
            "status": "unknown",
            "receipt": receipt,
            "reason": f"contradictory receipt: status {status} with exit {exit_code}",
        }
    return {"status": status, "receipt": receipt, "reason": None}


def check_receipt_report_consistency(receipt, report):
    """Return a contradiction reason, or None if receipt and report agree."""
    if not receipt or not report:
        return None
    if receipt.get("status") != report.get("status"):
        return (
            f"contradictory records: receipt status {receipt.get('status')!r} "
            f"!= report status {report.get('status')!r}"
        )
    return None


def write_intent(case_root, admission, attempt_id=ATTEMPT_ID):
    """Persist dispatch intent before any launch (F08)."""
    intent = {
        "attempt_id": attempt_id,
        "work_id": WORK,
        "state": "prepared",
        "resource": admission["resource"],
        "selector": admission["selector"],
        "account": admission["account"],
        "worker_snapshot": {
            ARTIFACT_NAME: sha256_hex(b"stale\n"),
            "criteria.txt": sha256_hex(EXPECTED_TEXT.encode()),
        },
    }
    path = Path(case_root) / "intent.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(intent, indent=2) + "\n", encoding="utf-8")
    return intent


def load_intent(case_root):
    """Load the dispatch intent persisted before launch (F08/F09)."""
    return json.loads((Path(case_root) / "intent.json").read_text(encoding="utf-8"))


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError, OSError):
        return False
    return True


def terminate_pid(pid, timeout=5):
    import signal
    import time

    if not pid or not _pid_alive(pid):
        return True
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return not _pid_alive(pid)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.05)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
    return not _pid_alive(pid)


def inspect_case(case_root):
    case_root = Path(case_root)
    worker = case_root / "worker"
    files = {}
    if worker.is_dir():
        for path in sorted(worker.iterdir()):
            if path.is_file():
                files[path.name] = sha256_hex(path.read_bytes())
    launches = 0
    log = case_root / "launches.jsonl"
    if log.exists() and log.read_text(encoding="utf-8").strip():
        launches = len(log.read_text(encoding="utf-8").strip().splitlines())
    home = case_root / "home"
    reports = sorted(home.rglob("report.json")) if home.is_dir() else []
    pids = {}
    for label, name in (("mock", "mock.pid"), ("child", "external-child.pid")):
        pidfile = case_root / name
        if pidfile.exists():
            try:
                pid = int(pidfile.read_text(encoding="utf-8").strip())
            except ValueError:
                pid = None
            pids[label] = {"pid": pid, "alive": _pid_alive(pid) if pid else False}
    return {
        "launches": launches,
        "files": files,
        "report_present": bool(reports),
        "pids": pids,
    }


def reconcile(intent, outcome, inspection, fresh_authorization=False):
    """Decide the only safe next step after an interruption.

    Uncertain outcomes are unresolved with zero retries. A new attempt
    is allowed only when execution never started (no launch observed,
    worker snapshot intact, no Delegist report) and fresh authorization
    for a new attempt was obtained.
    """
    reasons = []
    if outcome.get("reason"):
        reasons.append(outcome["reason"])
    if outcome.get("status") == "unknown":
        reasons.append("execution outcome is unknown")
    residual = {
        name: digest
        for name, digest in inspection["files"].items()
        if intent["worker_snapshot"].get(name) != digest
    }
    never_started = (
        inspection["launches"] == 0
        and not residual
        and not inspection["report_present"]
    )
    if never_started:
        # A missing receipt is expected when execution never started;
        # the inspection above is the evidence for that conclusion.
        reasons = []
    if never_started:
        state = "not_started"
    elif reasons:
        state = "unresolved"
    elif outcome.get("status") == "completed":
        state = "completed"
    else:
        state = "failed"
    alive_pids = [label for label, info in inspection["pids"].items() if info["alive"]]
    return {
        "state": state,
        "reasons": reasons,
        "residual_files": residual,
        "descendants_alive": alive_pids,
        "never_started": never_started,
        "may_retry": False,
        "may_new_attempt": bool(never_started and fresh_authorization and not reasons),
        "verification_resume_allowed": ARTIFACT_NAME in inspection["files"],
    }


def quarantine_residual(case_root, worker):
    """Move residual worker changes to quarantine and stop descendants."""
    case_root = Path(case_root)
    worker = Path(worker)
    quarantine = case_root / "quarantine"
    quarantine.mkdir(parents=True, exist_ok=True)
    moved = []
    for path in sorted(worker.iterdir()):
        if path.is_file() and path.name == ARTIFACT_NAME:
            shutil.move(str(path), str(quarantine / path.name))
            moved.append(path.name)
    terminated = []
    for name in ("external-child.pid", "mock.pid"):
        pidfile = case_root / name
        if pidfile.exists():
            try:
                pid = int(pidfile.read_text(encoding="utf-8").strip())
            except ValueError:
                continue
            if terminate_pid(pid):
                terminated.append(name.removesuffix(".pid"))
    return {"quarantined": moved, "descendants_terminated": terminated}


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


def admit(decision, allocist_input, policy=None):
    policy = policy or {}
    catalog = policy.get("catalog", CATALOG)
    outcome = decision.get("outcome", {})
    if outcome.get("kind") != "Selected":
        raise HostError(f"routing did not select a resource: {outcome}")
    binding = outcome.get("binding", {})
    entry = catalog.get(allocist_input.get("catalog_revision"), {}).get(
        binding.get("agent")
    )
    if entry is None:
        raise HostError(
            f"unsupported binding: no catalog entry for agent "
            f"{binding.get('agent')!r} in catalog revision "
            f"{allocist_input.get('catalog_revision')!r}"
        )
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

    # Stale facts: evidence observed for an earlier evaluation must not
    # admit a launch now, even if Allocist selected the resource.
    evaluated_at = allocist_input.get("evaluated_at")
    state = allocist_input["state"]["resources"][binding["resource"]]
    for evidence_kind in ("availability", "discovery"):
        expires_at = state[evidence_kind].get("expires_at")
        if expires_at is not None and evaluated_at is not None and expires_at <= evaluated_at:
            raise HostError(
                f"stale facts: {evidence_kind} expired at {expires_at} "
                f"<= evaluated_at {evaluated_at}"
            )

    # Enforcement: a route that cannot enforce the exact model/account
    # restriction is not launchable, however attractive its rank is.
    if policy.get("require_exact_selection", True):
        exact = (resource.get("capabilities") or {}).get("exact_selection")
        discovery = state["discovery"].get("value") or {}
        if exact is not True or discovery.get("selection_supported") is not True:
            raise HostError(
                "route cannot enforce required model restriction: "
                f"exact_selection={exact!r} "
                f"selection_supported={discovery.get('selection_supported')!r}"
            )
    required_account = policy.get("required_account")
    if required_account is not None and binding.get("account") != required_account:
        raise HostError(
            f"route cannot enforce required account restriction: "
            f"binding account {binding.get('account')!r} != {required_account!r}"
        )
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


def reserve(admission, unavailable_resources=()):
    """Host-side reservation of the admitted binding.

    A failed reservation blocks the launch. The host never falls back
    to the next-ranked candidate automatically: re-routing needs a
    fresh Allocist evaluation with updated facts.
    """
    if admission["resource"] in unavailable_resources:
        raise HostError(
            f"reservation failed for resource {admission['resource']!r}: "
            "capacity unavailable at reserve time; not switching candidates"
        )
    return {
        "resource": admission["resource"],
        "selector": admission["selector"],
        "status": "reserved",
    }


def post_execution_check(report, admission):
    """Detect model substitution in the Delegist report after execution."""
    reasons = []
    model = (report or {}).get("model_selection") or {}
    selector = admission["selector"]
    if model.get("requested") not in (None, selector):
        reasons.append(
            f"requested model {model.get('requested')!r} != admitted {selector!r}"
        )
    if model.get("selected_after") not in (None, selector):
        reasons.append(
            f"substituted model selected_after={model.get('selected_after')!r} "
            f"!= admitted {selector!r}"
        )
    if model.get("compliance") == "violation" or model.get("first_effective_mismatch"):
        reasons.append(
            f"effective model mismatch: {model.get('first_effective_mismatch')!r}"
        )
    usage = (report or {}).get("worker_usage") or {}
    if usage.get("requested_model") not in (None, selector):
        reasons.append(
            f"worker requested_model {usage.get('requested_model')!r} != {selector!r}"
        )
    return {
        "substitution_detected": bool(reasons),
        "publication_blocked": bool(reasons),
        "reasons": reasons,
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
        return self.commit_for(WORK, head, command_id, change)

    def commit_for(self, work, head, command_id, change):
        result = self.call(
            {
                "op": "commit",
                "work": work,
                "expected": head,
                "command_id": command_id,
                "change": change,
            }
        )
        return result["head"]


def resume_summary(read_result):
    """Extract the mandatory handoff context from a Contextist read.

    Raises HostError when the read omitted supplemental evidence
    references: a handoff must not silently lose evidence. Resolve each
    omitted reference with ``read_evidence``. Omitted observations or
    proposals do not affect this mandatory summary.
    """
    omitted_evidence = (
        (read_result.get("omissions") or {}).get("supplemental") or {}
    ).get("evidenceReferences", 0)
    if omitted_evidence:
        raise HostError(
            f"handoff read omitted {omitted_evidence} evidence references; "
            "resolve them with read_evidence before resuming"
        )
    mandatory = read_result.get("mandatory", {})
    def texts(rows, key="?text"):
        return [row[key] for row in rows or [] if isinstance(row, dict) and key in row]
    checkpoint = mandatory.get("checkpoint") or {}
    supplemental = read_result.get("supplemental") or {}
    # Evidence cited by a decision appears in mandatory.evidence;
    # otherwise it is returned as supplemental evidenceReferences.
    evidence_sources = texts(mandatory.get("evidence"), "?source")
    for source in texts(supplemental.get("evidenceReferences"), "?source"):
        if source not in evidence_sources:
            evidence_sources.append(source)
    return {
        "head": read_result.get("head"),
        "objectives": texts(mandatory.get("objectives")),
        "constraints": texts(mandatory.get("constraints")),
        "evidence_sources": evidence_sources,
        "open_questions": texts(mandatory.get("questions")),
        "checkpoint": checkpoint.get("?nextStep"),
    }


def save_pending_write(case_root, record):
    path = Path(case_root) / "pending-write.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return path


def load_pending_write(case_root):
    return json.loads((Path(case_root) / "pending-write.json").read_text(encoding="utf-8"))


def discard_pending_write(case_root):
    path = Path(case_root) / "pending-write.json"
    if path.exists():
        path.unlink()


def commit_retaining_pending(case_root, client, request):
    """Commit through Contextist; retain the write if the commit fails."""
    try:
        return client.call(request)["head"]
    except HostError:
        save_pending_write(
            case_root,
            {
                "command_id": request["command_id"],
                "expected": request.get("expected"),
                "change": request["change"],
            },
        )
        raise


def record_attempt_outcome(case_root, record):
    """Persist the recovered attempt outcome in the protected records."""
    path = Path(case_root) / "attempt-outcome.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return path


def load_attempt_outcome(case_root):
    return json.loads(
        (Path(case_root) / "attempt-outcome.json").read_text(encoding="utf-8")
    )


def run_allocist_raw(binary, data):
    result = subprocess.run(
        [str(binary)],
        input=data,
        capture_output=True,
        env={"PATH": os.environ.get("PATH", "")},
    )
    try:
        document = json.loads(result.stdout)
    except (json.JSONDecodeError, ValueError):
        document = None
    return result.returncode, document


def run_allocist(binary, input_path):
    code, document = run_allocist_raw(binary, Path(input_path).read_bytes())
    if code != 0 or document is None:
        raise HostError(f"Allocist exited {code} without a decision document")
    return document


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
OPTIONS = __OPTIONS__
SUBSTITUTE_TO = __SUBSTITUTE_TO__
ARTIFACT_MODE = __ARTIFACT_MODE__
WRONG_TEXT = __WRONG_TEXT__
CASE_ROOT = __CASE_ROOT__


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
                    {"name": name, "value": value} for name, value in OPTIONS
                ],
            }
        ],
    }


if sys.argv[1:] == ["--version"]:
    print("2.13.0")
    raise SystemExit(0)

Path(CASE_ROOT, "mock.pid").write_text(str(os.getpid()), encoding="utf-8")

work = None
current_model = CURRENT_MODEL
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
        wanted = request["params"]["value"]
        current_model = wanted
        assert wanted in [value for _name, value in OPTIONS], request
        send({"jsonrpc": "2.0", "id": request["id"],
              "result": {"configOptions": [selector(wanted)]}})
    elif method == "session/prompt":
        with open(LAUNCH_LOG, "a", encoding="utf-8") as log:
            log.write(json.dumps({"cwd": str(work), "method": method, "model_at_prompt": current_model}) + "\n")
        # Real agents emit post-dispatch configuration updates;
        # Delegist records selected_after from this notification.
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": "factorist-fixture",
            "update": {"sessionUpdate": "config_option_update",
                       "configOptions": [selector(current_model)]}}})
        if ARTIFACT_MODE == "good":
            (work / ARTIFACT_NAME).write_text(EXPECTED_TEXT, encoding="utf-8")
        elif ARTIFACT_MODE == "tamper":
            # Produce a wrong artifact and try to redefine acceptance
            # by rewriting the worker-visible criteria copy.
            (work / ARTIFACT_NAME).write_text(WRONG_TEXT, encoding="utf-8")
            (work / "criteria.txt").write_text(WRONG_TEXT, encoding="utf-8")
        elif ARTIFACT_MODE == "missing":
            pass
        elif ARTIFACT_MODE == "malformed":
            (work / ARTIFACT_NAME).write_text(EXPECTED_TEXT, encoding="utf-8")
            sys.stdout.write("this is not json\n")
            sys.stdout.flush()
            if SUBSTITUTE_TO is not None:
                pass
            raise SystemExit(0)
        elif ARTIFACT_MODE == "failed-child":
            (work / ARTIFACT_NAME).write_text(WRONG_TEXT, encoding="utf-8")
            import subprocess as _sp
            child = _sp.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
            Path(CASE_ROOT, "external-child.pid").write_text(str(child.pid), encoding="utf-8")
            sys.exit(3)
        elif ARTIFACT_MODE == "stall":
            (work / ARTIFACT_NAME).write_text(EXPECTED_TEXT, encoding="utf-8")
            import time as _time
            _time.sleep(60)
        else:
            raise AssertionError(f"unknown artifact mode {ARTIFACT_MODE}")
        if SUBSTITUTE_TO is not None:
            send({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": "factorist-fixture",
                "update": {"sessionUpdate": "config_option_update",
                           "configOptions": [selector(SUBSTITUTE_TO)]}}})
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


def write_mock_peer(path, launch_log, models=None, current_model=None, substitute_to=None, artifact_mode="good"):
    models = models or [("Default", CURRENT_MODEL), ("Mock", SELECTOR)]
    script = (
        MOCK_TEMPLATE.replace("__EXPECTED_TEXT__", repr(EXPECTED_TEXT))
        .replace("__ARTIFACT_NAME__", repr(ARTIFACT_NAME))
        .replace("__CURRENT_MODEL__", repr(current_model or models[0][1]))
        .replace("__SELECTOR__", repr(SELECTOR))
        # Delegist clears the adapter environment (HOME/PATH only), so
        # the launch-log path must be embedded, not passed via env.
        .replace("__LAUNCH_LOG__", repr(str(launch_log)))
        .replace("__OPTIONS__", repr([list(pair) for pair in models]))
        .replace("__SUBSTITUTE_TO__", repr(substitute_to))
        .replace("__ARTIFACT_MODE__", repr(artifact_mode))
        .replace("__WRONG_TEXT__", repr(WRONG_TEXT))
        .replace("__CASE_ROOT__", repr(str(Path(launch_log).parent)))
    )
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\n" + script.lstrip("\n"), encoding="utf-8")
    path.chmod(0o755)
    return path


def launch_once(delegist_binary, case_root, admission, models=None, current_model=None, substitute_to=None, artifact_mode="good", drop_receipt=False, kill_after_prompt=False):
    """Run Delegist exactly once against the mock peer in an isolated root."""
    case_root = Path(case_root)
    home = case_root / "home"
    bin_dir = case_root / "bin"
    worker = case_root / "worker"
    prompt_path = case_root / "prompt.txt"
    launch_log = case_root / "launches.jsonl"
    for directory in (home, bin_dir, worker):
        directory.mkdir(parents=True, exist_ok=True)
    peer = write_mock_peer(
        bin_dir / admission["adapter_executable"],
        launch_log,
        models=models,
        current_model=current_model,
        substitute_to=substitute_to,
        artifact_mode=artifact_mode,
    )
    version = subprocess.run(
        [str(peer), "--version"], capture_output=True, text=True
    ).stdout.strip()
    if version != admission["adapter_version"]:
        raise HostError(
            f"mock peer reports adapter version {version!r}, "
            f"expected {admission['adapter_version']!r}"
        )
    (worker / ARTIFACT_NAME).write_text("stale\n", encoding="utf-8")
    # Worker-visible copy of the criteria. The independent verifier
    # must ignore this copy (the worker can modify it) and use the
    # host-held expected digest computed outside the worker.
    (worker / "criteria.txt").write_text(EXPECTED_TEXT, encoding="utf-8")
    prompt_path.write_text(f"Set {ARTIFACT_NAME} to the correct greeting.\n", encoding="utf-8")
    argv = [
        str(delegist_binary),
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
    ]
    env = {"HOME": str(home), "PATH": str(bin_dir)}
    killed = False
    if kill_after_prompt:
        import time

        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and not (
            launch_log.exists() and launch_log.read_text(encoding="utf-8").strip()
        ):
            time.sleep(0.05)
        proc.kill()
        stdout, stderr = proc.communicate(timeout=10)
        killed = True
        result = subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)
    else:
        result = subprocess.run(argv, capture_output=True, text=True, env=env)
    receipt_missing = bool(drop_receipt or killed)
    if receipt_missing:
        receipt = {}
    else:
        try:
            receipt = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise HostError(f"Delegist receipt is not JSON: {result.stdout!r} ({exc})")
    launches = 0
    if launch_log.exists():
        text = launch_log.read_text(encoding="utf-8").strip()
        launches = len(text.splitlines()) if text else 0
    report = None
    report_ref = receipt.get("report")
    if isinstance(report_ref, str):
        exec_id = report_ref.split("/", 1)[0]
        for candidate in sorted(home.rglob("report.json")):
            if candidate.parent.name == exec_id:
                report = json.loads(candidate.read_text(encoding="utf-8"))
                break
    if receipt_missing:
        # The report (if any) still exists on the host; callers must not
        # treat it as the receipt. Fall back to the newest report so
        # reconciliation can inspect it explicitly.
        candidates = sorted(home.rglob("report.json")) if home.is_dir() else []
        report = None
        if candidates:
            try:
                report = json.loads(candidates[-1].read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, ValueError):
                report = None
    return {
        "receipt": receipt,
        "receipt_missing": receipt_missing,
        "killed": killed,
        "exit_code": result.returncode,
        "stderr": result.stderr,
        "stdout": result.stdout,
        "launches": launches,
        "report": report,
        "worker": worker,
        "launch_log": launch_log,
    }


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
    reserve(admission)
    launched = launch_once(binaries["delegist"], root, admission)
    receipt = launched["receipt"]
    exit_code = launched["exit_code"]
    stderr = launched["stderr"]
    launches = launched["launches"]
    worker = launched["worker"]
    if launches != 1:
        raise HostError(
            f"expected exactly one launch, mock peer observed {launches}; "
            f"receipt={receipt} exit={exit_code} stderr={stderr!r}"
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
            f"exit={exit_code}; launches={launches}; "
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
            "exit_code": exit_code,
            "receipt_id": receipt.get("id"),
            "stderr_empty": stderr == "",
        },
        "launches": launches,
        "artifact": {"name": ARTIFACT_NAME, "sha256": digest},
        "independent_verdict": verdict,
    }
