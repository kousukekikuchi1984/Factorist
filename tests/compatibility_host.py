"""Contract-regression detection and compatibility registry rules (F11).

Pure, offline helpers shared by the compatibility runner
(``tests/run_compatibility.py``) and its unit tests. The detector
flags three classes of deliberate contract regression:

- missing required fields in a component document,
- unknown state values (outcome kinds, receipt statuses),
- missing required capabilities (CLI surface markers).

The registry (``workspace/compatibility.json``) records configurations
without promoting them: the baseline entry is the recommended
configuration, and it changes only when a maintainer updates it with
evidence. Evaluating a candidate configuration never mutates the
registry, so a failing candidate leaves the baseline intact.
"""

import copy
import json
import re
from pathlib import Path

HEX = re.compile(r"\A[0-9a-f]+\Z")
ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]*\Z")
LENGTHS = {"sha1": 40, "sha256": 64}
ALLOWED_CATEGORIES = {"baseline", "coordinated", "single-component", "older-version"}
ALLOWED_EXPECTED = {"compatible", "incompatible"}
CONFIG_FIELDS = {
    "id",
    "categories",
    "expected",
    "tested",
    "probe_scope",
    "components",
    "evidence",
    "reason",
}


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _finding(component, code, detail):
    return {"component": component, "code": code, "detail": detail}


def get_path(document, dotted):
    """Return (present, value) for a dotted path through nested objects."""
    current = document
    for part in dotted.split("."):
        if not isinstance(current, dict) or part not in current:
            return False, None
        current = current[part]
    return True, current


def missing_field_findings(document, required, component):
    findings = []
    for field in required:
        present, _value = get_path(document, field)
        if not present:
            findings.append(
                _finding(component, "missing_required_field", field)
            )
    return findings


def validate_allocist_decision(document, exit_code, expectations):
    exp = expectations["allocist_decision"]
    findings = []
    if not isinstance(document, dict):
        return [
            _finding(
                "Allocist",
                "probe_error",
                f"decision document is not a JSON object (exit {exit_code})",
            )
        ]
    findings.extend(missing_field_findings(document, exp["required_fields"], "Allocist"))
    present, outcome = get_path(document, "outcome")
    if present and not isinstance(outcome, dict):
        findings.append(
            _finding(
                "Allocist",
                "wrong_type",
                f"outcome must be an object, got {type(outcome).__name__}",
            )
        )
    elif present and isinstance(outcome, dict):
        kind = outcome.get("kind")
        if kind not in exp["outcome_kinds"]:
            findings.append(
                _finding(
                    "Allocist",
                    "unknown_state",
                    f"outcome.kind={kind!r} not in {exp['outcome_kinds']}",
                )
            )
        elif kind == "Selected":
            binding = outcome.get("binding", {})
            if not isinstance(binding, dict):
                findings.append(
                    _finding(
                        "Allocist",
                        "wrong_type",
                        f"outcome.binding must be an object, got {type(binding).__name__}",
                    )
                )
                binding_findings = []
            else:
                binding_findings = missing_field_findings(
                    binding,
                    exp["selected_binding_required"],
                    "Allocist",
                )
            for finding in binding_findings:
                finding["detail"] = f"outcome.binding.{finding['detail']}"
            findings.extend(binding_findings)
    if exit_code != exp["valid_exit_code"]:
        findings.append(
            _finding(
                "Allocist",
                "exit_code_mismatch",
                f"valid fixture exit {exit_code} != {exp['valid_exit_code']}",
            )
        )
    return findings


def validate_delegist_receipt(receipt, exit_code, expectations):
    exp = expectations["delegist_receipt"]
    findings = []
    if not isinstance(receipt, dict) or not receipt:
        return [
            _finding("Delegist", "probe_error", "receipt is missing or not an object")
        ]
    findings.extend(missing_field_findings(receipt, exp["required_fields"], "Delegist"))
    status = receipt.get("status")
    if status is not None and status not in exp["statuses"]:
        findings.append(
            _finding(
                "Delegist",
                "unknown_state",
                f"status={status!r} not in {exp['statuses']}",
            )
        )
    elif status in exp["exit_codes"] and exit_code is not None:
        expected = exp["exit_codes"][status]
        if exit_code != expected:
            findings.append(
                _finding(
                    "Delegist",
                    "exit_code_mismatch",
                    f"status {status} with exit {exit_code} != {expected}",
                )
            )
    return findings


def validate_delegist_capabilities(help_text, expectations):
    markers = expectations["delegist_capabilities"]["required_markers"]
    findings = []
    for capability, marker in markers.items():
        if marker not in (help_text or ""):
            findings.append(
                _finding(
                    "Delegist",
                    "missing_capability",
                    f"{capability}: marker {marker!r} absent from delegist --help",
                )
            )
    return findings


def validate_contextist_read(read_result, expectations):
    exp = expectations["contextist_read"]
    findings = []
    if not isinstance(read_result, dict):
        return [
            _finding("Contextist", "probe_error", "read result is not an object")
        ]
    findings.extend(missing_field_findings(read_result, exp["required_fields"], "Contextist"))
    present, head = get_path(read_result, "head")
    if present and not isinstance(head, dict):
        findings.append(
            _finding(
                "Contextist",
                "wrong_type",
                f"head must be an object, got {type(head).__name__}",
            )
        )
    elif present and isinstance(head, dict):
        for finding in missing_field_findings(head, exp["head_required"], "Contextist"):
            finding["detail"] = f"head.{finding['detail']}"
            findings.append(finding)
    present, mandatory = get_path(read_result, "mandatory")
    if present and not isinstance(mandatory, dict):
        findings.append(
            _finding(
                "Contextist",
                "wrong_type",
                f"mandatory must be an object, got {type(mandatory).__name__}",
            )
        )
    elif present and isinstance(mandatory, dict):
        for finding in missing_field_findings(
            mandatory, exp["mandatory_required"], "Contextist"
        ):
            finding["detail"] = f"mandatory.{finding['detail']}"
            findings.append(finding)
    return findings


def _valid_allocist_decision():
    return {
        "schema_version": "0.1",
        "algorithm_version": 1,
        "snapshot_id": "snap-1",
        "evaluated_at": "2026-01-01T00:00:00Z",
        "catalog_revision": "r1",
        "task_id": "task-1",
        "policy_revisions": [],
        "evaluations": [],
        "outcome": {
            "kind": "Selected",
            "binding": {
                "resource": "res-1",
                "agent": "agent1",
                "model": "demo/m",
                "selector": "demo/m",
                "provider": "demo",
                "account": "acct-1",
                "profile": "default",
            },
        },
    }


def deliberate_regression_findings(expectations):
    """Mutate valid documents; every mutation must be detected.

    Returns a mapping of mutation name to findings. The runner fails
    CI if any mutation produces no finding (a deliberate regression
    would go unnoticed).
    """
    mutations = {}

    decision = _valid_allocist_decision()
    del decision["outcome"]["binding"]["selector"]
    mutations["allocist_missing_binding_selector"] = validate_allocist_decision(
        decision, 0, expectations
    )

    decision = _valid_allocist_decision()
    decision["outcome"]["kind"] = "Chosen"
    mutations["allocist_unknown_outcome_kind"] = validate_allocist_decision(
        decision, 0, expectations
    )

    mutations["delegist_unknown_status"] = validate_delegist_receipt(
        {"status": "succeeded"}, 0, expectations
    )

    alpha2_help = (
        "delegist --version\n"
        "delegist doctor\n"
        "delegist run --agent codex|claude|opencode --task ID --cwd DIR --prompt-file FILE\n"
    )
    mutations["delegist_missing_models_capability"] = (
        validate_delegist_capabilities(alpha2_help, expectations)
    )

    read_result = {
        "head": {"revision": 1, "generation": 1},
        "mandatory": {
            "objectives": [],
            "constraints": [],
            "evidence": [],
            "questions": [],
        },
    }
    mutations["contextist_missing_checkpoint"] = validate_contextist_read(
        read_result, expectations
    )

    decision = _valid_allocist_decision()
    decision["outcome"] = "Selected"
    mutations["allocist_outcome_wrong_type"] = validate_allocist_decision(
        decision, 0, expectations
    )

    read_result = {
        "head": "not-an-object",
        "mandatory": {
            "objectives": [],
            "constraints": [],
            "evidence": [],
            "questions": [],
            "checkpoint": {"?nextStep": "probe"},
        },
    }
    mutations["contextist_head_wrong_type"] = validate_contextist_read(
        read_result, expectations
    )
    return mutations


def validate_registry(registry, manifest):
    """Return validation errors for a compatibility registry document."""
    errors = []
    if not isinstance(registry, dict):
        return ["registry must be a JSON object"]
    if registry.get("schema_version") != 1:
        errors.append("schema_version must be 1")
    baseline_id = registry.get("baseline_id")
    if not (isinstance(baseline_id, str) and baseline_id.strip()):
        errors.append("baseline_id must be a non-empty string")
    configurations = registry.get("configurations")
    if not isinstance(configurations, list) or not configurations:
        errors.append("configurations must be a non-empty list")
        return errors

    formats = {c["name"]: c["object_format"] for c in manifest["components"]}
    names = set(formats)
    ids = []
    baseline = None
    for index, row in enumerate(configurations):
        where = f"configurations[{index}]"
        if not isinstance(row, dict):
            errors.append(f"{where} must be an object")
            continue
        unknown = set(row) - CONFIG_FIELDS
        if unknown:
            errors.append(f"{where}: unknown fields: {sorted(unknown)}")
        row_id = row.get("id")
        if not (isinstance(row_id, str) and ID_RE.match(row_id or "")):
            errors.append(f"{where}: id must match [A-Za-z0-9][A-Za-z0-9._-]* (path-safe)")
            continue
        ids.append(row_id)
        where = f"configuration {row_id!r}"
        categories = row.get("categories")
        if (
            not isinstance(categories, list)
            or not categories
            or not set(categories) <= ALLOWED_CATEGORIES
        ):
            errors.append(f"{where}: categories must be a non-empty subset of {sorted(ALLOWED_CATEGORIES)}")
        if row.get("expected") not in ALLOWED_EXPECTED:
            errors.append(f"{where}: expected must be one of {sorted(ALLOWED_EXPECTED)}")
        if not isinstance(row.get("tested"), bool):
            errors.append(f"{where}: tested must be a boolean")
        elif row["tested"]:
            scope = row.get("probe_scope")
            if not (
                isinstance(scope, list)
                and scope
                and all(isinstance(item, str) and item.strip() for item in scope)
            ):
                errors.append(f"{where}: tested=true requires a non-empty probe_scope")
        components = row.get("components")
        if not isinstance(components, dict) or set(components) != names:
            errors.append(f"{where}: components must cover exactly {sorted(names)}")
            components = {}
        for name, entry in components.items():
            if not isinstance(entry, dict) or "commit" not in entry:
                errors.append(f"{where}: component {name!r} must carry a commit")
                continue
            commit = entry["commit"]
            expected_len = LENGTHS[formats[name]]
            if (
                not isinstance(commit, str)
                or not HEX.match(commit or "")
                or len(commit) != expected_len
            ):
                errors.append(
                    f"{where}: component {name!r} commit must be {expected_len} lowercase hex chars: {commit!r}"
                )
            for field in ("tag",):
                if field in entry and not (isinstance(entry[field], str) and entry[field].strip()):
                    errors.append(f"{where}: component {name!r} {field} must be a non-empty string")
            tag_object = entry.get("tag_object")
            if tag_object is not None and (
                not isinstance(tag_object, str)
                or not HEX.match(tag_object or "")
                or len(tag_object) != expected_len
            ):
                errors.append(f"{where}: component {name!r} tag_object must be {expected_len} lowercase hex chars")
        if row_id == baseline_id:
            baseline = row
            if row.get("tested") is not True:
                errors.append("baseline configuration must be tested=true")
            if row.get("expected") != "compatible":
                errors.append("baseline configuration must expect 'compatible'")
            evidence = row.get("evidence")
            if not (
                isinstance(evidence, list)
                and evidence
                and all(isinstance(item, str) and item.strip() for item in evidence)
            ):
                errors.append("baseline configuration requires non-empty evidence")
    if len(ids) != len(set(ids)):
        errors.append("duplicate configuration ids")
    if baseline is None:
        errors.append(f"baseline_id {baseline_id!r} does not name a configuration")
    return errors


def build_row_manifest(manifest, row):
    """Return a manifest copy pinned at one configuration's commits."""
    result = copy.deepcopy(manifest)
    for component in result["components"]:
        entry = row["components"][component["name"]]
        component["commit"] = entry["commit"]
    return result


def summarize(results):
    """Count results; untested rows are untested, never passing.

    A row declared ``tested: false`` counts as untested even if a stray
    ``result`` value is present.
    """
    counts = {"total": len(results), "compatible": 0, "incompatible": 0, "untested": 0}
    for row in results:
        result = row.get("result")
        if row.get("tested") is False or result not in ("compatible", "incompatible"):
            counts["untested"] += 1
        else:
            counts[result] += 1
    return counts


def expectation_met(row, result):
    """A configuration meets expectations only when actually probed so."""
    if row.get("tested") is False:
        return False
    if result not in ("compatible", "incompatible"):
        return False
    return row.get("expected") == result


def expectation_met_with_findings(row, result, findings):
    """Stricter expectation check used by the runner.

    An expected-incompatible row passes only on genuine contract
    findings: a probe that crashed (``probe_error``) must not satisfy
    an incompatibility expectation vacuously.
    """
    if not expectation_met(row, result):
        return False
    if row.get("expected") == "incompatible":
        if not findings:
            return False
        if any(finding.get("code") == "probe_error" for finding in findings):
            return False
    return True
