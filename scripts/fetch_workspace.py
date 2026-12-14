#!/usr/bin/env python3
"""Fetch pinned component revisions into an isolated task workspace.

Usage:
    python3 scripts/fetch_workspace.py DEST [--manifest PATH]
                                           [--component NAME ...]

For each requested component (all manifest components by default) this
creates DEST/sources/<Name>, fetches the component repository, checks
out the pinned commit detached, and verifies that HEAD, the Git object
format, and a clean working tree all match the manifest.

Safety rules:
- The manifest is validated first (scripts/validate_manifest.py rules).
- Only allowlisted source URLs are fetched (see ALLOWED_SOURCES); a
  manifest entry pointing anywhere else is rejected before any fetch.
- DEST must not exist or must be an empty directory. A non-empty
  destination (an existing checkout or untracked files) is left
  untouched and the program stops.
- On a fetch/checkout/verification failure the program stops, removes
  only the failed component directory it created in this run, and
  exits 1. Components fetched and verified earlier in the run remain.

Fetching the pinned sources is the only network operation; everything
else is local. No credentials are used (GIT_TERMINAL_PROMPT=0).
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from validate_manifest import validate  # noqa: E402

ALLOWED_SOURCES = {
    "Delegist": "https://github.com/kousukekikuchi1984/Delegist",
    "Allocist": "https://github.com/kousukekikuchi1984/Allocist",
    "Contextist": "https://github.com/kousukekikuchi1984/Contextist",
}

GIT_ENV = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}


class FetchError(Exception):
    pass


def run_git(args, cwd=None):
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=GIT_ENV,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise FetchError(f"git {' '.join(args)} failed: {detail}")
    return result.stdout.strip()


def load_manifest(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise FetchError(f"cannot read manifest {path}: {exc}")
    errors = validate(data)
    if errors:
        raise FetchError("manifest is invalid: " + "; ".join(errors))
    return data


def select_components(manifest, requested):
    by_name = {c["name"]: c for c in manifest["components"]}
    if requested:
        unknown = [name for name in requested if name not in by_name]
        if unknown:
            raise FetchError(
                f"unknown component(s): {unknown}; "
                f"manifest contains: {sorted(by_name)}"
            )
        selected = [by_name[name] for name in requested]
    else:
        selected = list(manifest["components"])
    for component in selected:
        allowed = ALLOWED_SOURCES.get(component["name"])
        if allowed is None:
            raise FetchError(f"component {component['name']!r} is not allowlisted")
        if component["source_url"].rstrip("/") != allowed:
            raise FetchError(
                f"source for {component['name']} is not the allowed source: "
                f"{component['source_url']} (allowed: {allowed})"
            )
    return selected


def preflight_destination(dest):
    dest = Path(dest)
    if dest.exists() and not dest.is_dir():
        raise FetchError(f"destination exists and is not a directory: {dest}")
    if dest.is_dir() and any(dest.iterdir()):
        raise FetchError(
            f"destination is not empty, refusing to modify it "
            f"(existing checkouts and untracked files are left untouched): {dest}"
        )
    return dest


def fetch_component(component, dest):
    target = Path(dest) / "sources" / component["name"]
    if target.exists():
        raise FetchError(f"target already exists, refusing to overwrite: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        # Always pass the format explicitly: a user's default init
        # object format (e.g. extensions.objectformat in global config)
        # must not leak into a pinned workspace.
        init_args = [
            "init",
            "--quiet",
            f"--object-format={component['object_format']}",
        ]
        init_args.append(str(target))
        run_git(init_args)
        # Manifest URLs have no .git suffix; git accepts either form.
        run_git(["-C", str(target), "remote", "add", "origin", component["source_url"]])
        run_git(["-C", str(target), "fetch", "--quiet", "origin"])
        run_git(["-C", str(target), "checkout", "--quiet", "--detach", component["commit"]])

        head = run_git(["-C", str(target), "rev-parse", "HEAD"])
        if head != component["commit"]:
            raise FetchError(
                f"{component['name']}: HEAD mismatch: got {head}, "
                f"expected {component['commit']}"
            )
        fmt = run_git(["-C", str(target), "rev-parse", "--show-object-format"])
        if fmt != component["object_format"]:
            raise FetchError(
                f"{component['name']}: object format mismatch: got {fmt}, "
                f"expected {component['object_format']}"
            )
        status = run_git(["-C", str(target), "status", "--porcelain"])
        if status:
            raise FetchError(f"{component['name']}: working tree is not clean after checkout")
    except FetchError:
        # Remove only this run's failed target; verified earlier
        # components and anything pre-existing are left alone.
        shutil.rmtree(target, ignore_errors=True)
        raise
    return target


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("dest", help="empty or non-existent workspace directory")
    parser.add_argument("--manifest", default="workspace/manifest.json")
    parser.add_argument(
        "--component",
        action="append",
        default=[],
        help="component to fetch (repeatable; default: all manifest components)",
    )
    args = parser.parse_args(argv)
    try:
        manifest = load_manifest(args.manifest)
        selected = select_components(manifest, args.component)
        dest = preflight_destination(args.dest)
        dest.mkdir(parents=True, exist_ok=True)
        for component in selected:
            target = fetch_component(component, dest)
            print(
                f"fetched {component['name']}: "
                f"HEAD={component['commit']} format={component['object_format']} "
                f"path={target}"
            )
    except FetchError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
