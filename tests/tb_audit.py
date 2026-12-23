"""Shared structural audit helpers for P12 TB11/TB12 (offline, synthetic).

These helpers make reference/owner/test-discovery validation explicit.
Semantic reconciliation is intentionally out of scope (TB14).
"""

from __future__ import annotations

import ast
import importlib
import re
import unittest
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


def has_unbalanced_backticks(text: str) -> bool:
    # Ignore fenced code block markers (``` / ```lang). A simple odd-count
    # check catches malformed inline/table backtick spans.
    stripped = re.sub(r"```[A-Za-z0-9_-]*", "", text)
    return stripped.count("`") % 2 != 0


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
            # path-like but unknown prefix / unmatched reference
            if "/" in part or re.search(r"\.(py|md|json|yml|yaml|toml|rs|sh|txt)$", part):
                refs.append({"token": part, "kind": "invalid", "path": part, "reason": "unmatched_path_like"})
                continue
            # not path-like; ignore plain text backticks
    return refs


def collect_invalid_refs(field: str) -> list[dict]:
    invalids = []
    if has_unbalanced_backticks(field):
        invalids.append({"token": field, "kind": "invalid", "path": None, "reason": "unbalanced_backticks"})
    invalids.extend(r for r in extract_file_refs(field) if r["kind"] == "invalid")
    return invalids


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
    """Resolve a fully qualified unittest test method ID. Returns (ok, obj_or_reason).

    Accepts only a bound/callable test method named `test*` on a
    unittest.TestCase subclass (not setUpClass, not the class itself,
    not arbitrary callables).
    """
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
        if not ok:
            continue
        # must be ClassName.test_method
        if len(rest) != 2:
            continue
        cls_name, method_name = rest
        cls = getattr(mod, cls_name, None)
        if cls is None or not isinstance(cls, type) or not issubclass(cls, unittest.TestCase):
            continue
        if not method_name.startswith("test_"):
            return False, f"not a test method name: {test_id}"
        method = getattr(cls, method_name, None)
        if method is None or not callable(method):
            continue
        # ensure it's actually a test discovered by unittest loader
        loader = unittest.TestLoader()
        names = loader.getTestCaseNames(cls)
        if method_name not in names:
            return False, f"not discovered as unittest test: {test_id}"
        return True, method
    return False, f"not discoverable: {test_id}"


def validate_mandatory_ids(actual: list[str], expected: list[str]) -> list[str]:
    """Validate mandatory test IDs against an independently derived expected list.

    Returns a list of problems (empty means valid). Rejects count-preserving
    substitution, removal, addition, reordering, and duplicates.
    """
    problems = []
    if list(actual) != list(expected):
        problems.append("identity_mismatch")
    if len(actual) != len(expected):
        problems.append("count_mismatch")
    if len(actual) != len(set(actual)):
        problems.append("duplicates")
    if set(actual) != set(expected):
        missing = [x for x in expected if x not in set(actual)]
        extra = [x for x in actual if x not in set(expected)]
        if missing:
            problems.append(f"missing={missing}")
        if extra:
            problems.append(f"extra={extra}")
        if not missing and not extra:
            problems.append("set_mismatch")
    return problems


def run_case_strict(cls, method_name: str):
    """Run one unittest test method and require actual execution + success.

    Explicit checks (no assert-only) so optimized Python (-O) does not
    weaken enforcement. Fails on zero executions, skips (including
    subtests), expected failures, unexpected successes, failures, errors.
    Returns the TestResult on success.
    """
    case = cls(method_name)
    suite = unittest.TestSuite([case])
    result = unittest.TestResult()
    suite.run(result)

    failures = list(getattr(result, "failures", []))
    errors = list(getattr(result, "errors", []))
    skipped = list(getattr(result, "skipped", []))
    expected_failures = list(getattr(result, "expectedFailures", []))
    unexpected_successes = list(getattr(result, "unexpectedSuccesses", []))
    tests_run = int(getattr(result, "testsRun", 0))

    problems = []
    if tests_run != 1:
        problems.append(f"testsRun={tests_run} (expected 1)")
    if failures:
        problems.append(f"failures={len(failures)}")
    if errors:
        problems.append(f"errors={len(errors)}")
    if skipped:
        problems.append(f"skipped={len(skipped)}")
    if expected_failures:
        problems.append(f"expectedFailures={len(expected_failures)}")
    if unexpected_successes:
        problems.append(f"unexpectedSuccesses={len(unexpected_successes)}")
    # wasSuccessful() can be True for skips/xfail in some cases; keep explicit.
    if problems:
        detail = {
            "case": f"{cls.__name__}.{method_name}",
            "problems": problems,
            "failures": failures,
            "errors": errors,
            "skipped": skipped,
            "expectedFailures": expected_failures,
            "unexpectedSuccesses": unexpected_successes,
            "testsRun": tests_run,
        }
        raise RuntimeError(f"mandatory case did not execute/pass: {detail}")
    if not result.wasSuccessful():
        raise RuntimeError(f"mandatory case not successful: {cls.__name__}.{method_name}")
    return result


def is_test_method(obj) -> bool:
    return callable(obj)


def has_test_methods(cls) -> bool:
    return any(name.startswith("test") and callable(getattr(cls, name)) for name in dir(cls))
