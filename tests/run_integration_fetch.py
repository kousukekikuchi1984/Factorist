#!/usr/bin/env python3
"""Integration check for scripts/fetch_workspace.py (requires network).

Fetches all three pinned components into workspace A, makes uncommitted
changes there (a modified tracked file and a new untracked file), then
fetches a fresh workspace B and verifies that A's uncommitted changes
never appear in B and that every HEAD/object format matches the manifest.

Usage: python3 tests/run_integration_fetch.py [--keep]
"""

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "workspace" / "manifest.json"


def run(args, cwd=None):
    result = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    if result.returncode != 0:
        raise AssertionError(
            f"{args} exited {result.returncode}:\n{result.stdout}\n{result.stderr}"
        )
    return result.stdout.strip()


def fetch(dest):
    run(
        [
            sys.executable,
            str(ROOT / "scripts" / "fetch_workspace.py"),
            str(dest),
            "--manifest",
            str(MANIFEST),
        ]
    )


def verify_workspace(label, dest, manifest):
    for component in manifest["components"]:
        target = Path(dest) / "sources" / component["name"]
        assert target.is_dir(), f"{label}: missing {target}"
        head = run(["git", "-C", str(target), "rev-parse", "HEAD"])
        assert head == component["commit"], (
            f"{label}: {component['name']} HEAD {head} != {component['commit']}"
        )
        fmt = run(["git", "-C", str(target), "rev-parse", "--show-object-format"])
        assert fmt == component["object_format"], (
            f"{label}: {component['name']} format {fmt} != {component['object_format']}"
        )
        status = run(["git", "-C", str(target), "status", "--porcelain"])
        assert status == "", f"{label}: {component['name']} is dirty:\n{status}"
        print(f"{label}: {component['name']} HEAD={head} format={fmt} clean")


def main(argv):
    keep = "--keep" in argv
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    tmp = Path(tempfile.mkdtemp(prefix="factorist-fetch-integration-"))
    try:
        ws_a = tmp / "ws-a"
        ws_b = tmp / "ws-b"
        fetch(ws_a)
        verify_workspace("A", ws_a, manifest)

        # Uncommitted changes in workspace A only.
        allocist_readme = ws_a / "sources" / "Allocist" / "README.md"
        original = allocist_readme.read_text(encoding="utf-8")
        allocist_readme.write_text(original + "\nDRIFT MARKER\n", encoding="utf-8")
        drift = ws_a / "sources" / "Delegist" / "DRIFT-UNCOMMITTED.txt"
        drift.write_text("uncommitted drift\n", encoding="utf-8")

        fetch(ws_b)
        verify_workspace("B", ws_b, manifest)
        assert not (ws_b / "sources" / "Delegist" / "DRIFT-UNCOMMITTED.txt").exists(), (
            "untracked file from workspace A appeared in workspace B"
        )
        b_readme = (ws_b / "sources" / "Allocist" / "README.md").read_text(encoding="utf-8")
        assert "DRIFT MARKER" not in b_readme, "modification from workspace A leaked into B"
        assert b_readme == original, "Allocist README in B differs from the pinned revision"
        print("PASS: uncommitted changes in A never appear in B")
    finally:
        if keep:
            print(f"workspaces kept under {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
