"""Protected oracle: independent verification of frozen attempt bytes (P08).

The verifier runs outside the worker identity, in a disposable
sandbox copy of the changed tree, with a minimal environment. It
reconstructs the clean base tree from the target repository at the
attempt's base commit and checks legacy behavior preservation, the
proposed --summary feature, manifest-byte integrity, allowlisted
change paths, and the target's own unit tests. Results are bound
to the attempt's tree/patch digests and the plan's criteria digest.
"""

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from .execution import _attempt_root_key, _tree_digest, tree_snapshot
from .store import PrerequisiteMissing

ORACLE_VERSION = "p08-oracle-1"
CHECK_TIMEOUT = 120


def _run(tree, argv, timeout=CHECK_TIMEOUT):
    """Run one oracle check; returns (status, exit_code, stdout, stderr)."""
    try:
        result = subprocess.run(
            argv,
            cwd=str(tree),
            capture_output=True,
            text=True,
            env={"PATH": os.environ.get("PATH", "")},
            timeout=timeout,
        )
        return "ran", result.returncode, result.stdout, result.stderr
    except subprocess.TimeoutExpired:
        return "timeout", None, "", ""
    except OSError as exc:
        return "error", None, "", str(exc)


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
        return self.workspaces_root / _attempt_root_key(
            attempt["plan_id"], attempt["work_id"], attempt["admission_id"]
        ) / "worker"

    def _base_tree(self, base_commit, dest):
        archive = subprocess.run(
            ["git", "-C", str(self.target_root), "archive", base_commit],
            capture_output=True,
        )
        if archive.returncode != 0:
            return None
        dest.mkdir(parents=True, exist_ok=True)
        subprocess.run(["tar", "-x", "-C", str(dest)], input=archive.stdout, check=True)
        return dest

    def verify_attempt(self, actor, command_id, attempt_id, now, reason=None):
        attempt = self.store.get_attempt(actor, attempt_id, now)
        prior = self.store.find_command_outcome(actor, command_id)
        if prior is not None:
            return {
                **self.store.get_verification(
                    actor, f"verification-{prior['outcome_sequence']}", now
                ),
                "replayed": True,
            }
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
            sandbox = Path(oracle_tmp) / "changed"
            shutil.copytree(worker, sandbox)
            base_tree = self._base_tree(
                attempt.get("base_commit") or "", Path(oracle_tmp) / "base"
            )
            if base_tree is None:
                record("base_reconstruction", "inconclusive", "base archive unavailable")
                return self._record(actor, command_id, attempt, plan, checks, now, reason)
            record("base_reconstruction", "passed")

            changed_snapshot = tree_snapshot(sandbox)
            tree_digest = _tree_digest(changed_snapshot)
            intake_tree_digest = tree_digest
            if tree_digest != attempt.get("tree_digest_after"):
                record("tree_digest_match", "failed", "changed tree differs from attempt intake")
            else:
                record("tree_digest_match", "passed")

            # Legacy behavior preserved exactly (base vs changed).
            for check_id, argv in (
                (
                    "legacy_no_args",
                    ["python3", "scripts/validate_manifest.py"],
                ),
                (
                    "legacy_explicit_path",
                    ["python3", "scripts/validate_manifest.py", "workspace/manifest.json"],
                ),
            ):
                base_run = _run(base_tree, argv)
                changed_run = _run(sandbox, argv)
                if "timeout" in (base_run[0], changed_run[0]) or "error" in (
                    base_run[0],
                    changed_run[0],
                ):
                    record(check_id, "inconclusive", "validator unavailable or timed out")
                elif base_run[1] == 0 and changed_run[1] == base_run[1] and changed_run[2] == base_run[2]:
                    record(check_id, "passed")
                else:
                    record(
                        check_id,
                        "failed",
                        f"base exit/stdout differs (base={base_run[1]} changed={changed_run[1]})",
                    )

            # Invalid input still fails loudly without a success summary.
            status, code, stdout, stderr = _run(
                sandbox,
                ["python3", "scripts/validate_manifest.py", "does-not-exist.json"],
            )
            if status == "ran" and code == 1 and "manifest valid" not in stdout.lower():
                record("legacy_invalid_input", "passed")
            elif status == "ran":
                record("legacy_invalid_input", "failed", f"exit={code}")
            else:
                record("legacy_invalid_input", "inconclusive", status)

            # Proposed --summary behavior.
            status, code, stdout, _stderr = _run(
                sandbox,
                ["python3", "scripts/validate_manifest.py", "--summary", "workspace/manifest.json"],
            )
            expected_lines = _expected_summary_lines(
                sandbox / "workspace" / "manifest.json"
            )
            if status != "ran":
                record("summary_format", "inconclusive", status)
            elif code == 0 and stdout == "\n".join(expected_lines) + "\n":
                record("summary_format", "passed")
            else:
                record("summary_format", "failed", f"exit={code} output={stdout[:120]!r}")

            # Colliding display prefixes remain distinct rows.
            colliding = json.loads(
                (sandbox / "workspace" / "manifest.json").read_text(encoding="utf-8")
            )
            if len(colliding.get("components", [])) >= 2:
                first = colliding["components"][0]["commit"]
                second = colliding["components"][1]["commit"]
                prefix = first[:12]
                tail = second[12:] if len(second) > 12 else "0" * 28
                if prefix + tail == first:
                    tail = tail[:-1] + ("1" if tail[-1] != "1" else "2")
                colliding["components"][1]["commit"] = prefix + tail
                collide_path = Path(oracle_tmp) / "colliding-manifest.json"
                collide_path.write_text(json.dumps(colliding), encoding="utf-8")
                status, code, stdout, _stderr = _run(
                    sandbox,
                    [
                        "python3",
                        "scripts/validate_manifest.py",
                        "--summary",
                        str(collide_path),
                    ],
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

            # Abbreviated storage is still rejected by the legacy path.
            abbreviated = json.loads(
                (sandbox / "workspace" / "manifest.json").read_text(encoding="utf-8")
            )
            abbreviated["components"][0]["commit"] = abbreviated["components"][0][
                "commit"
            ][:12]
            abbrev_path = Path(oracle_tmp) / "abbreviated-manifest.json"
            abbrev_path.write_text(json.dumps(abbreviated), encoding="utf-8")
            status, code, stdout, _stderr = _run(
                sandbox,
                ["python3", "scripts/validate_manifest.py", str(abbrev_path)],
            )
            if status == "ran" and code == 1:
                record("abbreviated_storage_rejected", "passed")
            elif status == "ran":
                record("abbreviated_storage_rejected", "failed", f"exit={code}")
            else:
                record("abbreviated_storage_rejected", "inconclusive", status)

            # Manifest bytes unchanged by the change.
            base_manifest = hashlib.sha256(
                (base_tree / "workspace" / "manifest.json").read_bytes()
            ).hexdigest()
            changed_manifest = hashlib.sha256(
                (sandbox / "workspace" / "manifest.json").read_bytes()
            ).hexdigest()
            if base_manifest == changed_manifest:
                record("manifest_bytes_unchanged", "passed")
            else:
                record("manifest_bytes_unchanged", "failed", "manifest bytes changed")

            # Changed paths stay within the attempt's allowlist.
            allowed = attempt.get("allowed_paths") or []
            unauthorized = [
                p
                for p in attempt.get("patch_paths") or []
                if not any(
                    p == entry or (entry.endswith("/") and p.startswith(entry))
                    for entry in allowed
                )
            ]
            if unauthorized:
                record(
                    "changed_files_allowlist",
                    "failed",
                    f"unauthorized: {unauthorized}",
                )
            else:
                record("changed_files_allowlist", "passed")

            # The target's own manifest unit tests.
            status, code, stdout, stderr = _run(
                sandbox,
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
        if any(c["status"] == "failed" for c in checks):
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
