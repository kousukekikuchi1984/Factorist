#!/usr/bin/env python3
"""End-to-end offline integration runner for the three real CLIs (F05).

Fetches the pinned workspace (scripts/fetch_workspace.py), builds the
real Delegist/Allocist/Contextist binaries from the pinned revisions,
then runs the test host (tests/integration_host.py) against a mock ACP
peer. No live credentials, inference, or charges are involved; package
and source fetching (crates/GitHub) is the only network use.

Usage: python3 tests/run_integration_clis.py [--keep]
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

from integration_host import run_scenario  # noqa: E402

BINARIES = {"Delegist": "delegist", "Allocist": "allocist", "Contextist": "contextist"}


def run(args, cwd=None, env=None, label=""):
    result = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True)
    if result.returncode != 0:
        raise AssertionError(
            f"{label or args} exited {result.returncode}:\n{result.stdout}\n{result.stderr}"
        )
    return result


def build_env(target_dir):
    env = dict(os.environ)
    env["CARGO_TARGET_DIR"] = str(target_dir)
    # On macOS without an agreed Xcode licence the linker fails;
    # Command Line Tools work when present (see design report section 2).
    clt = Path("/Library/Developer/CommandLineTools")
    if sys.platform == "darwin" and clt.is_dir() and not env.get("DEVELOPER_DIR"):
        env["DEVELOPER_DIR"] = str(clt)
    return env


def main(argv):
    keep = "--keep" in argv
    tmp = Path(tempfile.mkdtemp(prefix="factorist-f05-"))
    try:
        workspace = tmp / "ws"
        run(
            [sys.executable, str(ROOT / "scripts" / "fetch_workspace.py"), str(workspace)],
            label="fetch pinned workspace",
        )
        binaries = {}
        for component, binary in BINARIES.items():
            source = workspace / "sources" / component
            target = tmp / "build" / component
            run(
                ["cargo", "build", "--release", "--locked"],
                cwd=source,
                env=build_env(target),
                label=f"cargo build {component}",
            )
            built = target / "release" / binary
            assert built.is_file(), f"missing built binary {built}"
            binaries[component.lower()] = built
            print(f"built {component}: {built}")

        summary = run_scenario(
            binaries,
            tmp / "host",
            ROOT / "tests" / "fixtures" / "allocist-selected.input.json",
        )
        summary_path = tmp / "summary.json"
        summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

        assert summary["execution"]["status"] == "completed", summary["execution"]
        assert summary["execution"]["exit_code"] == 0
        assert summary["launches"] == 1, summary["launches"]
        assert summary["independent_verdict"]["verdict"] == "pass", summary["independent_verdict"]
        assert summary["artifact"]["sha256"] == summary["independent_verdict"]["sha256"]
        assert summary["contextist"]["evidence_read_back"] == summary["contextist"]["evidence_source"]
        assert summary["routing"]["outcome"] == "Selected"
        assert summary["admission"]["selector"] == "demo/m"

        print(json.dumps(summary, indent=2))
        print(f"PASS: offline real-CLI integration (summary: {summary_path})")
    finally:
        if keep:
            print(f"artifacts kept under {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
