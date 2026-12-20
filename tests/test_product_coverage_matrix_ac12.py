"""P12-AC12: automatic audit of the coverage matrices.

Parses docs/p12-rm13-coverage-matrix.md and asserts: original-40
rows are sequential and unique, remediation rows are exactly the
45 positions of #118-#127/#105-#109 in order, AC follow-up rows
are AC01-AC12, D1-D7 rows are exactly D1-D7 all BLOCKED, every
table has consistent column counts, and every referenced
source/test/docs/fixture path exists on disk.
"""

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

MATRIX = ROOT / "docs" / "p12-rm13-coverage-matrix.md"
PATHLIKE_RE = re.compile(r"(?:src|tests|docs)/[A-Za-z0-9_\-./]+\.(?:py|md|json)")


def referenced_paths(cell):
    """Every path-like reference in a cell, incl. multi-ref spans."""
    return set(PATHLIKE_RE.findall(cell))


def _section_tables(text):
    """Yield (heading, header_cells, data_rows_as_cell_lists)."""
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("|") and i + 1 < len(lines) and set(lines[i + 1].strip()) <= set("|-: "):
            header = [c.strip() for c in line.strip().strip("|").split("|")]
            rows = []
            j = i + 2
            while j < len(lines) and lines[j].startswith("|"):
                rows.append([c.strip() for c in lines[j].strip().strip("|").split("|")])
                j += 1
            heading = ""
            for k in range(i - 1, -1, -1):
                if lines[k].startswith("#"):
                    heading = lines[k].lstrip("# ").strip()
                    break
            yield heading, header, rows
            i = j
        else:
            i += 1


class CoverageMatrixAuditTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = MATRIX.read_text(encoding="utf-8")
        cls.tables = list(_section_tables(cls.text))

    def _table(self, heading_part):
        matches = [(header, rows) for heading, header, rows in self.tables if heading_part in heading]
        self.assertEqual(len(matches), 1, f"expected exactly one table for {heading_part!r}, found {len(matches)}")
        return matches[0]

    def _assert_refs_exist(self, rows):
        for row in rows:
            for cell in row:
                for token in sorted(referenced_paths(cell)):
                    self.assertTrue((ROOT / token).is_file(), f"broken reference: {token}")

    def test_reference_extraction_covers_multi_ref_spans(self):
        cell = "`tests/testProductFanout.py; src/factorist/store.py` (see docs/x.md)"
        self.assertEqual(
            referenced_paths(cell),
            {"tests/testProductFanout.py", "src/factorist/store.py", "docs/x.md"},
        )

    def _assert_columns_consistent(self, header, rows):
        width = len(header)
        for row in rows:
            self.assertEqual(len(row), width, row)
            # No empty cells: every row must name code, tests, and status.
            for cell in row:
                self.assertTrue(cell, row)

    def test_original_40_rows_sequential_unique_and_refs_exist(self):
        header, rows = self._table("40-criteria mapping")
        self._assert_columns_consistent(header, rows)
        numbers = [int(r[0]) for r in rows]
        self.assertEqual(numbers, list(range(1, 41)))
        self.assertEqual(len(set(numbers)), 40)
        self._assert_refs_exist(rows)
        # Row 38 (index 38) must point at the AC12 negative traces.
        row38 = rows[37]
        self.assertEqual(row38[0], "38")
        self.assertIn("test_product_negative_traces_ac12.py", " ".join(row38))

    def test_remediation_45_rows_in_issue_order_and_refs_exist(self):
        header, rows = self._table("Remediation mapping")
        self._assert_columns_consistent(header, rows)
        issues = [118, 119, 120, 121, 122, 123, 124, 125, 126, 127, 105, 106, 107, 108, 109]
        expected = [(pos + 1, issue, item) for pos, (issue, item) in enumerate(
            (issue, item) for issue in issues for item in (1, 2, 3))]
        actual = [(int(r[0]), int(r[1].lstrip("#")), int(r[2])) for r in rows]
        self.assertEqual(actual, expected)
        self._assert_refs_exist(rows)

    def test_ac_followup_rows_sequential_and_refs_exist(self):
        header, rows = self._table("P12-AC follow-up mapping")
        self._assert_columns_consistent(header, rows)
        labels = [r[0] for r in rows]
        self.assertEqual(labels, [f"AC{i:02d}" for i in range(1, 13)])
        self._assert_refs_exist(rows)

    def test_d1_d7_rows_exact_and_blocked(self):
        header, rows = self._table("D1-D7 reassessment")
        self._assert_columns_consistent(header, rows)
        self.assertEqual([r[0] for r in rows], [f"D{i}" for i in range(1, 8)])
        for row in rows:
            self.assertIn("BLOCKED", row[-1], row)


if __name__ == "__main__":
    unittest.main()
