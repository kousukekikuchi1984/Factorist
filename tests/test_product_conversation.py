import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from factorist.context import ContextService  # noqa: E402
from factorist.conversation import ConversationService  # noqa: E402
from factorist.store import (  # noqa: E402
    NotFound,
    ProposalRejected,
    RequestStore,
    load_mapping,
    resolve_principal,
)

NOW = "2026-01-01T00:00:00Z"
RULE = "The manifest requires full 40/64-character commit identities.\n"
TRIAL_QUESTION = (
    "Our review table is too wide. Can we save just the first 12 "
    "characters of each commit in the manifest?"
)
OPS = [
    "create_request",
    "read_request",
    "register_source",
    "initialize_context",
    "retrieve_context",
    "post_message",
    "analyze",
]


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


class FakeAdapter:
    def initialize(self, work_id, title, command_id):
        return {"revision": 1, "generation": 1}

    def read(self, work_id, supplemental_limit=100):
        return {"head": {"revision": 1, "generation": 1}, "mandatory": {}}


class ConversationTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.sources_root = root / "sources"
        self.sources_root.mkdir()
        (self.sources_root / "rule.txt").write_text(RULE, encoding="utf-8")
        self.db = root / "requests.sqlite"
        self.mapping_path = root / "mapping.json"
        self.mapping_path.write_text(
            json.dumps(
                {
                    "principals": [
                        {
                            "external_id": "os:alice",
                            "principal_id": "alice",
                            "kind": "human",
                            "grant_id": "grant-alice",
                            "operations": OPS,
                            "products": ["factorist"],
                            "expires_at": "2030-01-01T00:00:00Z",
                            "revoked": False,
                        },
                        {
                            "external_id": "os:mallory",
                            "principal_id": "mallory",
                            "kind": "human",
                            "grant_id": "grant-mallory",
                            "operations": OPS,
                            "products": ["other"],
                            "expires_at": "2030-01-01T00:00:00Z",
                            "revoked": False,
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        self.store = RequestStore(self.db)
        self.addCleanup(self.store.close)
        self.context = ContextService(self.store, FakeAdapter(), self.sources_root)
        self.conversation = ConversationService(self.store, self.context)

    def actor(self, external="os:alice"):
        return resolve_principal(load_mapping(self.mapping_path), external)

    def create_and_register(self):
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
        self.context.register_source(
            self.actor(),
            "cmd-reg-rule",
            {
                "source_id": "manifest-rule",
                "product_id": "factorist",
                "scope_type": "product",
                "locator": "file:rule.txt",
                "digest": digest(RULE),
                "authority_class": "mandatory",
                "custodian": "workspace-maintainers",
                "supersedes_revision": 0,
            },
            NOW,
        )

    def analyze_trial(self, command_id="cmd-analyze-1"):
        return self.conversation.analyze(
            self.actor(),
            command_id,
            {
                "request_id": "R1",
                "question": TRIAL_QUESTION,
                "participant": "scripted",
            },
            NOW,
        )


class TrialConflictTest(ConversationTestCase):
    def test_trial_request_shows_full_id_conflict_with_cited_rule(self):
        self.create_and_register()
        outcome = self.analyze_trial()
        self.assertFalse(outcome["replayed"])
        proposal = self.conversation.show_proposal(
            self.actor(), outcome["proposal_id"], NOW
        )
        self.assertEqual(proposal["state"], "proposed")
        self.assertEqual(proposal["participant_id"], "scripted")
        claims = proposal["proposal"]["claims"]
        self.assertTrue(
            any(
                "full 40/64-character" in claim["text"]
                and claim["citations"] == [{"source_id": "manifest-rule", "revision": 1}]
                for claim in claims
            ),
            claims,
        )
        proposal_ids = [p["id"] for p in proposal["proposal"]["proposals"]]
        self.assertEqual(
            proposal_ids, ["keep-current-cli", "store-prefixes", "display-summary"]
        )
        store_prefixes = proposal["proposal"]["proposals"][1]
        self.assertTrue(
            any("mandatory" in t for t in store_prefixes["tradeoffs"]),
            store_prefixes,
        )
        # Exact source inspectable from the stored evidence snapshot.
        snapshot = proposal["evidence_snapshot"]
        self.assertEqual(snapshot[0]["source_id"], "manifest-rule")
        self.assertEqual(snapshot[0]["digest"], digest(RULE))
        # Analysis does not mutate the request lifecycle.
        request = self.store.get_request(self.actor(), "R1", NOW)
        self.assertEqual(request["version"], 1)
        self.assertEqual(request["state"], "draft")

    def test_analyze_replay_returns_same_proposal_once(self):
        self.create_and_register()
        first = self.analyze_trial()
        second = self.analyze_trial()
        self.assertTrue(second["replayed"])
        self.assertEqual(second["proposal_id"], first["proposal_id"])
        self.assertEqual(len(self.store.list_proposals(self.actor(), "R1", NOW)), 1)

    def test_looks_fine_message_cannot_approve_or_dispatch(self):
        self.create_and_register()
        self.conversation.post_message(
            self.actor(),
            "cmd-msg-1",
            {"request_id": "R1", "product_id": "factorist", "body": "looks fine"},
            NOW,
        )
        request = self.store.get_request(self.actor(), "R1", NOW)
        self.assertEqual(request["version"], 1)
        self.assertEqual(request["state"], "draft")
        self.assertEqual(self.store.list_proposals(self.actor(), "R1", NOW), [])
        facts = [f["kind"] for f in self.store.list_facts("R1")]
        self.assertNotIn("proposal_recorded", facts)


class RejectionTest(ConversationTestCase):
    def test_fabricated_citation_rejected_and_nothing_stored(self):
        self.create_and_register()

        class BadParticipant:
            participant_id = "bad"

            def analyze(self, bundle):
                return {
                    "claims": [
                        {
                            "text": "Invented rule.",
                            "citations": [{"source_id": "ghost", "revision": 9}],
                        }
                    ],
                    "uncertainties": [],
                    "impacts": [],
                    "proposals": [],
                    "open_questions": [],
                }

        self.conversation.register_participant("bad", BadParticipant())
        with self.assertRaises(ProposalRejected):
            self.conversation.analyze(
                self.actor(),
                "cmd-bad-1",
                {
                    "request_id": "R1",
                    "question": TRIAL_QUESTION,
                    "participant": "bad",
                },
                NOW,
            )
        self.assertEqual(self.store.list_proposals(self.actor(), "R1", NOW), [])

    def test_state_mutating_output_rejected(self):
        self.create_and_register()

        class PushyParticipant:
            participant_id = "pushy"

            def analyze(self, bundle):
                return {
                    "claims": [],
                    "uncertainties": [],
                    "impacts": [],
                    "proposals": [],
                    "open_questions": [],
                    "approve": True,
                }

        self.conversation.register_participant("pushy", PushyParticipant())
        with self.assertRaises(ProposalRejected):
            self.conversation.analyze(
                self.actor(),
                "cmd-pushy-1",
                {
                    "request_id": "R1",
                    "question": TRIAL_QUESTION,
                    "participant": "pushy",
                },
                NOW,
            )
        self.assertEqual(self.store.list_proposals(self.actor(), "R1", NOW), [])

    def test_missing_evidence_shows_unresolved_question(self):
        self.create_and_register()
        (self.sources_root / "rule.txt").unlink()
        outcome = self.analyze_trial()
        proposal = self.conversation.show_proposal(
            self.actor(), outcome["proposal_id"], NOW
        )["proposal"]
        self.assertTrue(proposal["open_questions"], proposal)
        self.assertTrue(
            any("blocked" in u.lower() for u in proposal["uncertainties"]),
            proposal["uncertainties"],
        )
        self.assertTrue(
            any("governing" in q.lower() or "restore" in q.lower()
                for q in proposal["open_questions"]),
            proposal["open_questions"],
        )

    def test_foreign_principal_analyze_gets_no_content(self):
        self.create_and_register()
        with self.assertRaises(NotFound) as ctx:
            self.conversation.analyze(
                self.actor("os:mallory"),
                "cmd-foreign",
                {
                    "request_id": "R1",
                    "question": TRIAL_QUESTION,
                    "participant": "scripted",
                },
                NOW,
            )
        self.assertNotIn("full 40/64", ctx.exception.detail)
        self.assertNotIn(digest(RULE), ctx.exception.detail)


class CliConversationTest(ConversationTestCase):
    def run_cli(self, *args, stdin=None):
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
                "--sources-root",
                str(self.sources_root),
                *args,
            ],
            capture_output=True,
            text=True,
            env=env,
            input=stdin,
        )

    def test_cli_converse_trial_and_looks_fine_changes_nothing(self):
        self.create_and_register()
        result = self.run_cli(
            "--external-id", "os:alice",
            "converse",
            "--request-id", "R1",
            "--product", "factorist",
            stdin=(
                "ask Can we save just the first 12 characters of each commit?\n"
                "looks fine\n"
                "exit\n"
            ),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        lines = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
        proposal_lines = [doc for doc in lines if "proposal_id" in doc]
        self.assertEqual(len(proposal_lines), 1)
        proposal = proposal_lines[0]["proposal"]
        self.assertTrue(
            any("full 40/64-character" in c["text"] for c in proposal["claims"]),
            proposal,
        )
        # "looks fine" was recorded as a message only.
        request = self.store.get_request(self.actor(), "R1", NOW)
        self.assertEqual(request["version"], 1)
        self.assertEqual(request["state"], "draft")
        bodies = [m["body"] for m in self.store.list_messages(self.actor(), "R1", NOW)]
        self.assertIn("looks fine", bodies)

    def test_cli_has_no_approve_subcommand(self):
        result = self.run_cli(
            "--external-id", "os:alice",
            "approve",
            "--request-id", "R1",
        )
        self.assertNotEqual(result.returncode, 0)


class SchemaV3MigrationTest(ConversationTestCase):
    def test_v2_store_migrates_to_v3(self):
        self.store.close()
        raw = __import__("sqlite3").connect(self.db)
        raw.execute("DROP TABLE proposals")
        raw.execute("DROP TABLE messages")
        raw.execute("PRAGMA user_version=2")
        raw.commit()
        raw.close()
        reopened = RequestStore(self.db)
        import sqlite3 as _sq

        version = reopened._conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(version, 3)
        reopened.close()
        self.store = RequestStore(self.db)
        self.addCleanup(self.store.close)


if __name__ == "__main__":
    unittest.main()
