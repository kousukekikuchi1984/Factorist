"""Shared structural audit helpers for P12 TB11/TB12 (offline, synthetic).

These helpers make reference/owner/test-discovery validation explicit.
Semantic reconciliation is intentionally out of scope (TB14).
"""

from __future__ import annotations

import ast
import importlib
import re
import sys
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


def run_cases_strict(cls, method_names):
    """Run several methods of one class as one suite (fixtures run once).

    Requires exactly one executed run per named method and no
    failures, errors, skips, expected failures or unexpected
    successes. Returns the TestResult on success.
    """
    suite = unittest.TestSuite([cls(name) for name in method_names])
    result = unittest.TestResult()
    suite.run(result)
    problems = []
    if result.testsRun != len(method_names):
        problems.append(f"testsRun={result.testsRun} (expected {len(method_names)})")
    for label, items in [
        ("failures", result.failures),
        ("errors", result.errors),
        ("skipped", result.skipped),
        ("expectedFailures", result.expectedFailures),
        ("unexpectedSuccesses", result.unexpectedSuccesses),
    ]:
        if items:
            problems.append(f"{label}={len(items)}: {[str(t) for t, _ in items]}")
    if problems or not result.wasSuccessful():
        raise RuntimeError(
            f"strict group run failed for {cls.__name__}: {problems or 'not successful'}"
        )
    return result


def _normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


_CLASS_SOURCE_CACHE: dict[str, str] = {}


def resolve_test_class(test_id: str):
    """Return (cls, method_name) for a discoverable test ID, else (None, None)."""
    ok, method_obj = discover_test_id(test_id)
    if not ok:
        return None, None
    parts = test_id.split(".")
    if len(parts) < 3:
        return None, None
    mod_name = ".".join(parts[:-2])
    cls_name, method_name = parts[-2], parts[-1]
    try:
        mod = importlib.import_module(mod_name)
    except Exception:
        return None, None
    cls = getattr(mod, cls_name, None)
    if cls is None or not isinstance(cls, type):
        return None, None
    return cls, method_name


def test_class_source_normalized(test_id: str) -> str:
    """Normalized source text of the class defining a test ID (cached)."""
    key = ".".join(test_id.split(".")[:-1])
    if key in _CLASS_SOURCE_CACHE:
        return _CLASS_SOURCE_CACHE[key]
    cls, _ = resolve_test_class(test_id)
    if cls is None:
        _CLASS_SOURCE_CACHE[key] = ""
        return ""
    try:
        import inspect

        source = inspect.getsource(cls)
    except (OSError, TypeError):
        source = ""
    normalized = _normalize_ws(source)
    _CLASS_SOURCE_CACHE[key] = normalized
    return normalized


_TESTS_DIR = str(Path(__file__).resolve().parent)


def run_case_strict_traced(cls, method_name: str):
    """Run one method strictly while tracing executed test-file lines.

    Returns the set of executed ``(absolute_file, lineno)`` pairs for
    files under tests/ (the test method, helpers it reaches, and
    inherited methods, across threads started during the run).
    Raises RuntimeError with the same strict problems as
    ``run_case_strict`` on any failure/skip/xfail/zero-run.
    """
    import linecache  # noqa: F401  (warms linecache for executed text)
    import os
    import threading

    executed: set[tuple[str, int]] = set()

    def _local(frame, event, arg):
        if event == "line":
            executed.add((os.path.realpath(frame.f_code.co_filename),
                          frame.f_lineno))
        return _local

    def _global(frame, event, arg):
        try:
            fn = os.path.realpath(frame.f_code.co_filename)
        except Exception:
            return None
        if fn.startswith(_TESTS_DIR):
            return _local
        return None

    case = cls(method_name)
    suite = unittest.TestSuite([case])
    result = unittest.TestResult()
    previous = sys.gettrace()
    sys.settrace(_global)
    threading.settrace(_global)
    try:
        suite.run(result)
    finally:
        sys.settrace(previous)
        threading.settrace(None)

    problems = []
    if result.testsRun != 1:
        problems.append(f"testsRun={result.testsRun} (expected 1)")
    for label, items in [
        ("failures", result.failures),
        ("errors", result.errors),
        ("skipped", result.skipped),
        ("expectedFailures", result.expectedFailures),
        ("unexpectedSuccesses", result.unexpectedSuccesses),
    ]:
        if items:
            problems.append(f"{label}={len(items)}: {[str(t) for t, _ in items]}")
    if problems or not result.wasSuccessful():
        raise RuntimeError(
            f"strict traced run failed for {cls.__name__}.{method_name}: "
            f"{problems or 'not successful'}"
        )
    return executed


def executed_lines_normalized_texts(executed) -> list[str]:
    """Per-file whitespace-normalized text built from executed lines only.

    A cited ref matches only against source lines that actually
    executed under the traced method (including helpers reached by
    it); unexecuted lines never contribute text.
    """
    import linecache

    by_file: dict[str, list[int]] = {}
    for filename, lineno in executed:
        by_file.setdefault(filename, []).append(lineno)
    texts = []
    for filename in sorted(by_file):
        parts = []
        for lineno in sorted(set(by_file[filename])):
            parts.append(linecache.getline(filename, lineno))
        texts.append(_normalize_ws(" ".join(parts)))
    return texts


_TWO_ARG_ASSERTS = {
    "assertEqual", "assertNotEqual", "assertIs", "assertIsNot",
    "assertIn", "assertNotIn", "assertLess", "assertLessEqual",
    "assertGreater", "assertGreaterEqual", "assertAlmostEqual",
    "assertNotAlmostEqual", "assertRegex", "assertNotRegex",
    "assertCountEqual", "assertDictEqual", "assertListEqual",
    "assertSetEqual", "assertTupleEqual", "assertMultiLineEqual",
}


def _assertion_ref_kind(ref) -> str | None:
    """Classify a cited ref: 'observation', 'structural', or None.

    None means the ref is not a syntactically complete, specific
    assertion (generic/truncated prefixes such as
    ``self.assertEqual(`` or a split multi-line fragment are
    rejected). 'observation' refs are complete assert* calls
    carrying an expected value; 'structural' refs are
    ``with assertRaises(...)`` context managers.
    """
    normalized = _normalize_ws(ref)
    if not normalized:
        return None
    try:
        if normalized.startswith("with "):
            tree = ast.parse(normalized + " pass")
            for node in ast.walk(tree):
                if isinstance(node, ast.With):
                    for item in node.items:
                        ctx = item.context_expr
                        if (isinstance(ctx, ast.Call)
                                and isinstance(ctx.func, ast.Attribute)
                                and ctx.func.attr.startswith("assert")):
                            return "structural"
            return None
        tree = ast.parse(normalized)
    except (SyntaxError, ValueError):
        return None
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr.startswith("assert")):
            if node.func.attr in _TWO_ARG_ASSERTS and len(node.args) < 2:
                return None
            if node.func.attr not in _TWO_ARG_ASSERTS and len(node.args) < 1:
                return None
            return "observation"
    if any(isinstance(n, ast.Assert) for n in ast.walk(tree)):
        return "observation"
    return None


def traced_test_id_texts(test_id: str) -> list[str]:
    """Strictly execute one mapped test ID under tracing; return texts."""
    cls, method_name = resolve_test_class(test_id)
    if cls is None:
        raise RuntimeError(f"test id not discoverable for tracing: {test_id}")
    executed = run_case_strict_traced(cls, method_name)
    return executed_lines_normalized_texts(executed)


def _canonical_ref_text(text: str) -> str:
    """Canonicalize spacing around punctuation for ref matching."""
    text = _normalize_ws(text)
    text = re.sub(r"\(\s+", "(", text)
    text = re.sub(r"\s+\)", ")", text)
    text = re.sub(r"\s+,", ",", text)
    text = re.sub(r"\[\s+", "[", text)
    text = re.sub(r"\s+\]", "]", text)
    return text


# Independently authored mandatory observations (MD19, AST-MD-11/12).
# Each tuple: (coverage entry, responsible mapped test id, required
# assertion ref). The validator requires the entry to cite the ref
# AND the designated method's traced execution to contain it.
# Expectations are derived from the mediation contract and the
# original acceptance criteria, never generated from the candidate
# coverage map. Bounded scope: the critical outcomes listed here;
# this is not a general semantic inference framework.
MD05 = "tests.test_product_mediation_md05.MediationDeliveryTest."
MD10_CLS = "tests.test_product_mediation_md10.MediationDurableExposureTest."
MD13_CLS = "tests.test_product_mediation_md13.MediationArrivalEvidenceConsistencyTest."
MD15_CLS = "tests.test_product_mediation_md15.MediationReassessmentTest."
MD17_CLS = "tests.test_product_mediation_md17.MediationDeterministicOrderingTest."
_CTX = 'self.assertEqual(ctx.exception.fields["reason"], '
MANDATORY_OBSERVATIONS = (
    # Stop-first ordering (MD05-AC1/AC2, AST-MD-10).
    ("MD05-AC1", MD05 + "test_stop_first_zero_arrivals", _CTX + '"stop_active")'),
    ("MD05-AC1", MD17_CLS + "test_stop_first_forced_ordering_evidence",
     "self.assertEqual(sink.count, 0)"),
    ("MD05-AC1", MD17_CLS + "test_stop_first_forced_ordering_evidence",
     'self.assertEqual(self.store.get_mediation_request("gen-md03-1", "req-md05-1")["state"], "allocated")'),
    ("MD05-AC2", MD17_CLS + "test_stop_first_forced_ordering_evidence",
     "self.assertEqual(started, [])"),
    # Begin-first ordering (MD05-AC1/AC2, AST-MD-10).
    ("MD05-AC2", MD17_CLS + "test_begin_first_forced_ordering_evidence",
     "self.assertEqual(len(started), 1)"),
    ("MD05-AC2", MD17_CLS + "test_begin_first_forced_ordering_evidence",
     'self.assertLess(started[0]["seq"], stops[0]["seq"])'),
    ("MD05-AC1", MD17_CLS + "test_begin_first_forced_ordering_evidence",
     "self.assertEqual(sink.count, 1)"),
    ("MD05-AC1", MD17_CLS + "test_begin_first_forced_ordering_evidence",
     _CTX + '"stop_active")'),
    ("AST-MD-10", MD17_CLS + "test_stop_first_forced_ordering_evidence",
     'self.assertEqual(outcomes["begin"], "stop_active")'),
    ("AST-MD-10", MD17_CLS + "test_stop_first_forced_ordering_evidence",
     "self.assertEqual(sink.count, 0)"),
    ("AST-MD-10", MD17_CLS + "test_begin_first_forced_ordering_evidence",
     "self.assertEqual(sink.count, 1)"),
    ("AST-MD-10", MD17_CLS + "test_begin_first_forced_ordering_evidence",
     'self.assertLess(started[0]["seq"], stops[0]["seq"])'),
    # Exposure preservation (AST-MD-06).
    ("AST-MD-06", MD10_CLS + "test_returned_to_registered_rewind_row_stays_blocked_after_reopens",
     'self.assertEqual(self.store.mediation_unresolved_reason("gen-md03-1"), "unresolved_delivery")'),
    ("AST-MD-06", MD10_CLS + "test_returned_to_registered_rewind_row_stays_blocked_after_reopens",
     'self.assertEqual(len(starts), 1, "zero additional starts while blocked")'),
    # Invalid arrival evidence (AST-MD-07).
    ("AST-MD-07", MD13_CLS + "test_row_only_historical_arrival_keeps_delivery_unresolved",
     'self.assertEqual(self.store.mediation_unresolved_reason("gen-md03-1"), "unresolved_delivery")'),
    ("AST-MD-07", MD13_CLS + "test_future_observed_arrival_evidence_keeps_unresolved",
     _CTX + '"unresolved_delivery")'),
    # Provenance-specific arrival evidence (MD13-AC2, MD21 B2). Each
    # designated method must be mapped, cited, and traced-executed by
    # its responsible entry; shared assertion text does not substitute
    # for a missing designated method.
    ("MD13-AC2", MD13_CLS + "test_ordered_event_without_provenance_reference_keeps_unresolved",
     'self.assertEqual(self.store.mediation_unresolved_reason("gen-md03-1"), "unresolved_delivery")'),
    ("MD13-AC2", MD13_CLS + "test_ordered_event_without_provenance_reference_keeps_unresolved",
     _CTX + '"unresolved_delivery")'),
    ("MD13-AC2", MD13_CLS + "test_provenance_loss_reblocks_delivery_resolution",
     'self.assertIsNone(self.store.mediation_unresolved_reason("gen-md03-1"))'),
    ("MD13-AC2", MD13_CLS + "test_provenance_loss_reblocks_delivery_resolution",
     'self.assertEqual(self.store.mediation_unresolved_reason("gen-md03-1"), "unresolved_delivery")'),
    ("MD13-AC2", MD13_CLS + "test_provenance_loss_reblocks_delivery_resolution",
     _CTX + '"unresolved_delivery")'),
    # Single settlement (MD06-AC3 via MD15 lifecycle evidence).
    ("MD06-AC3", MD15_CLS + "test_full_lifecycle_fresh_reader_two_reopens",
     'self.assertEqual(settled1["billing_id"], "bill-md15-1")'),
    ("MD06-AC3", MD15_CLS + "test_full_lifecycle_fresh_reader_two_reopens",
     _CTX + '"duplicate_settlement")'),
    ("MD06-AC3", MD15_CLS + "test_full_lifecycle_fresh_reader_two_reopens",
     'self.assertEqual(reader._conn.execute("SELECT COUNT(*) FROM mediation_settlements").fetchone()[0], 2)'),
)


def validate_assertion_refs(entries, texts_by_test_id) -> list[str]:
    """Bind each cited assertion ref to a mapped method's execution.

    A ref is valid only if at least one of the entry's mapped test
    IDs executed every physical line of the ref during its own
    strictly-traced run (helpers and inherited methods included,
    since their lines executed under that method count). A class
    hit, a sibling method's line, or a non-executed branch fails.
    Returns attributable problem strings (empty means valid).
    """
    def _match_norm(text: str) -> str:
        # Canonicalize spacing around punctuation so a ref written
        # without a space after "(" matches executed text joined
        # across physical lines (and vice versa).
        text = _normalize_ws(text)
        text = re.sub(r"\(\s+", "(", text)
        text = re.sub(r"\s+\)", ")", text)
        text = re.sub(r"\s+,", ",", text)
        text = re.sub(r"\[\s+", "[", text)
        text = re.sub(r"\s+\]", "]", text)
        return text

    canon_cache: dict[str, list[str]] = {}

    def _canon_texts(tid: str) -> list[str]:
        if tid not in canon_cache:
            canon_cache[tid] = [_match_norm(t) for t in texts_by_test_id.get(tid, [])]
        return canon_cache[tid]

    problems = []
    for entry in entries:
        # AST-MD-11: duplicate test IDs within one entry are rejected
        # before any set conversion can mask them. Reuse across
        # different entries remains legitimate.
        seen_tids = set()
        for tid in entry["test_ids"]:
            if tid in seen_tids:
                problems.append(
                    f"{entry['id']}: duplicate mapped test id within entry: {tid}")
            seen_tids.add(tid)
        if not entry["assertion_refs"]:
            problems.append(
                f"{entry['id']}: assertion_refs is empty "
                f"(no executed observation cited)")
        kinds = {}
        for ref in entry["assertion_refs"]:
            kinds[ref] = _assertion_ref_kind(ref)
            if kinds[ref] is None:
                problems.append(
                    f"{entry['id']}: assertion ref is incomplete or generic "
                    f"(not a complete specific assertion): {ref[:100]}")
        observation_refs = [r for r, k in kinds.items() if k == "observation"]
        if entry["assertion_refs"] and not observation_refs:
            # AST-MD-09: structural-only (or all-incomplete) evidence
            # binds no expected observation and must fail closed.
            problems.append(
                f"{entry['id']}: no observation-bearing cited assertion "
                f"(structural-only evidence does not bind an observation)")
        all_texts: list[str] = []
        for tid in entry["test_ids"]:
            if tid not in texts_by_test_id:
                problems.append(
                    f"{entry['id']}: mapped test id has no traced execution: {tid}")
                continue
            texts = _canon_texts(tid)
            all_texts.extend(texts)
            # Per-method binding: every mapped method must execute at
            # least one observation-bearing cited assertion; a method
            # evidenced only by a structural (assertRaises) ref does
            # not bind the claim's expected observation.
            if not any(_match_norm(r) in text
                       for r in observation_refs for text in texts):
                problems.append(
                    f"{entry['id']}: mapped method executes no "
                    f"observation-bearing cited assertion: {tid}")
        for ref in entry["assertion_refs"]:
            if kinds[ref] is None:
                continue
            normalized = _match_norm(ref)
            if not any(normalized in text for text in all_texts):
                problems.append(
                    f"{entry['id']}: assertion ref not executed by any mapped "
                    f"method {entry['test_ids']}: {ref[:100]}")
    # AST-MD-12: pinned mandatory observations must be both cited by
    # their entry and executed by their designated method.
    by_id = {}
    for entry in entries:
        by_id.setdefault(entry["id"], entry)
    for entry_id, tid, ref in MANDATORY_OBSERVATIONS:
        entry = by_id.get(entry_id)
        if entry is None:
            # Subset validations (single-entry replays) skip
            # requirements for entries they do not carry; whole-map
            # mandatory-entry presence is enforced separately by
            # validate_mandatory_entries.
            continue
        # B1 (MD21, AST-MD-11/12 follow-up): the designated method must
        # belong to the responsible entry's own mapping. A globally
        # traced method mapped under a different entry cannot satisfy a
        # missing-membership requirement.
        if tid not in entry["test_ids"]:
            problems.append(
                f"{entry_id}: mandatory observation method not mapped to "
                f"responsible entry: {tid}")
            continue
        if _canonical_ref_text(ref) not in {
                _canonical_ref_text(r) for r in entry["assertion_refs"]}:
            problems.append(
                f"{entry_id}: mandatory observation not cited: {ref[:100]} "
                f"(required executed by {tid})")
            continue
        if tid not in texts_by_test_id:
            problems.append(
                f"{entry_id}: mandatory observation method has no traced "
                f"execution: {tid}")
            continue
        if not any(_canonical_ref_text(ref) in _canonical_ref_text(t)
                   for t in texts_by_test_id[tid]):
            problems.append(
                f"{entry_id}: mandatory observation not executed by "
                f"designated method {tid}: {ref[:100]}")
    return problems


def validate_mandatory_entries(entries, mandatory_ids) -> list[str]:
    """Reject removed/duplicate mandatory coverage entries."""
    problems = []
    ids = [e["id"] for e in entries]
    if len(ids) != len(set(ids)):
        problems.append("duplicate coverage entry ids")
    for mandatory in mandatory_ids:
        if mandatory not in ids:
            problems.append(f"mandatory coverage entry missing: {mandatory}")
    return problems


TB15_EVIDENCE_FIELDS = {
    "facet_id",
    "test_id",
    "subclaim",
    "expected_observation",
    "assertion_refs",
    "coverage",
    "residual_limit",
    "observed_result",
    "execution",
}
TB15_EXECUTION_FIELDS = {
    "status",
    "tests_run",
    "failures",
    "errors",
    "skipped",
    "expected_failures",
    "unexpected_successes",
}
TB15_COVERAGES = {"proved_offline", "partial_offline"}
TB15_STRICT_EXECUTION_PASSED = {
    "status": "passed",
    "tests_run": 1,
    "failures": 0,
    "errors": 0,
    "skipped": 0,
    "expected_failures": 0,
    "unexpected_successes": 0,
}


def tb15_execution_is_strict_pass(execution) -> bool:
    """True only for the strict one-run, no-skip/no-xfail/no-error pass shape."""
    if not isinstance(execution, dict) or set(execution.keys()) != TB15_EXECUTION_FIELDS:
        return False
    for k in TB15_EXECUTION_FIELDS - {"status"}:
        v = execution.get(k)
        if not isinstance(v, int) or isinstance(v, bool):
            return False
    return execution == TB15_STRICT_EXECUTION_PASSED


def format_tb15_observed_result(facet_id, test_id, coverage, assertion_refs, execution):
    """Deterministic observed_result derived only from validated structured fields.

    The text is a display form of the structured execution record; it is
    never a substitute for the execution itself. The validator recomputes
    this value and requires the persisted string to match exactly.
    """
    refs = "; ".join(_normalize_ws(r) for r in assertion_refs)
    if execution == TB15_STRICT_EXECUTION_PASSED:
        status = "passed (1 run, no skips/failures/errors)"
        outcome = "is recorded from that execution, not from this text alone"
    else:
        def _count(name):
            v = execution.get(name)
            return v if isinstance(v, int) and not isinstance(v, bool) else "?"
        status = (
            f"NOT COUNTED AS EXECUTION (status={execution.get('status')!r}, "
            f"runs={_count('tests_run')}, failures={_count('failures')}, errors={_count('errors')}, "
            f"skipped={_count('skipped')}, expected_failures={_count('expected_failures')}, "
            f"unexpected_successes={_count('unexpected_successes')})"
        )
        outcome = "must not be counted as passed execution"
    return (
        f"[{facet_id}] Strict offline execution of {test_id} {status}; "
        f"the mapped test asserts: {refs} -- facet coverage {coverage} {outcome}."
    )


def validate_tb15_evidence(index_data, expected_data, source_data=None) -> list[str]:
    """Validate the TB15 evidence index against independent expectations.

    The expected fixture (`p12_tb15_expected_evidence.json`) is authored
    from the original source criteria and the actual assertions in the
    mapped tests. This is the single validation entry point used for
    the committed index: every required facet must be present, each
    evidence item must name a facet-allowed discoverable test, its
    cited assertion anchors must occur in that test class's source,
    its claim fields must match the expected facet exactly, and its
    execution claim must have the strict passed shape (reconciled
    against real runs by the TB15 execution test). Cross-position
    reuse of a test method remains allowed; reuse within a position
    is allowed only across distinct facets.
    """
    problems: list[str] = []
    expected_positions = expected_data.get("positions", [])
    index_positions = index_data.get("positions", [])
    if source_data is not None:
        source_ids = [p["position"] for p in source_data.get("positions", [])]
        if [p.get("position") for p in expected_positions] != source_ids:
            problems.append("expected_fixture_position_order!=source_order")
    if [p.get("position") for p in index_positions] != [
        p.get("position") for p in expected_positions
    ]:
        problems.append("index_position_order!=expected_order")
        return problems

    expected_by_pos = {p["position"]: p for p in expected_positions}
    seen_observed: dict[str, str] = {}
    seen_facets: set[str] = set()
    for pos in index_positions:
        pos_id = pos["position"]
        exp_pos = expected_by_pos[pos_id]
        facets = exp_pos.get("facets", [])
        if not facets:
            problems.append(f"{pos_id}: expected fixture has no facets")
            continue
        exp_by_facet = {}
        for facet in facets:
            fid = facet.get("facet_id", "")
            if fid in seen_facets:
                problems.append(f"{fid}: duplicate facet in expected fixture")
            seen_facets.add(fid)
            exp_by_facet[fid] = facet
            if facet.get("coverage") not in TB15_COVERAGES:
                problems.append(f"{fid}: bad expected coverage {facet.get('coverage')!r}")
            if not facet.get("allowed_test_ids"):
                problems.append(f"{fid}: expected fixture has no allowed_test_ids")
            if not facet.get("assertion_anchors"):
                problems.append(f"{fid}: expected fixture has no assertion_anchors")
        evidence = pos.get("evidence")
        if not isinstance(evidence, list) or not evidence:
            problems.append(f"{pos_id}: missing_or_empty_evidence")
            continue
        ev_facets = [ev.get("facet_id") if isinstance(ev, dict) else None for ev in evidence]
        if ev_facets != [f["facet_id"] for f in facets]:
            problems.append(
                f"{pos_id}: facet_coverage_mismatch expected={[f['facet_id'] for f in facets]} actual={ev_facets}"
            )
        for ev in evidence:
            if not isinstance(ev, dict):
                problems.append(f"{pos_id}: evidence item is not an object")
                continue
            fid = ev.get("facet_id", "?")
            facet = exp_by_facet.get(fid)
            if facet is None:
                problems.append(f"{pos_id}/{fid}: unknown_facet")
                continue
            if set(ev.keys()) != TB15_EVIDENCE_FIELDS:
                problems.append(
                    f"{fid}: evidence_fields_mismatch extra={sorted(set(ev.keys()) - TB15_EVIDENCE_FIELDS)} missing={sorted(TB15_EVIDENCE_FIELDS - set(ev.keys()))}"
                )
                continue
            for field in ["test_id", "subclaim", "expected_observation", "coverage", "residual_limit", "observed_result"]:
                if not isinstance(ev[field], str) or not ev[field].strip():
                    problems.append(f"{fid}: bad_field:{field}")
            if ev.get("subclaim") != facet.get("description"):
                problems.append(f"{fid}: subclaim!=expected_facet_description")
            if ev.get("expected_observation") != facet.get("expected_observation"):
                problems.append(f"{fid}: expected_observation!=expected_facet")
            if ev.get("coverage") != facet.get("coverage"):
                problems.append(f"{fid}: coverage!=expected_facet")
            if ev.get("residual_limit") != facet.get("residual_limit"):
                problems.append(f"{fid}: residual_limit!=expected_facet")
            tid = ev.get("test_id", "")
            ok, reason = discover_test_id(tid)
            if not ok:
                problems.append(f"{fid}: test_id not discoverable: {reason}")
                continue
            if tid not in facet.get("allowed_test_ids", []):
                problems.append(f"{fid}: test_id not allowed for facet: {tid}")
            refs = ev.get("assertion_refs")
            expected_anchors = facet.get("assertion_anchors", [])
            norm_expected = [
                _normalize_ws(a) for a in expected_anchors if isinstance(a, str) and a.strip()
            ]
            if not isinstance(refs, list) or not refs:
                problems.append(f"{fid}: assertion_refs empty")
                refs = []
            norm_refs = []
            for ref in refs:
                if not isinstance(ref, str) or not ref.strip():
                    problems.append(f"{fid}: blank assertion_ref")
                    continue
                norm_refs.append(_normalize_ws(ref))
            if len(norm_refs) != len(set(norm_refs)):
                problems.append(
                    f"{fid}: duplicate assertion_refs after normalization: {norm_refs!r}"
                )
            missing = [a for a in norm_expected if a not in norm_refs]
            unexpected = [r for r in norm_refs if r not in norm_expected]
            if missing or unexpected or norm_refs != norm_expected:
                if missing:
                    problems.append(f"{fid}: missing required assertion_refs: {missing!r}")
                if unexpected:
                    problems.append(f"{fid}: unexpected assertion_refs: {unexpected!r}")
                if not missing and not unexpected and norm_refs != norm_expected:
                    problems.append(
                        f"{fid}: assertion_refs order/identity mismatch expected={norm_expected!r} actual={norm_refs!r}"
                    )
            class_src = test_class_source_normalized(tid)
            for ref in norm_refs:
                if ref not in class_src:
                    problems.append(
                        f"{fid}: assertion_ref not in mapped test class source: {ref[:80]}"
                    )

            execution = ev.get("execution")
            if not isinstance(execution, dict) or set(execution.keys()) != TB15_EXECUTION_FIELDS:
                problems.append(f"{fid}: execution_fields_mismatch")
                execution = {}
            else:
                bad_shape = []
                for k in TB15_EXECUTION_FIELDS - {"status"}:
                    v = execution.get(k)
                    if not isinstance(v, int) or isinstance(v, bool):
                        bad_shape.append(k)
                if not isinstance(execution.get("status"), str) or bad_shape:
                    problems.append(
                        f"{fid}: execution claim has invalid field types: status/type issues {bad_shape!r}"
                    )
                elif not tb15_execution_is_strict_pass(execution):
                    problems.append(f"{fid}: execution claim is not the strict passed shape: {execution}")

            observed = ev.get("observed_result", "")
            if not isinstance(observed, str) or not observed.strip():
                problems.append(f"{fid}: bad_field:observed_result")
            else:
                expected_observed = format_tb15_observed_result(
                    fid, tid, ev.get("coverage", ""), refs, execution
                )
                if observed != expected_observed:
                    problems.append(
                        f"{fid}: observed_result does not match deterministic execution/identity format"
                    )
                if observed in seen_observed:
                    problems.append(f"{fid}: observed_result duplicates {seen_observed[observed]}")
                else:
                    seen_observed[observed] = fid
        if evidence and isinstance(evidence[0], dict):
            if pos.get("test_id") != evidence[0].get("test_id"):
                problems.append(f"{pos_id}: compat test_id!=first evidence")
            if pos.get("expected_observation") != evidence[0].get("expected_observation"):
                problems.append(f"{pos_id}: compat expected_observation!=first evidence")
    return problems


def is_test_method(obj) -> bool:
    return callable(obj)


def has_test_methods(cls) -> bool:
    return any(name.startswith("test") and callable(getattr(cls, name)) for name in dir(cls))
