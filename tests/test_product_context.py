import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from factorist.context import ContextService  # noqa: E402
from factorist.contextist_adapter import ContextistAdapterError  # noqa: E402
from factorist.store import (  # noqa: E402
    ChangedPayload,
    Forbidden,
    InvalidPayload,
    NotFound,
    RequestStore,
    SchemaIncompatible,
    StaleVersion,
    load_mapping,
    resolve_principal,
)

NOW = "2026-01-01T00:00:00Z"
RULE_V1 = "The manifest requires full 40/64-character commit identities.\n"
RULE_V2 = "The manifest requires full 40/64-character commit identities (clarified).\n"
NOTES = "Validator checks lengths and case for every component.\n"


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


class FakeAdapter:
    def __init__(self):
        self.initialize_calls = []
        self.read_calls = []
        self.fail_read = None

    def initialize(self, work_id, title, command_id):
        self.initialize_calls.append((work_id, title, command_id))
        return {"revision": 1, "generation": 1}

    def read(self, work_id, supplemental_limit=100):
        self.read_calls.append(work_id)
        if self.fail_read is not None:
            raise self.fail_read
        return {
            "head": {"revision": 1, "generation": 1},
            "mandatory": {
                "objectives": [{"?text": "Ship the display summary"}],
                "constraints": [],
                "evidence": [],
                "questions": [],
                "checkpoint": {"?nextStep": "retrieve context"},
            },
        }


def entry(external, principal, products, operations):
    return {
        "external_id": external,
        "principal_id": principal,
        "kind": "human",
        "grant_id": f"grant-{principal}",
        "operations": operations,
        "products": products,
        "expires_at": "2030-01-01T00:00:00Z",
        "revoked": False,
    }


ALL_OPS = [
    "create_request",
    "read_request",
    "register_source",
    "initialize_context",
    "retrieve_context",
]


class ContextTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.sources_root = root / "sources"
        self.sources_root.mkdir()
        (self.sources_root / "rule-v1.txt").write_text(RULE_V1, encoding="utf-8")
        (self.sources_root / "rule-v2.txt").write_text(RULE_V2, encoding="utf-8")
        (self.sources_root / "notes.txt").write_text(NOTES, encoding="utf-8")
        self.db = root / "requests.sqlite"
        self.mapping_path = root / "mapping.json"
        self.write_mapping(
            [
                entry("os:alice", "alice", ["factorist"], ALL_OPS),
                entry("os:mallory", "mallory", ["other"], ALL_OPS),
                entry("os:noread", "noread", ["factorist"], ["create_request"]),
            ]
        )
        self.store = RequestStore(self.db)
        self.addCleanup(self.store.close)
        self.adapter = FakeAdapter()
        self.service = ContextService(self.store, self.adapter, self.sources_root)

    def write_mapping(self, entries):
        self.mapping_path.write_text(
            json.dumps({"principals": entries}), encoding="utf-8"
        )

    def actor(self, external="os:alice"):
        return resolve_principal(load_mapping(self.mapping_path), external)

    def create_request(self):
        return self.store.create_request(
            self.actor(),
            "cmd-create-r1",
            {
                "request_id": "R1",
                "product_id": "factorist",
                "title": "Shorten manifest display",
            },
            NOW,
        )

    def register_rule_v1(self):
        return self.service.register_source(
            self.actor(),
            "cmd-reg-rule-1",
            {
                "source_id": "manifest-rule",
                "product_id": "factorist",
                "scope_type": "product",
                "locator": "file:rule-v1.txt",
                "digest": digest(RULE_V1),
                "authority_class": "mandatory",
                "custodian": "workspace-maintainers",
                "supersedes_revision": 0,
            },
            NOW,
        )

    def initialize(self):
        return self.service.initialize_work_context(
            self.actor(),
            "cmd-init-r1",
            {
                "request_id": "R1",
                "product_id": "factorist",
                "contextist_work_id": "factorist-R1",
                "title": "R1 context",
            },
            NOW,
        )


class RetrieveReadyTest(ContextTestCase):
    def test_retrieve_ready_mandatory_first_with_verified_digests(self):
        self.create_request()
        self.register_rule_v1()
        self.service.register_source(
            self.actor(),
            "cmd-reg-notes-1",
            {
                "source_id": "validator-notes",
                "product_id": "factorist",
                "scope_type": "product",
                "locator": "file:notes.txt",
                "digest": digest(NOTES),
                "authority_class": "specification",
                "custodian": "workspace-maintainers",
                "supersedes_revision": 0,
            },
            NOW,
        )
        link = self.initialize()
        self.assertEqual(link["head_revision"], 1)
        pending = self.store.list_pending_operations()
        self.assertEqual(pending[0]["status"], "delivered")
        self.assertIsNotNone(pending[0]["delivered_at"])

        result = self.service.retrieve_context(self.actor(), "R1", NOW)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["blockers"], [])
        self.assertEqual(
            [c["source_id"] for c in result["citations"]],
            ["manifest-rule", "validator-notes"],
        )
        rule = result["citations"][0]
        self.assertEqual(rule["digest"], digest(RULE_V1))
        self.assertTrue(rule["digest_verified"])
        self.assertIn("full 40/64-character", rule["excerpt"])
        self.assertEqual(result["contextist"]["work_id"], "factorist-R1")
        self.assertEqual(result["access"]["decision"], "allowed")

    def test_initialize_replay_is_idempotent_at_both_layers(self):
        self.create_request()
        first = self.initialize()
        second = self.initialize()
        self.assertTrue(second["replayed"])
        self.assertEqual(second["head_revision"], first["head_revision"])
        # Link-first short-circuit: the adapter was initialized once;
        # the replay is served from the local ledger with no new fact.
        self.assertEqual(len(self.adapter.initialize_calls), 1)
        kinds = [f["kind"] for f in self.store.list_facts("R1")]
        self.assertEqual(kinds.count("context_initialized"), 1)


class SupersessionTest(ContextTestCase):
    def test_current_and_superseded_versions_compare(self):
        self.create_request()
        self.register_rule_v1()
        self.service.register_source(
            self.actor(),
            "cmd-reg-rule-2",
            {
                "source_id": "manifest-rule",
                "product_id": "factorist",
                "scope_type": "product",
                "locator": "file:rule-v2.txt",
                "digest": digest(RULE_V2),
                "authority_class": "mandatory",
                "custodian": "workspace-maintainers",
                "supersedes_revision": 1,
            },
            NOW,
        )
        history = self.store.list_source_history("manifest-rule")
        self.assertEqual([h["revision"] for h in history], [1, 2])
        result = self.service.retrieve_context(self.actor(), "R1", NOW)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(len(result["citations"]), 1)
        self.assertEqual(result["citations"][0]["revision"], 2)
        self.assertIn(
            {"source_id": "manifest-rule", "revision": 1, "reason": "superseded"},
            result["omissions"],
        )

    def test_stale_supersede_rejected_and_replay_safe(self):
        self.create_request()
        self.register_rule_v1()
        stale = {
            "source_id": "manifest-rule",
            "product_id": "factorist",
            "scope_type": "product",
            "locator": "file:rule-v2.txt",
            "digest": digest(RULE_V2),
            "authority_class": "mandatory",
            "custodian": "workspace-maintainers",
            "supersedes_revision": 0,
        }
        with self.assertRaises(StaleVersion) as ctx:
            self.service.register_source(self.actor(), "cmd-reg-rule-2", stale, NOW)
        self.assertEqual(ctx.exception.fields["current_version"], 1)

        replay = self.register_rule_v1()
        self.assertTrue(replay["replayed"])
        changed = dict(stale, supersedes_revision=1, custodian="someone-else")
        with self.assertRaises(ChangedPayload):
            self.service.register_source(
                self.actor(), "cmd-reg-rule-1", changed, NOW
            )


class BlockerTest(ContextTestCase):
    def test_altered_mandatory_source_blocks_visibly(self):
        self.create_request()
        self.register_rule_v1()
        (self.sources_root / "rule-v1.txt").write_text(
            "Altered rule text.\n", encoding="utf-8"
        )
        result = self.service.retrieve_context(self.actor(), "R1", NOW)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["blockers"], ["manifest-rule"])
        self.assertEqual(result["citations"], [])
        self.assertIn(
            {"source_id": "manifest-rule", "revision": 1, "reason": "digest_mismatch"},
            result["omissions"],
        )

    def test_withheld_mandatory_source_blocks_visibly(self):
        self.create_request()
        self.register_rule_v1()
        (self.sources_root / "rule-v1.txt").unlink()
        result = self.service.retrieve_context(self.actor(), "R1", NOW)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["blockers"], ["manifest-rule"])
        self.assertIn(
            {"source_id": "manifest-rule", "revision": 1, "reason": "missing"},
            result["omissions"],
        )

    def test_missing_optional_source_does_not_block(self):
        self.create_request()
        self.service.register_source(
            self.actor(),
            "cmd-reg-notes-1",
            {
                "source_id": "validator-notes",
                "product_id": "factorist",
                "scope_type": "product",
                "locator": "file:notes.txt",
                "digest": digest(NOTES),
                "authority_class": "specification",
                "custodian": "workspace-maintainers",
                "supersedes_revision": 0,
            },
            NOW,
        )
        (self.sources_root / "notes.txt").unlink()
        result = self.service.retrieve_context(self.actor(), "R1", NOW)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["citations"], [])
        self.assertIn(
            {"source_id": "validator-notes", "revision": 1, "reason": "missing"},
            result["omissions"],
        )

    def test_future_effective_mandatory_revision_blocks_visibly(self):
        self.create_request()
        self.register_rule_v1()
        self.service.register_source(
            self.actor(),
            "cmd-reg-rule-2",
            {
                "source_id": "manifest-rule",
                "product_id": "factorist",
                "scope_type": "product",
                "locator": "file:rule-v2.txt",
                "digest": digest(RULE_V2),
                "authority_class": "mandatory",
                "custodian": "workspace-maintainers",
                "effective_from": "2027-01-01T00:00:00Z",
                "supersedes_revision": 1,
            },
            NOW,
        )
        result = self.service.retrieve_context(self.actor(), "R1", NOW)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["blockers"], ["manifest-rule"])
        self.assertIn(
            {"source_id": "manifest-rule", "revision": 2, "reason": "not_yet_effective"},
            result["omissions"],
        )
        self.assertIn(
            {"source_id": "manifest-rule", "revision": 1, "reason": "superseded"},
            result["omissions"],
        )

    def test_contextist_unavailable_blocks_with_reason_code(self):
        self.create_request()
        self.initialize()
        self.adapter.fail_read = ContextistAdapterError("busy", "store busy")
        result = self.service.retrieve_context(self.actor(), "R1", NOW)
        self.assertEqual(result["status"], "blocked")
        self.assertIn("contextist:factorist-R1", result["blockers"])
        self.assertIn(
            {
                "source_id": "contextist:factorist-R1",
                "revision": 1,
                "reason": "unavailable:busy",
            },
            result["omissions"],
        )

    def test_symlink_escape_is_rejected(self):
        self.create_request()
        outside = Path(self.tmp.name) / "outside.txt"
        outside.write_text("secret outside root\n", encoding="utf-8")
        (self.sources_root / "link.txt").symlink_to(outside)
        self.service.register_source(
            self.actor(),
            "cmd-reg-link",
            {
                "source_id": "linked-rule",
                "product_id": "factorist",
                "scope_type": "product",
                "locator": "file:link.txt",
                "digest": digest("secret outside root\n"),
                "authority_class": "mandatory",
                "custodian": "workspace-maintainers",
                "supersedes_revision": 0,
            },
            NOW,
        )
        result = self.service.retrieve_context(self.actor(), "R1", NOW)
        self.assertEqual(result["status"], "blocked")
        self.assertIn(
            {
                "source_id": "linked-rule",
                "revision": 1,
                "reason": "locator_outside_root",
            },
            result["omissions"],
        )
        self.assertNotIn("secret outside", json.dumps(result))

    def test_bad_digest_registration_rejected(self):
        self.create_request()
        with self.assertRaises(InvalidPayload):
            self.service.register_source(
                self.actor(),
                "cmd-bad",
                {
                    "source_id": "bad",
                    "product_id": "factorist",
                    "scope_type": "product",
                    "locator": "file:rule-v1.txt",
                    "digest": "abc123",
                    "authority_class": "mandatory",
                    "custodian": "x",
                    "supersedes_revision": 0,
                },
                NOW,
            )


class ForeignPrincipalTest(ContextTestCase):
    def test_foreign_principal_gets_neither_content_nor_excerpt(self):
        self.create_request()
        self.register_rule_v1()
        with self.assertRaises(NotFound) as ctx:
            self.service.retrieve_context(self.actor("os:mallory"), "R1", NOW)
        rendered = json.dumps({"detail": ctx.exception.detail, "fields": ctx.exception.fields})
        self.assertNotIn("full 40/64-character", rendered)
        self.assertNotIn(digest(RULE_V1), rendered)
        self.assertNotIn("manifest-rule", rendered)

    def test_actor_without_retrieve_operation_forbidden(self):
        self.create_request()
        with self.assertRaises(Forbidden):
            self.service.retrieve_context(self.actor("os:noread"), "R1", NOW)

    def test_initialize_missing_request_never_calls_adapter(self):
        with self.assertRaises(NotFound):
            self.service.initialize_work_context(
                self.actor(),
                "cmd-init-x",
                {
                    "request_id": "R404",
                    "product_id": "factorist",
                    "contextist_work_id": "factorist-R404",
                    "title": "missing",
                },
                NOW,
            )
        self.assertEqual(self.adapter.initialize_calls, [])


class ProductSeparationTest(ContextTestCase):
    def test_source_chains_are_per_product(self):
        self.create_request()
        self.register_rule_v1()
        bob = {
            "external_id": "os:bob",
            "principal_id": "bob",
            "kind": "human",
            "grant_id": "grant-bob",
            "operations": ALL_OPS,
            "products": ["other"],
            "expires_at": "2030-01-01T00:00:00Z",
            "revoked": False,
        }
        self.write_mapping(
            [entry("os:alice", "alice", ["factorist"], ALL_OPS), bob]
        )
        self.service.register_source(
            self.actor("os:bob"),
            "cmd-bob-reg-1",
            {
                "source_id": "manifest-rule",
                "product_id": "other",
                "scope_type": "product",
                "locator": "file:rule-v2.txt",
                "digest": digest(RULE_V2),
                "authority_class": "mandatory",
                "custodian": "other-team",
                "supersedes_revision": 0,
            },
            NOW,
        )
        self.service.register_source(
            self.actor("os:bob"),
            "cmd-bob-reg-2",
            {
                "source_id": "manifest-rule",
                "product_id": "other",
                "scope_type": "product",
                "locator": "file:rule-v1.txt",
                "digest": digest(RULE_V1),
                "authority_class": "mandatory",
                "custodian": "other-team",
                "supersedes_revision": 1,
            },
            NOW,
        )
        # Bob's chain neither hides nor supersedes Alice's mandatory rule.
        result = self.service.retrieve_context(self.actor(), "R1", NOW)
        self.assertEqual(result["status"], "ready")
        self.assertEqual([c["revision"] for c in result["citations"]], [1])
        self.assertEqual(result["citations"][0]["digest"], digest(RULE_V1))

    def test_cross_kind_command_reuse_rejected(self):
        self.create_request()
        with self.assertRaises(ChangedPayload):
            self.service.register_source(
                self.actor(),
                "cmd-create-r1",
                {
                    "source_id": "manifest-rule",
                    "product_id": "factorist",
                    "scope_type": "product",
                    "locator": "file:rule-v1.txt",
                    "digest": digest(RULE_V1),
                    "authority_class": "mandatory",
                    "custodian": "workspace-maintainers",
                    "supersedes_revision": 0,
                },
                NOW,
            )

    def test_work_scope_rules(self):
        self.create_request()
        self.store.create_request(
            self.actor(),
            "cmd-create-r2",
            {"request_id": "R2", "product_id": "factorist", "title": "Other"},
            NOW,
        )
        with self.assertRaises(InvalidPayload):
            self.service.register_source(
                self.actor(),
                "cmd-work-noscope",
                {
                    "source_id": "work-note",
                    "product_id": "factorist",
                    "scope_type": "work",
                    "locator": "file:notes.txt",
                    "digest": digest(NOTES),
                    "authority_class": "observation",
                    "custodian": "x",
                    "supersedes_revision": 0,
                },
                NOW,
            )
        with self.assertRaises(InvalidPayload):
            self.service.register_source(
                self.actor(),
                "cmd-org-scope",
                {
                    "source_id": "org-rule",
                    "product_id": "factorist",
                    "scope_type": "organization",
                    "scope_id": "organization",
                    "locator": "file:notes.txt",
                    "digest": digest(NOTES),
                    "authority_class": "mandatory",
                    "custodian": "x",
                    "supersedes_revision": 0,
                },
                NOW,
            )
        self.service.register_source(
            self.actor(),
            "cmd-work-r2",
            {
                "source_id": "r2-note",
                "product_id": "factorist",
                "scope_type": "work",
                "scope_id": "R2",
                "locator": "file:notes.txt",
                "digest": digest(NOTES),
                "authority_class": "observation",
                "custodian": "x",
                "supersedes_revision": 0,
            },
            NOW,
        )
        r1 = self.service.retrieve_context(self.actor(), "R1", NOW)
        r2 = self.service.retrieve_context(self.actor(), "R2", NOW)
        self.assertNotIn("r2-note", [c["source_id"] for c in r1["citations"]])
        self.assertIn("r2-note", [c["source_id"] for c in r2["citations"]])


class MigrationTest(ContextTestCase):
    def test_v1_store_migrates_and_future_version_refused(self):
        self.store.create_request(
            self.actor(),
            "cmd-create-r1",
            {
                "request_id": "R1",
                "product_id": "factorist",
                "title": "Shorten manifest display",
            },
            NOW,
        )
        self.store.close()
        raw = __import__("sqlite3").connect(self.db)
        raw.execute("ALTER TABLE pending_operations DROP COLUMN delivered_at")
        raw.execute("PRAGMA user_version=1")
        raw.commit()
        raw.close()
        reopened = RequestStore(self.db)
        self.assertEqual(len(reopened.list_pending_operations()), 1)
        reopened.close()
        raw = __import__("sqlite3").connect(self.db)
        self.assertEqual(raw.execute("PRAGMA user_version").fetchone()[0], 22)
        raw.execute("PRAGMA user_version=99")
        raw.commit()
        raw.close()
        with self.assertRaises(SchemaIncompatible):
            RequestStore(self.db)


class CliRegisterSourceTest(ContextTestCase):
    def run_cli(self, *args):
        import os
        import subprocess

        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "src")
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "factorist",
                "--db",
                str(self.db),
                "--mapping",
                str(self.mapping_path),
                *args,
            ],
            capture_output=True,
            text=True,
            env=env,
        )

    def test_cli_register_source_and_unconfigured_retrieve(self):
        registered = self.run_cli(
            "--external-id", "os:alice",
            "register-source",
            "--command-id", "cmd-reg-rule-1",
            "--source-id", "manifest-rule",
            "--product", "factorist",
            "--scope-type", "product",
            "--locator", "file:rule-v1.txt",
            "--digest", digest(RULE_V1),
            "--authority", "mandatory",
            "--custodian", "workspace-maintainers",
        )
        self.assertEqual(registered.returncode, 0, registered.stdout + registered.stderr)
        doc = json.loads(registered.stdout)
        self.assertTrue(doc["ok"])
        self.assertEqual(doc["revision"], 1)

        retrieve = self.run_cli(
            "--external-id", "os:alice",
            "retrieve-context",
            "--request-id", "R1",
        )
        # No such request in this store: uniform not-found (no adapter
        # configuration is required to learn that).
        self.assertEqual(retrieve.returncode, 2)
        self.assertEqual(json.loads(retrieve.stdout)["code"], "not_found")


if __name__ == "__main__":
    unittest.main()
