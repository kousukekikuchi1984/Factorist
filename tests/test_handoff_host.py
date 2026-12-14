import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

import integration_host as host  # noqa: E402


class ResumeSummaryTest(unittest.TestCase):
    def test_extracts_mandatory_context(self):
        read_result = {
            "head": {"revision": 5, "generation": 1},
            "mandatory": {
                "objectives": [{"?text": "keep the artifact verified"}],
                "constraints": [{"?text": "offline only"}],
                "evidence": [],
                "questions": [{"?text": "which verifier runs first?"}],
                "checkpoint": {"?nextStep": "record the verdict"},
            },
            "supplemental": {
                "evidenceReferences": [
                    {"?source": "factorist:attempt-001/artifact/sha256:abc"}
                ]
            },
        }
        summary = host.resume_summary(read_result)
        self.assertEqual(summary["objectives"], ["keep the artifact verified"])
        self.assertEqual(summary["constraints"], ["offline only"])
        self.assertEqual(summary["open_questions"], ["which verifier runs first?"])
        self.assertEqual(summary["checkpoint"], "record the verdict")
        self.assertEqual(summary["head"]["revision"], 5)

    def test_missing_sections_are_empty(self):
        summary = host.resume_summary({"mandatory": {}})
        self.assertEqual(summary["objectives"], [])
        self.assertIsNone(summary["checkpoint"])


class PendingWriteTest(unittest.TestCase):
    def test_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            record = {"command_id": "b-obs-1", "change": {"type": "record_observation"}}
            host.save_pending_write(Path(tmp), record)
            self.assertEqual(host.load_pending_write(Path(tmp)), record)


if __name__ == "__main__":
    unittest.main()
