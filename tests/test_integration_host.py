import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

import integration_host as host  # noqa: E402


class HostUnitTest(unittest.TestCase):
    def test_sha256_known_vector(self):
        self.assertEqual(
            host.sha256_hex(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
        )

    def test_verdict_is_independent_of_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp) / "greeting.txt"
            artifact.write_text(host.EXPECTED_TEXT, encoding="utf-8")
            self.assertEqual(host.independent_verdict(artifact, host.EXPECTED_TEXT)["verdict"], "pass")
            artifact.write_text("wrong\n", encoding="utf-8")
            verdict = host.independent_verdict(artifact, host.EXPECTED_TEXT)
            self.assertEqual(verdict["verdict"], "fail")
            self.assertEqual(verdict["sha256"], host.artifact_digest(artifact))

    def test_missing_artifact_fails_verdict(self):
        with tempfile.TemporaryDirectory() as tmp:
            verdict = host.independent_verdict(Path(tmp) / "absent.txt", host.EXPECTED_TEXT)
            self.assertEqual(verdict["verdict"], "fail")

    def test_admission_accepts_fixture_binding(self):
        data = json.loads((ROOT / "tests/fixtures/allocist-selected.input.json").read_text())
        decision = {
            "outcome": {
                "kind": "Selected",
                "binding": {
                    "resource": "A",
                    "agent": "agent1",
                    "model": "m",
                    "selector": "demo/m",
                    "provider": "vendor",
                    "account": "acct",
                    "profile": "isolated",
                },
            }
        }
        admission = host.admit(decision, data)
        self.assertTrue(admission["admitted"])
        self.assertEqual(admission["launcher_agent"], "codex")
        self.assertEqual(admission["selector"], "demo/m")

    def test_admission_rejects_deferred_and_unadvertised_selector(self):
        data = json.loads((ROOT / "tests/fixtures/allocist-selected.input.json").read_text())
        with self.assertRaises(host.HostError):
            host.admit({"outcome": {"kind": "Deferred"}}, data)
        decision = {
            "outcome": {
                "kind": "Selected",
                "binding": {
                    "resource": "A",
                    "agent": "agent1",
                    "model": "m",
                    "selector": "demo/other",
                    "provider": "vendor",
                    "account": "acct",
                    "profile": "isolated",
                },
            }
        }
        with self.assertRaises(host.HostError):
            host.admit(decision, data)

    def test_mock_peer_reports_pinned_version_and_compiles(self):
        with tempfile.TemporaryDirectory() as tmp:
            peer = host.write_mock_peer(Path(tmp) / "codex-acp", Path(tmp) / "launches.jsonl")
            compile(peer.read_text(), str(peer), "exec")
            out = subprocess.run([str(peer), "--version"], capture_output=True, text=True)
            self.assertEqual(out.stdout.strip(), host.ADAPTER_VERSION)

    def test_allocist_fixture_shape(self):
        data = json.loads((ROOT / "tests/fixtures/allocist-selected.input.json").read_text())
        self.assertEqual(data["snapshot_id"], "factorist-f05")
        self.assertEqual(data["task"]["id"], "factorist-f05")
        advertised = data["state"]["resources"]["A"]["discovery"]["value"]["advertised"]
        self.assertIn("demo/m", advertised)


if __name__ == "__main__":
    unittest.main()
