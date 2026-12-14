import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from validate_manifest import validate  # noqa: E402

MANIFEST = ROOT / "workspace" / "manifest.json"


def load():
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


class ManifestTest(unittest.TestCase):
    def test_real_manifest_is_valid(self):
        self.assertEqual(validate(load()), [])

    def test_real_manifest_pins_the_three_candidates(self):
        data = load()
        self.assertEqual(data["combination"]["status"], "candidate")
        self.assertNotIn("verification_evidence", data["combination"])
        by_name = {c["name"]: c for c in data["components"]}
        self.assertEqual(set(by_name), {"Delegist", "Allocist", "Contextist"})
        self.assertEqual(by_name["Allocist"]["object_format"], "sha1")
        self.assertEqual(len(by_name["Allocist"]["commit"]), 40)
        self.assertEqual(by_name["Contextist"]["object_format"], "sha1")
        self.assertEqual(len(by_name["Contextist"]["commit"]), 40)
        self.assertEqual(by_name["Delegist"]["object_format"], "sha256")
        self.assertEqual(len(by_name["Delegist"]["commit"]), 64)

    def assert_rejected(self, mutate, fragment_hint=None):
        data = load()
        mutate(data)
        errors = validate(data)
        self.assertTrue(errors, f"expected rejection, got valid manifest: {data}")
        if fragment_hint:
            self.assertTrue(
                any(fragment_hint in e for e in errors),
                f"expected an error containing {fragment_hint!r}, got {errors}",
            )

    def test_wrong_sha_lengths_rejected(self):
        self.assert_rejected(
            lambda d: d["components"][0].update(commit="a" * 40), "does not match"
        )  # Delegist is sha256 but given a 40-char ID
        self.assert_rejected(
            lambda d: d["components"][1].update(commit="b" * 64), "does not match"
        )  # Allocist is sha1 but given a 64-char ID
        self.assert_rejected(
            lambda d: d["components"][1].update(commit="a" * 39), "does not match"
        )

    def test_non_hex_and_uppercase_rejected(self):
        self.assert_rejected(
            lambda d: d["components"][1].update(commit="g" * 40), "lowercase hex"
        )
        self.assert_rejected(
            lambda d: d["components"][1].update(
                commit=d["components"][1]["commit"].upper()
            ),
            "lowercase hex",
        )

    def test_mutable_branch_reference_rejected(self):
        self.assert_rejected(
            lambda d: d["components"][1].update(commit="main"), "lowercase hex"
        )
        self.assert_rejected(
            lambda d: d["components"][1].update(branch="main"), "mutable reference"
        )
        self.assert_rejected(
            lambda d: d["components"][1].update(ref="main"), "mutable reference"
        )

    def test_unknown_object_format_rejected(self):
        self.assert_rejected(
            lambda d: d["components"][1].update(object_format="sha512"),
            "object_format",
        )

    def test_missing_required_fields_rejected(self):
        required = [
            "name",
            "source_url",
            "object_format",
            "commit",
            "contract_locations",
            "required_capabilities",
            "tool_versions",
            "specification_links",
        ]
        for field in required:
            with self.subTest(field=field):
                self.assert_rejected(
                    lambda d, f=field: d["components"][1].pop(f), "missing required"
                )
        self.assert_rejected(lambda d: d.pop("components"), "missing required")
        self.assert_rejected(lambda d: d.pop("combination"), "missing required")

    def test_duplicates_rejected(self):
        self.assert_rejected(
            lambda d: d["components"].append(copy.deepcopy(d["components"][0])),
            "duplicate",
        )
        self.assert_rejected(
            lambda d: d["components"][1].update(
                source_url=d["components"][0]["source_url"]
            ),
            "duplicate",
        )
        self.assert_rejected(
            lambda d: d["components"][1].update(name="Delegist"), "duplicate"
        )

    def test_empty_and_malformed_fields_rejected(self):
        self.assert_rejected(
            lambda d: d["components"][1].update(required_capabilities=[]),
            "required_capabilities",
        )
        self.assert_rejected(
            lambda d: d["components"][1].update(tool_versions={}), "tool_versions"
        )
        self.assert_rejected(
            lambda d: d["components"][1].update(tool_versions={"git": "2.54.0"}),
            "must include 'rust'",
        )
        self.assert_rejected(
            lambda d: d["components"][1].update(source_url=""), "source_url"
        )
        self.assert_rejected(
            lambda d: d["components"][1].update(specification_links=["docs/x.md"]),
            "https",
        )

    def test_candidate_verified_distinction_enforced(self):
        self.assert_rejected(
            lambda d: d["combination"].update(status="verified"),
            "verification_evidence",
        )
        self.assert_rejected(
            lambda d: d["combination"].update(
                status="candidate", verification_evidence=["run 123"]
            ),
            "must not claim",
        )
        # A verified combination with evidence is accepted by the validator.
        data = load()
        data["combination"] = {
            "status": "verified",
            "verification_evidence": ["integration run evidence"],
        }
        self.assertEqual(validate(data), [])

    def test_unknown_fields_rejected(self):
        self.assert_rejected(
            lambda d: d["components"][1].update(notes="typo field"), "unknown fields"
        )
        self.assert_rejected(lambda d: d.update(extra=True), "unknown top-level")


if __name__ == "__main__":
    unittest.main()
