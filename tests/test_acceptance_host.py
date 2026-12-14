import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

import integration_host as host  # noqa: E402


class AcceptanceDecisionTest(unittest.TestCase):
    def test_completed_pass_and_good_evidence_accepts(self):
        result = host.acceptance_decision("completed", {"verdict": "pass"}, True)
        self.assertTrue(result["accepted"])

    def test_completed_but_missing_edit_verdict_fail_rejects(self):
        result = host.acceptance_decision("completed", {"verdict": "fail"}, True)
        self.assertFalse(result["accepted"])
        self.assertTrue(any("fail" in r for r in result["reasons"]))

    def test_inconclusive_is_distinct_from_success(self):
        result = host.acceptance_decision("completed", {"verdict": "inconclusive"}, True)
        self.assertFalse(result["accepted"])
        self.assertTrue(any("inconclusive" in r for r in result["reasons"]))

    def test_non_completed_execution_rejects_even_with_passing_artifact(self):
        result = host.acceptance_decision("failed", {"verdict": "pass"}, True)
        self.assertFalse(result["accepted"])

    def test_bad_evidence_rejects(self):
        result = host.acceptance_decision("completed", {"verdict": "pass"}, False)
        self.assertFalse(result["accepted"])

    def test_publication_blocked_rejects(self):
        result = host.acceptance_decision(
            "completed", {"verdict": "pass"}, True, publication_blocked=True
        )
        self.assertFalse(result["accepted"])


class EvidenceTest(unittest.TestCase):
    def test_parse_and_verify_digest(self):
        digest = host.sha256_hex(host.EXPECTED_TEXT.encode())
        source = f"factorist:attempt-001/artifact/sha256:{digest}"
        self.assertEqual(host.parse_evidence_digest(source), digest)
        self.assertIsNone(host.verify_evidence_source(source, digest))

    def test_substituted_digest_detected(self):
        wrong = host.sha256_hex(host.WRONG_TEXT.encode())
        source = f"factorist:attempt-001/artifact/sha256:{wrong}"
        reason = host.verify_evidence_source(
            source, host.sha256_hex(host.EXPECTED_TEXT.encode())
        )
        self.assertIn("substitution", reason)

    def test_source_without_digest_rejected(self):
        self.assertIsNotNone(host.verify_evidence_source("factorist:x", "0" * 64))


class SubprocessVerifierTest(unittest.TestCase):
    def test_pass_and_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp) / "greeting.txt"
            artifact.write_text(host.EXPECTED_TEXT, encoding="utf-8")
            self.assertEqual(
                host.verify_artifact_subprocess(artifact, host.EXPECTED_TEXT)["verdict"],
                "pass",
            )
            artifact.write_text(host.WRONG_TEXT, encoding="utf-8")
            self.assertEqual(
                host.verify_artifact_subprocess(artifact, host.EXPECTED_TEXT)["verdict"],
                "fail",
            )

    def test_interrupted_verifier_is_inconclusive(self):
        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp) / "greeting.txt"
            artifact.write_text(host.EXPECTED_TEXT, encoding="utf-8")
            verdict = host.verify_artifact_subprocess(
                artifact, host.EXPECTED_TEXT, timeout=1, delay=30
            )
            self.assertEqual(verdict["verdict"], "inconclusive")


if __name__ == "__main__":
    unittest.main()
