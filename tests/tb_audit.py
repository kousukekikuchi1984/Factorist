"""Shared structural audit helpers for P12 TB11/TB12 (offline, synthetic).

These helpers make reference/owner/test-discovery validation explicit.
Semantic reconciliation is intentionally out of scope (TB14).
"""

from __future__ import annotations

import ast
import importlib
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Permitted reference patterns inside markdown backticks.
# - exact repo-relative file path (src/tests/docs/...) optionally with no spaces
# - explicit allowed wildcard patterns (tests/test_*.py, tests/run_*.py)
# - 'n/a (documentation/governance)' is a permitted non-path marker
ALLOWED_WILDCARDS = {"tests/test_*.py", "tests/run_*.py", "src/factorist/*"}
NA_MARKER_RE = re.compile(r"^n/a\s+\([^)]+\)$", re.IGNORECASE)
PATH_RE = re.compile(r"^(?:src|tests|docs|\.github)/[A-Za-z0-9_./*+-]+$")


def cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def section_rows(text: str, heading: str) -> list[str]:
    start = text.index(heading)
    rest = text[start:]
    lines = []
    for line in rest.splitlines()[1:]:
        if line.startswith("## "):
            break
        lines.append(line)
    return [ln for ln in lines if ln.strip().startswith("|")]


def extract_backtick_tokens(field: str) -> list[str]:
    return re.findall(r"`([^`]+)`", field)


def extract_file_refs(field: str) -> list[dict]:
    """Return classified refs extracted from a markdown cell/field.

    Each item: {token, kind, path}
    kind is one of: path, wildcard, na, invalid.
    Rejects unmatched/ambiguous path-like refs.
    """
    refs = []
    for token in extract_backtick_tokens(field):
        token = token.strip()
        if not token:
            refs.append({"token": token, "kind": "invalid", "path": None})
            continue
        # semicolon-separated list inside one backtick span
        parts = [p.strip() for p in token.split(";")]
        for part in parts:
            if not part:
                refs.append({"token": token, "kind": "invalid", "path": None})
                continue
            if NA_MARKER_RE.match(part):
                refs.append({"token": part, "kind": "na", "path": None})
                continue
            if part in ALLOWED_WILDCARDS:
                refs.append({"token": part, "kind": "wildcard", "path": part})
                continue
            if part.startswith(("src/", "tests/", "docs/", ".github/")):
                # path-like: must be a clean path with no spaces/annotations
                if PATH_RE.match(part) and "*" not in part:
                    refs.append({"token": part, "kind": "path", "path": part})
                elif "*" in part:
                    # wildcard but not in allowlist
                    refs.append({"token": part, "kind": "invalid", "path": part})
                else:
                    # has spaces/annotations/other junk => ambiguous
                    refs.append({"token": part, "kind": "invalid", "path": part})
                continue
            # not path-like; ignore plain text backticks
    return refs


def collect_invalid_refs(field: str) -> list[dict]:
    return [r for r in extract_file_refs(field) if r["kind"] == "invalid"]


def collect_path_refs(field: str) -> list[str]:
    paths = []
    for r in extract_file_refs(field):
        if r["kind"] == "path":
            paths.append(r["path"])
        elif r["kind"] == "wildcard":
            paths.append(r["path"])
    return paths


def validate_paths_exist(paths: list[str], root: Path = ROOT) -> list[str]:
    missing = []
    for path in paths:
        if "*" in path:
            matches = list(root.glob(path))
            if not matches:
                missing.append(path)
            continue
        if not (root / path).exists():
            missing.append(path)
    return missing


def discover_test_id(test_id: str):
    """Resolve a fully qualified test ID to a callable. Returns (ok, reason)."""
    parts = test_id.split(".")
    for mod_len in range(len(parts) - 1, 0, -1):
        mod_name = ".".join(parts[:mod_len])
        rest = parts[mod_len:]
        try:
            mod = importlib.import_module(mod_name)
        except Exception:
            continue
        obj = mod
        ok = True
        for attr in rest:
            if not hasattr(obj, attr):
                ok = False
                break
            obj = getattr(obj, attr)
        if ok and callable(obj):
            return True, obj
    return False, f"not discoverable: {test_id}"


def is_test_method(obj) -> bool:
    return callable(obj)


def has_test_methods(cls) -> bool:
    return any(name.startswith("test") and callable(getattr(cls, name)) for name in dir(cls))
