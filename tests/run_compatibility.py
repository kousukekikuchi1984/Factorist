#!/usr/bin/env python3
"""Compatibility and contract-regression runner (F11).

For every configuration in ``workspace/compatibility.json`` this
runner fetches the row's exact component commits into an isolated
workspace, builds the real binaries, and runs contract probes:

- Delegist: ``--help`` capability markers (``models`` CLI and
  ``run --model`` selection). When the required capabilities are
  present, one real mock-ACP launch validates the receipt shape,
  status vocabulary, and exit-code mapping. When they are missing
  (Delegist v0.1.0-alpha.2), no launch is attempted.
- Allocist: the selected fixture must yield a decision with all
  required fields and a known outcome kind; invalid input must exit 2.
- Contextist: initialize/commit/read must return the mandatory
  sections the handoff relies on.

Before probing real binaries, deliberate-regression mutations are run
through the detector; if any mutation goes undetected the runner
fails. Results are recorded per configuration with full component
commits, contract-file digests, the fixture digest, the Factorist
verifier commit, environment, probe scope, and outcome. Rows that
were not probed are reported untested and never counted as passing.
The registry and manifest are never modified, so a failing candidate
configuration leaves the baseline intact.

Usage:
  python3 tests/run_compatibility.py [--output PATH] [--keep]
  python3 tests/run_compatibility.py --override Delegist=<full-commit>
"""

import argparse
import hashlib
import json
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "scripts"))

import compatibility_host as compat  # noqa: E402
import integration_host as host  # noqa: E402
from run_integration_blocked import route  # noqa: E402
from run_integration_clis import BINARIES, build_env, run  # noqa: E402

HEX = re.compile(r"\A[0-9a-f]+\Z")
LENGTHS = {"sha1": 40, "sha256": 64}
FIXTURE = ROOT / "tests/fixtures/allocist-selected.input.json"
EXPECTATIONS_PATH = ROOT / "tests/fixtures/contract-expectations.json"


def digest_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def environment_record():
    def git(args):
        try:
            out = subprocess.run(
                ["git", *args], cwd=ROOT, capture_output=True, text=True, timeout=10
            )
            return out.stdout.strip() if out.returncode == 0 else "unknown"
        except (OSError, subprocess.TimeoutExpired):
            return "unknown"

    rustc = "unavailable"
    rustc_bin = shutil.which("rustc")
    if rustc_bin:
        try:
            out = subprocess.run(
                [rustc_bin, "--version"], capture_output=True, text=True, timeout=10
            )
            rustc = out.stdout.strip().splitlines()[0] if out.stdout.strip() else "unavailable"
        except (OSError, subprocess.TimeoutExpired):
            rustc = "unavailable"
    status = git(["status", "--porcelain"])
    return {
        "factorist_commit": git(["rev-parse", "HEAD"]),
        "factorist_tree_dirty": bool(status and status != "unknown"),
        "python": platform.python_version(),
        "rustc": rustc,
        "platform": f"{platform.system()} {platform.machine()}",
    }


def adhoc_rows(manifest, overrides):
    """Build ad-hoc configurations from --override Component=commit."""
    if not overrides:
        return []
    formats = {c["name"]: c["object_format"] for c in manifest["components"]}
    by_name = {c["name"]: c["commit"] for c in manifest["components"]}
    for override in overrides:
        name, sep, commit = override.partition("=")
        if not sep or name not in by_name:
            raise ValueError(f"override must be Component=<commit>: {override!r}")
        if not HEX.match(commit) or len(commit) != LENGTHS[formats[name]]:
            raise ValueError(
                f"override commit for {name} must be {LENGTHS[formats[name]]} "
                f"lowercase hex chars: {commit!r}"
            )
        by_name[name] = commit
    categories = ["single-component"] if len(overrides) == 1 else ["coordinated"]
    return [
        {
            "id": "adhoc-1",
            "categories": categories,
            "expected": "compatible",
            "tested": True,
            "probe_scope": [
                "delegist.help_capabilities",
                "delegist.receipt_launch",
                "allocist.decision_fixture",
                "allocist.invalid_input_exit",
                "contextist.initialize_read",
            ],
            "components": {
                name: {"commit": commit} for name, commit in by_name.items()
            },
            "evidence": [],
        }
    ]


class RowBuilder:
    def __init__(self, tmp, manifest, expectations, fixture_data):
        self.tmp = tmp
        self.manifest = manifest
        self.expectations = expectations
        self.fixture_data = fixture_data
        self.cache = {}

    def build(self, component, commit, source_dir):
        key = (component, commit)
        if key in self.cache:
            return self.cache[key]
        target = self.tmp / "build-cache" / f"{component}-{commit[:12]}"
        run(
            ["cargo", "build", "--release", "--locked"],
            cwd=source_dir,
            env=build_env(target),
            label=f"cargo build {component}@{commit[:12]}",
        )
        binary = target / "release" / BINARIES[component]
        assert binary.is_file(), f"missing built binary {binary}"
        self.cache[key] = binary
        return binary

    def fetch_row(self, row):
        row_manifest = compat.build_row_manifest(self.manifest, row)
        manifest_path = self.tmp / f"manifest-{row['id']}.json"
        manifest_path.write_text(
            json.dumps(row_manifest, indent=2) + "\n", encoding="utf-8"
        )
        workspace = self.tmp / f"ws-{row['id']}"
        run(
            [
                sys.executable,
                str(ROOT / "scripts/fetch_workspace.py"),
                str(workspace),
                "--manifest",
                str(manifest_path),
            ],
            label=f"fetch workspace for {row['id']}",
        )
        return workspace

    def contract_digests(self, workspace, row):
        digests = {}
        by_name = {c["name"]: c for c in self.manifest["components"]}
        for name in row["components"]:
            entries = {}
            for location in by_name[name]["contract_locations"]:
                path = workspace / "sources" / name / location
                entries[location] = digest_file(path) if path.is_file() else "MISSING"
            digests[name] = entries
        return digests

    def probe_delegist(self, binary, allocist_binary, row):
        findings = []
        scope = []
        result = subprocess.run(
            [str(binary), "--help"], capture_output=True, text=True
        )
        capability_findings = compat.validate_delegist_capabilities(
            result.stdout + result.stderr, self.expectations
        )
        findings.extend(capability_findings)
        scope.append("delegist.help_capabilities")
        actual_launches = 0
        if capability_findings:
            scope.append(
                "delegist.receipt_launch: skipped (required capability missing)"
            )
            return findings, scope, actual_launches
        _stage, _detail, _decision, admission = route(
            allocist_binary, self.fixture_data
        )
        if admission is None:
            findings.append(
                {
                    "component": "Delegist",
                    "code": "probe_error",
                    "detail": "Allocist admission unavailable for receipt probe",
                }
            )
            return findings, scope, actual_launches
        host.reserve(admission)
        case = self.tmp / "cases" / row["id"]
        host.write_intent(case, admission)
        launched = host.launch_once(binary, case, admission)
        inspection = host.inspect_case(case)
        actual_launches = inspection["launches"]
        findings.extend(
            compat.validate_delegist_receipt(
                launched["receipt"], launched["exit_code"], self.expectations
            )
        )
        if actual_launches != 1:
            findings.append(
                {
                    "component": "Delegist",
                    "code": "probe_error",
                    "detail": f"expected exactly 1 actual launch, observed {actual_launches}",
                }
            )
        scope.append(f"delegist.receipt_launch (actual_launches={actual_launches})")
        return findings, scope, actual_launches

    def probe_allocist(self, binary):
        findings = []
        scope = []
        fixture_bytes = FIXTURE.read_bytes()
        code, decision = host.run_allocist_raw(binary, fixture_bytes)
        findings.extend(
            compat.validate_allocist_decision(decision, code, self.expectations)
        )
        scope.append("allocist.decision_fixture")
        code, _doc = host.run_allocist_raw(binary, b"{}")
        expected = self.expectations["allocist_decision"]["invalid_input_exit_code"]
        if code != expected:
            findings.append(
                {
                    "component": "Allocist",
                    "code": "exit_code_mismatch",
                    "detail": f"invalid input exit {code} != {expected}",
                }
            )
        scope.append("allocist.invalid_input_exit")
        return findings, scope

    def probe_contextist(self, binary, row):
        findings = []
        scope = []
        policy_path = self.tmp / f"contextist-policy-{row['id']}.json"
        policy_path.write_text(
            json.dumps(
                {
                    "principal": host.PRINCIPAL,
                    "work": {
                        host.WORK: ["read", "initialize", "plan", "update"]
                    },
                }
            ),
            encoding="utf-8",
        )
        client = host.ContextistClient(
            binary, self.tmp / f"context-{row['id']}.sqlite", policy_path
        )
        head = client.call(
            {
                "op": "initialize",
                "work": host.WORK,
                "title": "F11 compatibility probe",
                "command_id": f"{row['id']}-init",
            }
        )["head"]
        client.commit_for(
            host.WORK,
            head,
            f"{row['id']}-objective",
            {
                "type": "register_objective",
                "id": "goal",
                "text": "F11 compatibility probe objective.",
            },
        )
        read_result = client.call({"op": "read", "work": host.WORK})
        findings.extend(
            compat.validate_contextist_read(read_result, self.expectations)
        )
        scope.append("contextist.initialize_read")
        return findings, scope

    def evaluate(self, row):
        record = {
            "id": row["id"],
            "categories": row["categories"],
            "expected": row["expected"],
            "components": row["components"],
            "evidence": row.get("evidence", []),
        }
        if not row.get("tested"):
            record.update(
                {"tested": False, "result": "untested", "scope": [], "findings": []}
            )
            print(f"UNTESTED {row['id']}: not probed (never counted as passing)")
            return record
        workspace = self.fetch_row(row)
        binaries = {}
        for name, entry in row["components"].items():
            binaries[name] = self.build(
                name, entry["commit"], workspace / "sources" / name
            )
        record["contract_digests"] = self.contract_digests(workspace, row)
        findings = []
        scope = []
        d_findings, d_scope, actual_launches = self.probe_delegist(
            binaries["Delegist"], binaries["Allocist"], row
        )
        findings.extend(d_findings)
        scope.extend(d_scope)
        a_findings, a_scope = self.probe_allocist(binaries["Allocist"])
        findings.extend(a_findings)
        scope.extend(a_scope)
        c_findings, c_scope = self.probe_contextist(binaries["Contextist"], row)
        findings.extend(c_findings)
        scope.extend(c_scope)
        result = "compatible" if not findings else "incompatible"
        record.update(
            {
                "tested": True,
                "result": result,
                "scope": scope,
                "findings": findings,
                "actual_launches": {"Delegist": actual_launches},
            }
        )
        met = compat.expectation_met(row, result)
        codes = ", ".join(sorted({f["code"] for f in findings})) or "none"
        print(
            f"{'PASS' if met else 'FAIL'} {row['id']}: result={result} "
            f"expected={row['expected']} findings=[{codes}]"
        )
        return record


def main(argv):
    parser = argparse.ArgumentParser(description="F11 compatibility runner")
    parser.add_argument("--output", default=None, help="write results JSON here")
    parser.add_argument("--keep", action="store_true", help="keep temp artifacts")
    parser.add_argument(
        "--override",
        action="append",
        default=[],
        help="ad-hoc row: Component=<full-commit> (repeatable)",
    )
    args = parser.parse_args(argv)

    tmp = Path(tempfile.mkdtemp(prefix="factorist-f11-"))
    exit_code = 0
    try:
        manifest = compat.load_json(ROOT / "workspace/manifest.json")
        registry = compat.load_json(ROOT / "workspace/compatibility.json")
        expectations = compat.load_json(EXPECTATIONS_PATH)
        errors = compat.validate_registry(registry, manifest)
        if errors:
            print("FAIL compatibility registry invalid:")
            for error in errors:
                print(f"  - {error}")
            return 1

        mutations = compat.deliberate_regression_findings(expectations)
        undetected = [name for name, found in mutations.items() if not found]
        self_check = {
            "mutations": {name: len(found) for name, found in mutations.items()},
            "undetected": undetected,
        }
        if undetected:
            print(f"FAIL deliberate regressions undetected: {undetected}")
            exit_code = 1
        else:
            print(
                "PASS deliberate-regression self-check: "
                f"{len(mutations)} mutations detected"
            )

        fixture_data = json.loads(FIXTURE.read_text(encoding="utf-8"))
        builder = RowBuilder(tmp, manifest, expectations, fixture_data)
        rows = list(registry["configurations"])
        try:
            rows.extend(adhoc_rows(manifest, args.override))
        except ValueError as exc:
            print(f"FAIL {exc}")
            return 1

        results = []
        for row in rows:
            record = builder.evaluate(row)
            record["fixture_digest"] = digest_file(FIXTURE)
            record["expectations_digest"] = digest_file(EXPECTATIONS_PATH)
            results.append(record)
            if row.get("tested") and not compat.expectation_met(
                row, record["result"]
            ):
                exit_code = 1

        summary = compat.summarize(results)
        document = {
            "schema_version": 1,
            "environment": environment_record(),
            "deliberate_regression_self_check": self_check,
            "configurations": results,
            "summary": summary,
        }
        out_path = Path(args.output) if args.output else tmp / "compatibility-results.json"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
        print(
            f"SUMMARY total={summary['total']} compatible={summary['compatible']} "
            f"incompatible={summary['incompatible']} untested={summary['untested']}"
        )
        print(f"results written to {out_path}")
        if exit_code == 0:
            print("PASS: all F11 compatibility expectations met")
        return exit_code
    finally:
        if args.keep:
            print(f"artifacts kept under {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
