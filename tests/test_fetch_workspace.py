import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import fetch_workspace  # noqa: E402

MANIFEST = ROOT / "workspace" / "manifest.json"


def write_manifest(directory, mutate):
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    mutate(data)
    path = Path(directory) / "manifest.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


class FetchPreflightTest(unittest.TestCase):
    """Offline tests: every case must be rejected before any fetch."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def test_dirty_destination_left_untouched(self):
        dest = self.base / "ws"
        dest.mkdir()
        keep = dest / "keep-untracked.txt"
        keep.write_text("do not touch\n", encoding="utf-8")
        rc = fetch_workspace.main([str(dest), "--manifest", str(MANIFEST)])
        self.assertEqual(rc, 1)
        self.assertEqual(keep.read_text(encoding="utf-8"), "do not touch\n")
        self.assertFalse((dest / "sources").exists())

    def test_existing_checkout_destination_left_untouched(self):
        dest = self.base / "existing-checkout"
        dest.mkdir()
        subprocess_file = dest / "README.md"
        subprocess_file.write_text("existing checkout\n", encoding="utf-8")
        rc = fetch_workspace.main(
            [str(dest), "--manifest", str(MANIFEST), "--component", "Allocist"]
        )
        self.assertEqual(rc, 1)
        self.assertEqual(subprocess_file.read_text(encoding="utf-8"), "existing checkout\n")

    def test_unknown_component_rejected_before_creating_dest(self):
        dest = self.base / "ws"
        rc = fetch_workspace.main(
            [str(dest), "--manifest", str(MANIFEST), "--component", "Nope"]
        )
        self.assertEqual(rc, 1)
        self.assertFalse(dest.exists())

    def test_disallowed_source_rejected(self):
        def mutate(data):
            for component in data["components"]:
                if component["name"] == "Allocist":
                    component["source_url"] = "https://github.com/example/Allocist"

        manifest = write_manifest(self.base, mutate)
        dest = self.base / "ws"
        rc = fetch_workspace.main(
            [str(dest), "--manifest", str(manifest), "--component", "Allocist"]
        )
        self.assertEqual(rc, 1)
        self.assertFalse(dest.exists())

    def test_mutable_commit_reference_rejected(self):
        def mutate(data):
            data["components"][1]["commit"] = "main"

        manifest = write_manifest(self.base, mutate)
        dest = self.base / "ws"
        rc = fetch_workspace.main([str(dest), "--manifest", str(manifest)])
        self.assertEqual(rc, 1)
        self.assertFalse(dest.exists())

    def test_wrong_length_commit_rejected(self):
        def mutate(data):
            # Delegist is sha256; a 40-char ID must be rejected.
            data["components"][0]["commit"] = "a" * 40

        manifest = write_manifest(self.base, mutate)
        dest = self.base / "ws"
        rc = fetch_workspace.main([str(dest), "--manifest", str(manifest)])
        self.assertEqual(rc, 1)
        self.assertFalse(dest.exists())

    def test_destination_file_rejected(self):
        dest = self.base / "a-file"
        dest.write_text("file\n", encoding="utf-8")
        rc = fetch_workspace.main([str(dest), "--manifest", str(MANIFEST)])
        self.assertEqual(rc, 1)
        self.assertEqual(dest.read_text(encoding="utf-8"), "file\n")


if __name__ == "__main__":
    unittest.main()
