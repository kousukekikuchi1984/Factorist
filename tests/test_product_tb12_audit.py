"""P12-TB12 (#190): structural audit hardening (offline, synthetic).

Addresses AST-TB-01, AST-TB-02 and the structural part of AST-TB-04.
Reproduces baseline false passes, then enforces robust reference/path,
owner-mapping, and discovery checks. Semantic reconciliation is
reserved for TB14.
"""

from __future__ import annotations

import ast
import importlib
import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from tb_audit import (  # noqa: E402
    ALLOWED_WILDCARDS,
    ROOT as AUDIT_ROOT,
    cells,
    collect_invalid_refs,
    collect_path_refs,
    discover_test_id,
    extract_file_refs,
    section_rows,
    validate_paths_exist,
)

MATRIX = ROOT / "docs" / "p12-rm13-coverage-matrix.md"
AUDIT = ROOT / "docs" / "p12-tb11-audit.md"
OWNER_MAP = ROOT / "tests" / "fixtures" / "p12_tb12_owner_map.json"
INDEX = ROOT / "tests" / "fixtures" / "p12_audit_index.json"


def weak_matrix_paths_baseline(text: str) -> list[str]:
    """Baseline (buggy) extraction copied from pre-TB12 TB11 audit.

    It misses later semicolon-separated path tokens because the second
    regex requires the path to start immediately after a backtick.
    """
    paths = set(re.findall(r"`((?:src|tests|docs)/[^`]+)`", text))
    paths = {p.split(";")[0].strip() for p in paths}
    paths.update(re.findall(r"`((?:src|tests|docs)/[^`;]+)`", text))
    out = []
    for path in sorted(paths):
        if " " in path or "*" in path or path == "tests/run_*.py":
            continue
        out.append(path)
    return out


def parse_33_rows(audit_text: str) -> list[str]:
    rows = []
    in_section = False
    for line in audit_text.splitlines():
        if line.startswith("## The 33 previously open positions"):
            in_section = True
            continue
        if in_section and line.startswith("## "):
            break
        if in_section and re.match(r"\|\s*(?:ORIG-\d+|REM-\d+|AC\d+-\d+)\s*\|", line):
            rows.append(line)
    return rows


def matrix_data_rows(matrix_text: str, heading: str, pattern: str) -> list[str]:
    return [ln for ln in section_rows(matrix_text, heading) if re.match(pattern, ln)]


class TB12AuditStructuralTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.matrix = MATRIX.read_text(encoding="utf-8")
        cls.audit = AUDIT.read_text(encoding="utf-8")
        cls.owner_map = json.loads(OWNER_MAP.read_text(encoding="utf-8"))
        cls.index = json.loads(INDEX.read_text(encoding="utf-8"))

    # --- AST-TB-01: reference false pass ---

    def test_ast_tb01_second_semicolon_ref_false_pass_reproduced_and_fixed(self):
        baseline = self.matrix
        baseline_paths = weak_matrix_paths_baseline(baseline)
        # positive control: baseline weak extraction misses nothing existing
        self.assertEqual(validate_paths_exist(baseline_paths), [])

        mutated = baseline.replace(
            "`tests/test_product_allowance_policy_binding.py; tests/test_product_route_binding_dispatch.py; tests/test_product_rehearsal_p12w.py`",
            "`tests/test_product_allowance_policy_binding.py; tests/test_product_NOPE_missing.py; tests/test_product_rehearsal_p12w.py`",
            1,
        )
        self.assertNotEqual(mutated, baseline)

        # Baseline weak extraction false pass: missing second ref is not detected.
        weak_missing = validate_paths_exist(weak_matrix_paths_baseline(mutated))
        self.assertEqual(weak_missing, [], "expected baseline false pass to reproduce")

        # Strong extraction catches the missing later entry.
        strong_paths = []
        for line in mutated.splitlines():
            strong_paths.extend(collect_path_refs(line))
        strong_missing = validate_paths_exist(strong_paths)
        self.assertIn("tests/test_product_NOPE_missing.py", strong_missing)

    # --- AST-TB-02: owner mapping false pass ---

    def test_ast_tb02_owner_mutation_false_pass_reproduced_and_fixed(self):
        baseline_rows = parse_33_rows(self.audit)
        owners = {cells(r)[0]: cells(r)[2] for r in baseline_rows}
        self.assertEqual(owners["ORIG-10"], "#172")  # positive control

        mutated = self.audit.replace(
            "| ORIG-10 | #76 item 1 | #172 |",
            "| ORIG-10 | #76 item 1 | #999 |",
            1,
        )
        self.assertNotEqual(mutated, self.audit)
        mutated_rows = parse_33_rows(mutated)
        mutated_owners = {cells(r)[0]: cells(r)[2] for r in mutated_rows}

        # Baseline owner check was absent: keyset/shape still look fine.
        self.assertEqual(set(mutated_owners), set(owners))
        self.assertEqual(mutated_owners["ORIG-10"], "#999")

        # Fixed check fails for the intended reason (owner mismatch).
        expected = {e["position"]: e["owning_tb_issue"] for e in self.owner_map["positions"]}
        mismatches = {
            k: (mutated_owners.get(k), expected.get(k))
            for k in expected
            if mutated_owners.get(k) != expected.get(k)
        }
        self.assertEqual(mismatches, {"ORIG-10": ("#999", "#172")})

    # --- matrix/audit reference validation ---

    def test_matrix_and_audit_have_no_invalid_or_ambiguous_refs(self):
        for name, text in [("matrix", self.matrix), ("audit", self.audit)]:
            bad = []
            for i, line in enumerate(text.splitlines(), 1):
                for ref in collect_invalid_refs(line):
                    bad.append(f"{name}:{i}:{ref}")
            self.assertEqual(bad, [])

    def test_every_referenced_file_in_matrix_and_audit_tables_exists(self):
        for name, text in [("matrix", self.matrix), ("audit", self.audit)]:
            paths = []
            for line in text.splitlines():
                paths.extend(collect_path_refs(line))
            # de-dupe preserving order
            seen = set()
            uniq = []
            for p in paths:
                if p not in seen:
                    seen.add(p)
                    uniq.append(p)
            missing = validate_paths_exist(uniq)
            self.assertEqual(missing, [], f"{name} missing refs: {missing}")

    def test_reference_validation_rejects_late_and_malformed_entries(self):
        # late broken entry (last row area)
        broken_late = self.matrix.replace(
            "| 40 | #84 | 4 |",
            "| 40 | #84 | 4 | `docs/p12-rm13-coverage-matrix.md; docs/NOPE-late.md` |",
            1,
        )
        late_paths = []
        for line in broken_late.splitlines():
            late_paths.extend(collect_path_refs(line))
        self.assertIn("docs/NOPE-late.md", validate_paths_exist(late_paths))

        # malformed/ambiguous ref (annotation inside a path token)
        malformed = "| 1 | #73 | 1 | x | `src/factorist/store.py (note); src/factorist/execution.py` | `tests/test_product_allowance_policy_binding.py` | x |"
        invalid = collect_invalid_refs(malformed)
        self.assertTrue(any("note" in r["token"] for r in invalid), invalid)

        # wildcard not in allowlist is rejected
        invalid2 = collect_invalid_refs("`src/factorist/*.py`")
        self.assertTrue(invalid2)

        # permitted wildcard is accepted and matches
        refs = extract_file_refs("`tests/test_*.py` `tests/run_*.py`")
        self.assertEqual([r["kind"] for r in refs], ["wildcard", "wildcard"])
        self.assertEqual(validate_paths_exist(["tests/test_*.py"]), [])

        # broken later entry in audit 33 table
        broken_audit = self.audit.replace(
            "| AC12-2 | #154 item 2 | #171 | `tests/test_product_negative_traces_ac12.py; tests/test_product_coverage_matrix_ac12.py` |",
            "| AC12-2 | #154 item 2 | #171 | `tests/test_product_negative_traces_ac12.py; tests/test_product_NOPE.py` |",
            1,
        )
        paths = []
        for line in broken_audit.splitlines():
            paths.extend(collect_path_refs(line))
        self.assertIn("tests/test_product_NOPE.py", validate_paths_exist(paths))

        # B1 regression: unbalanced backtick hides a broken path unless detected.
        unbalanced = self.audit.replace(
            "| TB02 | #169 | #180 | `c2f8d64676aeda4b0aca5c01719014e549437984` | TB-V01 | `tests/test_product_trust_boundary_resolver_tb02.py` |",
            "| TB02 | #169 | #180 | `c2f8d64676aeda4b0aca5c01719014e549437984` | TB-V01 | `tests/test_product_NOPE_missing.py |",
            1,
        )
        bad = []
        for line in unbalanced.splitlines():
            bad.extend(collect_invalid_refs(line))
        self.assertTrue(any(r.get("reason") == "unbalanced_backticks" for r in bad), bad)

        # unmatched path-like token is rejected (not silently ignored)
        bad2 = collect_invalid_refs("`test_product_NOPE.py`")
        self.assertTrue(bad2)

    def test_matrix_headers_counts_sequence_and_columns(self):
        rows40 = matrix_data_rows(self.matrix, "## 40-criteria mapping", r"\|\s*\d+\s*\|")
        rows45 = matrix_data_rows(self.matrix, "## Remediation mapping", r"\|\s*\d+\s*\|")
        rowsac = matrix_data_rows(self.matrix, "## P12-AC follow-up mapping", r"\|\s*AC\d+\s*\|")
        self.assertEqual(len(rows40), 40)
        self.assertEqual([int(cells(r)[0]) for r in rows40], list(range(1, 41)))
        self.assertTrue(all(len(cells(r)) == 7 for r in rows40))
        self.assertEqual(len(rows45), 45)
        self.assertEqual([int(cells(r)[0]) for r in rows45], list(range(1, 46)))
        self.assertTrue(all(len(cells(r)) == 7 for r in rows45))
        self.assertEqual(len(rowsac), 12)
        self.assertEqual([cells(r)[0] for r in rowsac], [f"AC{n:02d}" for n in range(1, 13)])
        self.assertTrue(all(len(cells(r)) == 6 for r in rowsac))
        self.assertTrue(all(cells(r)[2] == "1-3" for r in rowsac))

        # header sanity
        for heading, expected_cols, first_cell in [
            ("## 40-criteria mapping", 7, "#"),
            ("## Remediation mapping", 7, "Pos"),
            ("## P12-AC follow-up mapping", 6, "AC"),
        ]:
            table = section_rows(self.matrix, heading)
            hdr = [ln for ln in table if cells(ln)[0] == first_cell][0]
            self.assertEqual(len(cells(hdr)), expected_cols)

    def test_table_malformed_and_missing_row_rejected(self):
        # malformed column count
        bad = self.matrix.replace(
            "| 1 | #73 | 1 | Bind normalized allowance policy to approved plan revision; separate metered windows from fixed counts; keep monetary/entitlement/scope/currency/freshness/upper bounds/coverage separate. | `src/factorist/store.py; src/factorist/execution.py` | `tests/test_product_allowance_policy_binding.py; tests/test_product_route_binding_dispatch.py; tests/test_product_rehearsal_p12w.py` | Covered by synthetic policy evaluator + route/admission binding. No live pricing/policy defaults. |",
            "| 1 | #73 | 1 | BROKEN | only-five-cols |",
        )
        rows40 = matrix_data_rows(bad, "## 40-criteria mapping", r"\|\s*\d+\s*\|")
        self.assertFalse(all(len(cells(r)) == 7 for r in rows40))

        # missing row
        missing = self.matrix.replace(
            "| 2 | #73 | 2 | Use trusted inputs; missing/stale/partial/incompatible evidence and unbounded paid fallback block with explicit reasons; never infer zero cost/consumption. | `src/factorist/store.py; src/factorist/execution.py` | `tests/test_product_allowance_policy_binding.py; tests/test_product_final_dispatch.py` | Covered offline; provider absence still blocks live dispatch (D1/D2 external). |\n",
            "",
        )
        rows40 = matrix_data_rows(missing, "## 40-criteria mapping", r"\|\s*\d+\s*\|")
        self.assertEqual(len(rows40), 39)

        # duplicate row
        dup = self.matrix.replace(
            "| 3 | #73 | 3 |",
            "| 2 | #73 | 3 |",
            1,
        )
        rows40 = matrix_data_rows(dup, "## 40-criteria mapping", r"\|\s*\d+\s*\|")
        seq = [int(cells(r)[0]) for r in rows40]
        self.assertNotEqual(seq, list(range(1, 41)))

    # --- owner mapping ---

    def test_owner_map_matches_33_rows_and_is_independent(self):
        expected = self.owner_map["positions"]
        self.assertEqual(len(expected), 33)
        keys = [e["position"] for e in expected]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(sum(1 for k in keys if k.startswith("ORIG-")), 8)
        self.assertEqual(sum(1 for k in keys if k.startswith("REM-")), 11)
        self.assertEqual(sum(1 for k in keys if k.startswith("AC")), 14)
        for e in expected:
            self.assertTrue(e["provenance"].startswith(e["owning_tb_issue"]))
            self.assertIn("prior acceptance criteria", e["provenance"])
            self.assertRegex(e["owning_tb_issue"], r"^#1(6[89]|7[0-7])$")

        rows = parse_33_rows(self.audit)
        actual = {cells(r)[0]: {"prior_ref": cells(r)[1], "owning_tb_issue": cells(r)[2]} for r in rows}
        expected_map = {e["position"]: {"prior_ref": e["prior_ref"], "owning_tb_issue": e["owning_tb_issue"]} for e in expected}
        self.assertEqual(set(actual), set(expected_map))
        self.assertEqual(actual, expected_map)

    def test_owner_map_rejects_swapped_or_wrong_source(self):
        expected = {e["position"]: e for e in self.owner_map["positions"]}
        rows = parse_33_rows(self.audit)
        actual = {cells(r)[0]: {"prior_ref": cells(r)[1], "owning_tb_issue": cells(r)[2]} for r in rows}

        swapped = dict(actual)
        swapped["ORIG-10"], swapped["REM-10"] = swapped["REM-10"], swapped["ORIG-10"]
        diffs = [k for k in expected if swapped[k] != {"prior_ref": expected[k]["prior_ref"], "owning_tb_issue": expected[k]["owning_tb_issue"]}]
        self.assertIn("ORIG-10", diffs)
        self.assertIn("REM-10", diffs)

        wrong_source = dict(actual)
        wrong_source["ORIG-10"] = {"prior_ref": "#73 item 2", "owning_tb_issue": "#172"}
        self.assertNotEqual(wrong_source["ORIG-10"]["prior_ref"], expected["ORIG-10"]["prior_ref"])

        missing = dict(actual)
        del missing["AC12-2"]
        self.assertNotEqual(set(missing), set(expected))

        dup_keys = list(actual.keys()) + ["ORIG-10"]
        self.assertNotEqual(len(dup_keys), len(set(dup_keys)))

    # --- evidence index (structural) ---

    def test_audit_index_covers_121_positions_with_real_discovery(self):
        positions = self.index["positions"]
        self.assertEqual(len(positions), 121)
        by_group = {}
        for p in positions:
            by_group.setdefault(p["group"], []).append(p)
        self.assertEqual(len(by_group.get("original", [])), 40)
        self.assertEqual(len(by_group.get("remediation", [])), 45)
        self.assertEqual(len(by_group.get("ac", [])), 36)

        keys = [p["position"] for p in positions]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual([p["position"] for p in by_group["original"]], [f"ORIG-{n:02d}" for n in range(1, 41)])
        self.assertEqual([p["position"] for p in by_group["remediation"]], [f"REM-{n:02d}" for n in range(1, 46)])
        expected_ac = [f"AC{n:02d}-{i}" for n in range(1, 13) for i in range(1, 4)]
        self.assertEqual([p["position"] for p in by_group["ac"]], expected_ac)

        for p in positions:
            for field in ["position", "group", "source_issue", "source_item", "text", "test_refs", "test_id", "expected_observation", "residual_limit"]:
                self.assertIn(field, p)
                val = p[field]
                self.assertTrue(val is not None and val != "" and val != [], (p["position"], field))
            # code binding: relevant code refs or justified non-code artifact
            has_code = isinstance(p.get("code_refs"), list) and len(p["code_refs"]) > 0
            has_artifact = isinstance(p.get("non_code_artifact"), str) and p["non_code_artifact"].strip() != ""
            self.assertTrue(has_code or has_artifact, (p["position"], "missing code_refs/non_code_artifact"))
            if has_code:
                self.assertTrue(all(isinstance(x, str) and x.strip() for x in p["code_refs"]), p["position"])

            # TB15 (schema v3): one or more facet evidence items per
            # position. The same test may prove distinct facets of one
            # position; duplicate facets (or a duplicate facet+test
            # pair) within a position are rejected here, and full
            # facet/allowed-test/assertion validation lives in
            # tb_audit.validate_tb15_evidence (exercised by TB15 tests).
            evidence = p.get("evidence")
            self.assertIsInstance(evidence, list, (p["position"], "evidence must be list"))
            self.assertGreaterEqual(len(evidence), 1, (p["position"], "evidence empty"))
            seen_facets = []
            seen_pairs = []
            for i, ev in enumerate(evidence):
                self.assertIsInstance(ev, dict, (p["position"], i))
                for ef in ["facet_id", "test_id", "subclaim", "expected_observation", "coverage", "residual_limit", "observed_result"]:
                    self.assertIn(ef, ev, (p["position"], i, ef))
                    self.assertTrue(isinstance(ev[ef], str) and ev[ef].strip(), (p["position"], i, ef))
                self.assertIn("assertion_refs", ev, (p["position"], i))
                self.assertIsInstance(ev["assertion_refs"], list, (p["position"], i))
                self.assertTrue(ev["assertion_refs"], (p["position"], i))
                self.assertIn("execution", ev, (p["position"], i))
                ok, obj = discover_test_id(ev["test_id"])
                self.assertTrue(ok, f"{p['position']} evidence[{i}]: {obj}")
                self.assertTrue(callable(obj))
                seen_facets.append(ev["facet_id"])
                seen_pairs.append((ev["facet_id"], ev["test_id"]))
            self.assertEqual(len(seen_facets), len(set(seen_facets)), (p["position"], "duplicate facet within position"))
            self.assertEqual(len(seen_pairs), len(set(seen_pairs)), (p["position"], "duplicate facet/test pair"))
            # compat field must match first evidence item
            self.assertEqual(p["test_id"], evidence[0]["test_id"], (p["position"], "compat test_id"))
            self.assertEqual(p["expected_observation"], evidence[0]["expected_observation"], (p["position"], "compat expected_observation"))

    def test_audit_index_rejects_missing_duplicate_shadowed_and_nonexistent_method(self):
        # duplicate
        dup = list(self.index["positions"])
        dup.append(dict(dup[0]))
        keys = [p["position"] for p in dup]
        self.assertNotEqual(len(keys), len(set(keys)))

        # shadowed / duplicate method in a real module (AST-level)
        offenders = []
        for path in sorted((ROOT / "tests").glob("test_*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.ClassDef):
                    continue
                seen = {}
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        if item.name in seen:
                            offenders.append(f"{path.name}:{node.name}.{item.name}")
                        seen[item.name] = True
        self.assertEqual(offenders, [])

        # nonexistent method in a real module
        ok, reason = discover_test_id("test_product_tb11_audit.TB11AuditTest.test_DOES_NOT_EXIST")
        self.assertFalse(ok)
        self.assertIn("not discoverable", reason)

        # B2 regression: callable non-test attributes must not be accepted
        ok, _ = discover_test_id("test_product_tb11_audit.TB11AuditTest.setUpClass")
        self.assertFalse(ok)
        ok, _ = discover_test_id("test_product_tb11_audit.TB11AuditTest")
        self.assertFalse(ok)

    def test_index_consistent_with_published_views(self):
        positions = {p["position"]: p for p in self.index["positions"]}
        rows40 = matrix_data_rows(self.matrix, "## 40-criteria mapping", r"\|\s*\d+\s*\|")
        rows45 = matrix_data_rows(self.matrix, "## Remediation mapping", r"\|\s*\d+\s*\|")
        rowsac = matrix_data_rows(self.matrix, "## P12-AC follow-up mapping", r"\|\s*AC\d+\s*\|")

        self.assertEqual(len(rows40), 40)
        for row in rows40:
            c = cells(row)
            pos = positions[f"ORIG-{int(c[0]):02d}"]
            self.assertEqual(pos["source_issue"], c[1])
            self.assertEqual(pos["source_item"], f"{c[1]} criterion {c[2]}")
            self.assertEqual(pos["text"], c[3])
            self.assertEqual(pos["residual_limit"], c[6])
            self.assertEqual(pos["code_refs"], [x["path"] or x["token"] for x in extract_file_refs(c[4])])
            self.assertEqual(pos["test_refs"], [x["path"] or x["token"] for x in extract_file_refs(c[5])])

        self.assertEqual(len(rows45), 45)
        for row in rows45:
            c = cells(row)
            pos = positions[f"REM-{int(c[0]):02d}"]
            self.assertEqual(pos["source_issue"], c[1])
            self.assertEqual(pos["source_item"], f"{c[1]} item {c[2]}")
            self.assertEqual(pos["text"], c[3])
            self.assertEqual(pos["residual_limit"], c[6])
            self.assertEqual(pos["code_refs"], [x["path"] or x["token"] for x in extract_file_refs(c[4])])
            self.assertEqual(pos["test_refs"], [x["path"] or x["token"] for x in extract_file_refs(c[5])])

        self.assertEqual(len(rowsac), 12)
        for row in rowsac:
            c = cells(row)
            ac, issue, items, scope, tests, residual = c
            for item in range(1, 4):
                pos = positions[f"{ac}-{item}"]
                self.assertEqual(pos["source_issue"], issue)
                self.assertEqual(pos["source_item"], f"{issue} item {item}")
                self.assertEqual(pos["text"], scope)
                self.assertEqual(pos["residual_limit"], residual)
                self.assertEqual(pos["test_refs"], [x["path"] or x["token"] for x in extract_file_refs(tests)])

        # 33 owner positions remain a subset of the 121 index keys
        owner_keys = {e["position"] for e in self.owner_map["positions"]}
        self.assertTrue(owner_keys.issubset(set(positions.keys())))
        self.assertEqual(len(owner_keys), 33)


if __name__ == "__main__":
    unittest.main()
