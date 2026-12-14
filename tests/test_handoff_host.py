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
        self.assertEqual(
            summary["evidence_sources"],
            ["factorist:attempt-001/artifact/sha256:abc"],
        )

    def test_evidence_is_merged_and_deduplicated(self):
        read_result = {
            "mandatory": {
                "evidence": [{"?source": "source-a"}],
            },
            "supplemental": {
                "evidenceReferences": [
                    {"?source": "source-a"},
                    {"?source": "source-b"},
                ]
            },
        }
        summary = host.resume_summary(read_result)
        self.assertEqual(summary["evidence_sources"], ["source-a", "source-b"])

    def test_omitted_evidence_references_are_an_error(self):
        read_result = {
            "mandatory": {},
            "omissions": {"supplemental": {"evidenceReferences": 1}},
        }
        with self.assertRaises(host.HostError):
            host.resume_summary(read_result)

    def test_other_omissions_do_not_block_the_summary(self):
        read_result = {
            "mandatory": {"objectives": [{"?text": "keep going"}]},
            "omissions": {
                "supplemental": {"evidenceReferences": 0, "observations": 5}
            },
        }
        summary = host.resume_summary(read_result)
        self.assertEqual(summary["objectives"], ["keep going"])

    def test_missing_sections_are_empty(self):
        summary = host.resume_summary({"mandatory": {}})
        self.assertEqual(summary["objectives"], [])
        self.assertEqual(summary["evidence_sources"], [])
        self.assertIsNone(summary["checkpoint"])


class PendingWriteTest(unittest.TestCase):
    def test_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            record = {"command_id": "b-obs-1", "change": {"type": "record_observation"}}
            host.save_pending_write(Path(tmp), record)
            self.assertEqual(host.load_pending_write(Path(tmp)), record)
            host.discard_pending_write(Path(tmp))
            self.assertFalse((Path(tmp) / "pending-write.json").exists())


class AttemptRecordsTest(unittest.TestCase):
    def test_intent_and_outcome_round_trip(self):
        admission = {"resource": "res", "selector": "sel", "account": "acct"}
        with tempfile.TemporaryDirectory() as tmp:
            intent = host.write_intent(Path(tmp), admission)
            self.assertEqual(host.load_intent(Path(tmp)), intent)
            self.assertEqual(host.load_intent(Path(tmp))["state"], "prepared")
            outcome = {
                "attempt_id": intent["attempt_id"],
                "principal": "agent-b",
                "status": "recovered",
            }
            host.record_attempt_outcome(Path(tmp), outcome)
            self.assertEqual(host.load_attempt_outcome(Path(tmp)), outcome)


if __name__ == "__main__":
    unittest.main()
