"""Protected oracle: independent verification of frozen attempt bytes (P08).

The verifier runs outside the worker identity in disposable sandbox
copies of the changed tree (fresh copy per check group, minimal
environment, process-group kill on timeout). It reconstructs the
clean base tree from the target repository at the attempt's base
commit and checks legacy behavior preservation, the proposed
--summary feature (including validate-before-printing), manifest
byte integrity, allowlisted change paths, and the base tree's own
unit tests. Results bind to the attempt's tree/patch digests and
the plan's criteria digest. True network/process isolation is a
deployment property (separately authorized trial); the sandbox
here bounds the environment and lifetime of checks.
"""

import hashlib
import json
import os
import shutil
import signal
import subprocess
import tempfile
from pathlib import Path

from .execution import _attempt_root_key, _tree_digest, tree_snapshot
from .store import ChangedPayload, PrerequisiteMissing, SelfReview, StoreError, authorize

ORACLE_VERSION = "p08-oracle-1"
CHECK_TIMEOUT = 120


def _run(tree, argv, timeout=CHECK_TIMEOUT):
    """Run one oracle check in its own process group; kill the group on timeout."""
    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(tree),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={"PATH": os.environ.get("PATH", "")},
            start_new_session=True,
        )
    except OSError as exc:
        return "error", None, "", str(exc)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        return "ran", proc.returncode, stdout, stderr
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        proc.communicate()
        return "timeout", None, "", ""


def _expected_summary_lines(manifest_path):
    data = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    return [
        f"{c['name']} {c['object_format']} {c['commit'][:12]}"
        for c in data["components"]
    ]


class VerificationService:
    def __init__(self, store, target_root, workspaces_root):
        self.store = store
        self.target_root = Path(target_root).resolve()
        self.workspaces_root = Path(workspaces_root).resolve()

    def _attempt_worker(self, attempt):
        root = self.workspaces_root / _attempt_root_key(
            attempt["plan_id"], attempt["work_id"], attempt["admission_id"]
        )
        if not root.is_dir():
            legacy_key = _attempt_root_key(attempt["plan_id"], attempt["work_id"])
            legacy = self.workspaces_root / legacy_key
            # legacy key without admission suffix differs; only used
            # when the admission-keyed root is absent.
            if legacy.is_dir():
                return legacy / "worker"
        return root / "worker"

    def _base_tree(self, base_commit, dest):
        archive = subprocess.run(
            ["git", "-C", str(self.target_root), "archive", base_commit],
            capture_output=True,
        )
        if archive.returncode != 0:
            return None
        dest.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(
            ["tar", "-x", "-C", str(dest)], input=archive.stdout, capture_output=True
        )
        return dest if result.returncode == 0 else None

    def verify_attempt(self, actor, command_id, attempt_id, now, reason=None):
        attempt = self.store.get_attempt(actor, attempt_id, now)
        if attempt["launched_by"] == actor.principal_id:
            raise self.store._deny(
                actor, command_id, now,
                SelfReview("the launcher cannot verify their own attempt"),
            )
        try:
            authorize(actor, "verify_attempt", attempt["product_id"], now)
        except StoreError as exc:
            raise self.store._deny(actor, command_id, now, exc) from exc
        prior = self.store.find_command_outcome(actor, command_id)
        if prior is not None:
            stored = self.store.get_verification(
                actor, f"verification-{prior['outcome_sequence']}", now
            )
            if stored["attempt_id"] != attempt_id:
                raise self.store._deny(
                    actor, command_id, now,
                    ChangedPayload(
                        f"command {command_id} already used with a changed payload"
                    ),
                )
            return {**stored, "replayed": True}
        if not attempt.get("tree_digest_after"):
            raise self.store._deny(
                actor, command_id, now,
                PrerequisiteMissing(
                    "attempt has no classified artifact to verify",
                    missing="classified_attempt",
                ),
            )
        plan = self.store.get_plan(actor, attempt["plan_id"], now)
        worker = self._attempt_worker(attempt)
        checks = []

        def record(check_id, status, detail=""):
            checks.append({"id": check_id, "status": status, "detail": detail})

        if not worker.is_dir():
            record("tree_available", "inconclusive", "worker tree missing")
            return self._record(actor, command_id, attempt, plan, checks, now, reason)
        record("tree_available", "passed")

        with tempfile.TemporaryDirectory(prefix="oracle-") as oracle_tmp:
            oracle_root = Path(oracle_tmp)
            base_tree = self._base_tree(
                attempt.get("base_commit") or "", oracle_root / "base"
            )
            if base_tree is None:
                record("base_reconstruction", "inconclusive", "base archive unavailable")
                return self._record(actor, command_id, attempt, plan, checks, now, reason)
            record("base_reconstruction", "passed")

            def fresh_sandbox(name):
                dest = oracle_root / name
                try:
                    shutil.copytree(worker, dest)
                except (OSError, shutil.Error):
                    return None
                return dest

            # Intake binding from the first pristine copy.
            intake = fresh_sandbox("intake")
            if intake is None:
                record("tree_digest_match", "inconclusive", "worker copy failed")
                return self._record(actor, command_id, attempt, plan, checks, now, reason)
            intake_snapshot = tree_snapshot(intake)
            intake_tree_digest = _tree_digest(intake_snapshot)
            if intake_tree_digest != attempt.get("tree_digest_after"):
                record("tree_digest_match", "failed", "changed tree differs from attempt intake")
            else:
                record("tree_digest_match", "passed")
            base_snapshot = tree_snapshot(base_tree)

            # Legacy behavior preserved exactly (base vs changed).
            legacy_sandbox = fresh_sandbox("legacy")
            if legacy_sandbox is None:
                for check_id in ("legacy_no_args", "legacy_explicit_path", "legacy_invalid_input"):
                    record(check_id, "inconclusive", "sandbox copy failed")
            else:
                for check_id, argv in (
                    ("legacy_no_args", ["python3", "scripts/validate_manifest.py"]),
                    (
                        "legacy_explicit_path",
                        ["python3", "scripts/validate_manifest.py", "workspace/manifest.json"],
                    ),
                ):
                    base_run = _run(base_tree, argv)
                    changed_run = _run(legacy_sandbox, argv)
                    if "ran" not in (base_run[0], changed_run[0]):
                        record(check_id, "inconclusive", "validator unavailable or timed out")
                    elif (
                        base_run[1] == 0
                        and changed_run[1] == base_run[1]
                        and changed_run[2] == base_run[2]
                        and changed_run[3] == base_run[3]
                    ):
                        record(check_id, "passed")
                    else:
                        record(
                            check_id,
                            "failed",
                            f"base exit/stdout/stderr differs (base={base_run[1]} changed={changed_run[1]})",
                        )
                status, code, stdout, stderr = _run(
                    legacy_sandbox,
                    ["python3", "scripts/validate_manifest.py", "does-not-exist.json"],
                )
                if status == "ran" and code == 1 and stderr.strip() and "manifest valid" not in stdout.lower():
                    record("legacy_invalid_input", "passed")
                elif status == "ran":
                    record("legacy_invalid_input", "failed", f"exit={code}")
                else:
                    record("legacy_invalid_input", "inconclusive", status)

            # Proposed --summary behavior in its own fresh sandbox.
            summary_sandbox = fresh_sandbox("summary")
            if summary_sandbox is None:
                for check_id in (
                    "summary_format", "summary_colliding_prefixes",
                    "summary_validates_before_printing", "abbreviated_storage_rejected",
                    "base_summary_absent",
                ):
                    record(check_id, "inconclusive", "sandbox copy failed")
            else:
                status, code, stdout, _stderr = _run(
                    summary_sandbox,
                    ["python3", "scripts/validate_manifest.py", "--summary", "workspace/manifest.json"],
                )
                try:
                    expected_lines = _expected_summary_lines(
                        summary_sandbox / "workspace" / "manifest.json"
                    )
                except (OSError, ValueError, KeyError, TypeError):
                    expected_lines = None
                if status != "ran":
                    record("summary_format", "inconclusive", status)
                elif expected_lines is not None and code == 0 and stdout == "\n".join(expected_lines) + "\n":
                    record("summary_format", "passed")
                else:
                    record("summary_format", "failed", f"exit={code} output={stdout[:120]!r}")

                # Whole input is validated before anything prints.
                try:
                    bad = json.loads(
                        (summary_sandbox / "workspace" / "manifest.json").read_text(encoding="utf-8")
                    )
                    bad["components"][1]["commit"] = "ZZZ"
                    bad_path = oracle_root / "invalid-late-manifest.json"
                    bad_path.write_text(json.dumps(bad), encoding="utf-8")
                    status, code, stdout, _stderr = _run(
                        summary_sandbox,
                        ["python3", "scripts/validate_manifest.py", "--summary", str(bad_path)],
                    )
                    if status == "ran" and code != 0 and stdout == "":
                        record("summary_validates_before_printing", "passed")
                    elif status == "ran":
                        record(
                            "summary_validates_before_printing",
                            "failed",
                            f"exit={code} stdout={stdout[:80]!r}",
                        )
                    else:
                        record("summary_validates_before_printing", "inconclusive", status)
                except (OSError, ValueError, KeyError, IndexError, TypeError):
                    record("summary_validates_before_printing", "inconclusive", "manifest unreadable")

                try:
                    colliding = json.loads(
                        (summary_sandbox / "workspace" / "manifest.json").read_text(encoding="utf-8")
                    )
                    if len(colliding.get("components", [])) >= 2:
                        first = colliding["components"][0]["commit"]
                        second = colliding["components"][1]["commit"]
                        prefix = first[:12]
                        tail = second[12:] if len(second) > 12 else "0" * 28
                        if prefix + tail == first:
                            tail = tail[:-1] + ("1" if tail[-1] != "1" else "2")
                        colliding["components"][1]["commit"] = prefix + tail
                        collide_path = oracle_root / "colliding-manifest.json"
                        collide_path.write_text(json.dumps(colliding), encoding="utf-8")
                        status, code, stdout, _stderr = _run(
                            summary_sandbox,
                            ["python3", "scripts/validate_manifest.py", "--summary", str(collide_path)],
                        )
                        expected_colliding = _expected_summary_lines(collide_path)
                        if status == "ran" and code == 0 and stdout == "\n".join(expected_colliding) + "\n":
                            record("summary_colliding_prefixes", "passed")
                        elif status == "ran":
                            record("summary_colliding_prefixes", "failed", f"exit={code}")
                        else:
                            record("summary_colliding_prefixes", "inconclusive", status)
                    else:
                        record("summary_colliding_prefixes", "inconclusive", "manifest has <2 components")
                except (OSError, ValueError, KeyError, IndexError, TypeError):
                    record("summary_colliding_prefixes", "inconclusive", "manifest unreadable")

                try:
                    abbreviated = json.loads(
                        (summary_sandbox / "workspace" / "manifest.json").read_text(encoding="utf-8")
                    )
                    abbreviated["components"][0]["commit"] = abbreviated["components"][0]["commit"][:12]
                    abbrev_path = oracle_root / "abbreviated-manifest.json"
                    abbrev_path.write_text(json.dumps(abbreviated), encoding="utf-8")
                    status, code, stdout, _stderr = _run(
                        summary_sandbox,
                        ["python3", "scripts/validate_manifest.py", str(abbrev_path)],
                    )
                    if status == "ran" and code == 1:
                        record("abbreviated_storage_rejected", "passed")
                    elif status == "ran":
                        record("abbreviated_storage_rejected", "failed", f"exit={code}")
                    else:
                        record("abbreviated_storage_rejected", "inconclusive", status)
                except (OSError, ValueError, KeyError, IndexError, TypeError):
                    record("abbreviated_storage_rejected", "inconclusive", "manifest unreadable")

                # The original tree must fail the new summary example.
                status, code, _stdout, _stderr = _run(
                    base_tree,
                    ["python3", "scripts/validate_manifest.py", "--summary", "workspace/manifest.json"],
                )
                if status == "ran" and code != 0:
                    record("base_summary_absent", "passed")
                elif status == "ran":
                    record("base_summary_absent", "failed", "base already implements --summary")
                else:
                    record("base_summary_absent", "inconclusive", status)

            # Manifest bytes unchanged; changed paths within the allowlist.
            try:
                base_manifest = hashlib.sha256(
                    (base_tree / "workspace" / "manifest.json").read_bytes()
                ).hexdigest()
                changed_manifest = hashlib.sha256(
                    (intake / "workspace" / "manifest.json").read_bytes()
                ).hexdigest()
                if base_manifest == changed_manifest:
                    record("manifest_bytes_unchanged", "passed")
                else:
                    record("manifest_bytes_unchanged", "failed", "manifest bytes changed")
            except OSError:
                record("manifest_bytes_unchanged", "inconclusive", "manifest unreadable")
            allowed = attempt.get("allowed_paths") or []
            changed_paths = sorted(
                p
                for p in set(base_snapshot) | set(intake_snapshot)
                if p != ".git" and base_snapshot.get(p) != intake_snapshot.get(p)
            )
            unauthorized = [
                p
                for p in changed_paths
                if not any(
                    p == entry or (entry.endswith("/") and p.startswith(entry))
                    for entry in allowed
                )
            ]
            if unauthorized:
                record("changed_files_allowlist", "failed", f"unauthorized: {unauthorized}")
            else:
                record("changed_files_allowlist", "passed")

            # The base tree's own unit tests, restored over the sandbox copy.
            unit_sandbox = fresh_sandbox("unit")
            if unit_sandbox is None:
                record("unit_tests", "inconclusive", "sandbox copy failed")
            else:
                source_tests = base_tree / "tests" / "test_manifest.py"
                if source_tests.is_file():
                    shutil.copy2(source_tests, unit_sandbox / "tests" / "test_manifest.py")
                status, code, _stdout, _stderr = _run(
                    unit_sandbox,
                    ["python3", "-m", "unittest", "tests.test_manifest"],
                    timeout=180,
                )
                if status == "ran" and code == 0:
                    record("unit_tests", "passed")
                elif status == "ran":
                    record("unit_tests", "failed", f"exit={code}")
                else:
                    record("unit_tests", "inconclusive", status)

            return self._record(
                actor, command_id, attempt, plan, checks, now, reason,
                tree_digest=intake_tree_digest,
            )

    def _record(self, actor, command_id, attempt, plan, checks, now, reason, tree_digest=None):
        if not checks:
            result = "inconclusive"
        elif any(c["status"] == "failed" for c in checks):
            result = "failed"
        elif any(c["status"] == "inconclusive" for c in checks):
            result = "inconclusive"
        else:
            result = "passed"
        return self.store.record_verification(
            actor,
            command_id,
            {
                "attempt_id": attempt["attempt_id"],
                "tree_digest": tree_digest or attempt.get("tree_digest_after") or "",
                "patch_digest": attempt.get("patch_digest"),
                "criteria_digest": plan["criteria_digest"],
                "oracle_version": ORACLE_VERSION,
                "result": result,
                "checks": checks,
            },
            now,
            reason=reason,
        )
