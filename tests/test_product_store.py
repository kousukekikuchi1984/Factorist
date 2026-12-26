import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from factorist.store import (  # noqa: E402
    ChangedPayload,
    Forbidden,
    GrantExpired,
    GrantRevoked,
    InvalidPayload,
    NotFound,
    RequestStore,
    SchemaIncompatible,
    StaleVersion,
    UnknownPrincipal,
    load_mapping,
    resolve_principal,
)

NOW = "2026-01-01T00:00:00Z"
PAYLOAD = {
    "request_id": "R1",
    "product_id": "factorist",
    "title": "Shorten manifest display",
}


def bob_entry():
    return {
        "external_id": "os:bob",
        "principal_id": "bob",
        "kind": "agent",
        "grant_id": "grant-bob-1",
        "operations": ["create_request", "read_request"],
        "products": ["factorist", "other-product"],
        "expires_at": "2030-01-01T00:00:00Z",
        "revoked": False,
    }


def mapping_entries(**overrides):
    entry = {
        "external_id": "os:alice",
        "principal_id": "alice",
        "kind": "human",
        "grant_id": "grant-alice-1",
        "operations": ["create_request", "read_request"],
        "products": ["factorist"],
        "expires_at": "2030-01-01T00:00:00Z",
        "revoked": False,
    }
    entry.update(overrides)
    return [entry]


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "requests.sqlite"
        self.mapping_path = Path(self.tmp.name) / "mapping.json"
        self.write_mapping()

    def write_mapping(self, entries=None):
        self.mapping_path.write_text(
            json.dumps({"principals": entries or mapping_entries()}),
            encoding="utf-8",
        )

    def actor(self, external_id="os:alice"):
        return resolve_principal(load_mapping(self.mapping_path), external_id)

    def open_store(self, **kwargs):
        store = RequestStore(self.db, **kwargs)
        self.addCleanup(store.close)
        return store


class CreateAndRestartTest(StoreTestCase):
    def test_create_and_restart_compare_ids_and_versions(self):
        store = self.open_store()
        outcome = store.create_request(
            self.actor(), "cmd-1", dict(PAYLOAD), NOW, reason="trial request"
        )
        self.assertEqual(outcome["request_id"], "R1")
        self.assertEqual(outcome["version"], 1)
        self.assertFalse(outcome["replayed"])
        first_sequence = outcome["sequence"]
        store.close()

        reopened = self.open_store()
        read_back = reopened.get_request(self.actor(), "R1", NOW)
        self.assertEqual(read_back["request_id"], "R1")
        self.assertEqual(read_back["version"], 1)
        self.assertEqual(read_back["sequence"], first_sequence)
        self.assertEqual(read_back["head_sequence"], first_sequence)
        self.assertEqual(read_back["title"], PAYLOAD["title"])
        facts = reopened.list_facts("R1")
        self.assertEqual(len(facts), 1)
        self.assertEqual(facts[0]["actor_id"], "alice")
        self.assertEqual(facts[0]["actor_kind"], "human")
        self.assertEqual(facts[0]["reason"], "trial request")
        self.assertEqual(facts[0]["grant_id"], "grant-alice-1")
        pending = reopened.list_pending_operations()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["status"], "pending")
        self.assertEqual(pending[0]["request_id"], "R1")

    def test_replay_same_command_twice_observes_one_mutation(self):
        store = self.open_store()
        first = store.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)
        second = store.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)
        self.assertTrue(second["replayed"])
        self.assertEqual(second["sequence"], first["sequence"])
        self.assertEqual(second["version"], 1)
        self.assertEqual(len(store.list_facts()), 1)
        self.assertEqual(len(store.list_pending_operations()), 1)

    def test_replay_returns_original_outcome_head(self):
        store = self.open_store()
        first = store.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)
        store.create_request(
            self.actor(),
            "cmd-2",
            dict(PAYLOAD, request_id="R2", title="Second"),
            NOW,
        )
        replayed = store.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)
        self.assertTrue(replayed["replayed"])
        self.assertEqual(replayed["sequence"], first["sequence"])
        # Original outcome, not a live head read.
        self.assertEqual(replayed["head_sequence"], first["sequence"])
        read = store.get_request(self.actor(), "R1", NOW)
        self.assertEqual(read["head_sequence"], first["sequence"] + 1)

    def test_replay_with_different_correlation_returns_original(self):
        store = self.open_store()
        first = store.create_request(
            self.actor(), "cmd-1", dict(PAYLOAD), NOW, correlation_id="corr-1"
        )
        replayed = store.create_request(
            self.actor(), "cmd-1", dict(PAYLOAD), NOW, correlation_id="corr-2"
        )
        self.assertTrue(replayed["replayed"])
        self.assertEqual(replayed["sequence"], first["sequence"])
        self.assertEqual(store.list_facts()[0]["correlation_id"], "corr-1")

    def test_cross_principal_same_command_id_is_isolated(self):
        self.write_mapping(mapping_entries() + [bob_entry()])
        store = self.open_store()
        alice_outcome = store.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)
        bob_payload = dict(PAYLOAD, request_id="R9", title="Bob request")
        bob_outcome = store.create_request(
            self.actor("os:bob"), "cmd-1", bob_payload, NOW
        )
        self.assertFalse(bob_outcome["replayed"])
        self.assertNotEqual(bob_outcome["sequence"], alice_outcome["sequence"])
        self.assertEqual(len(store.list_facts()), 2)
        # Each replay returns that principal's own original outcome.
        alice_replay = store.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)
        self.assertEqual(alice_replay["sequence"], alice_outcome["sequence"])
        bob_replay = store.create_request(
            self.actor("os:bob"), "cmd-1", bob_payload, NOW
        )
        self.assertEqual(bob_replay["sequence"], bob_outcome["sequence"])

    def test_replay_after_restart_still_one_mutation(self):
        store = self.open_store()
        first = store.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)
        store.close()
        reopened = self.open_store()
        replayed = reopened.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)
        self.assertTrue(replayed["replayed"])
        self.assertEqual(replayed["sequence"], first["sequence"])
        self.assertEqual(len(reopened.list_facts()), 1)


class RejectionTest(StoreTestCase):
    def test_changed_payload_under_same_command_rejected(self):
        store = self.open_store()
        store.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)
        changed = dict(PAYLOAD, title="Different title")
        with self.assertRaises(ChangedPayload):
            store.create_request(self.actor(), "cmd-1", changed, NOW)
        self.assertEqual(len(store.list_facts()), 1)
        audit = store.list_audit()
        self.assertEqual(audit[-1]["code"], "changed_payload")
        # Audit carries no payload contents.
        self.assertNotIn("Different title", json.dumps(audit))

    def test_forged_principal_in_payload_rejected(self):
        store = self.open_store()
        forged = dict(PAYLOAD, principal="admin")
        with self.assertRaises(InvalidPayload):
            store.create_request(self.actor(), "cmd-1", forged, NOW)
        self.assertEqual(store.list_facts(), [])
        self.assertEqual(store.list_audit()[-1]["code"], "invalid_payload")

    def test_unknown_external_principal_rejected(self):
        with self.assertRaises(UnknownPrincipal):
            resolve_principal(load_mapping(self.mapping_path), "os:mallory")

    def test_revoked_grant_rejected(self):
        self.write_mapping(mapping_entries(revoked=True))
        store = self.open_store()
        with self.assertRaises(GrantRevoked):
            store.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)
        self.assertEqual(store.list_facts(), [])

    def test_expired_grant_rejected(self):
        self.write_mapping(mapping_entries(expires_at="2025-01-01T00:00:00Z"))
        store = self.open_store()
        with self.assertRaises(GrantExpired):
            store.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)
        self.assertEqual(store.list_facts(), [])
        self.assertEqual(store.list_audit()[-1]["code"], "grant_expired")

    def test_expected_version_is_part_of_digest(self):
        store = self.open_store()
        store.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)
        with self.assertRaises(ChangedPayload):
            store.create_request(
                self.actor(), "cmd-1", dict(PAYLOAD), NOW, expected_version=1
            )

    def test_read_out_of_scope_product_looks_not_found(self):
        self.write_mapping(mapping_entries() + [bob_entry()])
        store = self.open_store()
        store.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)
        # Bob's grant covers factorist too here; use an alice-only product
        # collision instead: bob creates in other-product, alice (scoped to
        # factorist only) must not learn it exists.
        store.create_request(
            self.actor("os:bob"),
            "cmd-b1",
            {"request_id": "RB", "product_id": "other-product", "title": "Bob only"},
            NOW,
        )
        with self.assertRaises(NotFound):
            store.get_request(self.actor(), "RB", NOW)

    def test_create_collision_across_products_hides_version(self):
        self.write_mapping(mapping_entries() + [bob_entry()])
        store = self.open_store()
        store.create_request(
            self.actor("os:bob"),
            "cmd-b1",
            {"request_id": "RB", "product_id": "other-product", "title": "Bob only"},
            NOW,
        )
        with self.assertRaises(Forbidden) as ctx:
            store.create_request(
                self.actor(),
                "cmd-1",
                {"request_id": "RB", "product_id": "factorist", "title": "Collision"},
                NOW,
            )
        self.assertNotIn("current_version", ctx.exception.fields)

    def test_facts_are_immutable_via_sql(self):
        store = self.open_store()
        store.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)
        with self.assertRaises(sqlite3.Error):
            store._conn.execute("UPDATE facts SET actor_id = 'mallory'")
        with self.assertRaises(sqlite3.Error):
            store._conn.execute("DELETE FROM facts")

    def test_mapping_validation_rejects_duplicates_and_bad_expiry(self):
        self.write_mapping(mapping_entries() + mapping_entries())
        with self.assertRaises(InvalidPayload):
            load_mapping(self.mapping_path)
        self.write_mapping(mapping_entries(expires_at="not-a-time"))
        with self.assertRaises(InvalidPayload):
            load_mapping(self.mapping_path)

    def test_replay_rechecks_authorization_after_revocation(self):
        store = self.open_store()
        store.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)
        self.write_mapping(mapping_entries(revoked=True))
        with self.assertRaises(GrantRevoked):
            store.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)
        self.assertEqual(len(store.list_facts()), 1)

    def test_stale_version_conflict_reports_current_version(self):
        store = self.open_store()
        store.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)
        with self.assertRaises(StaleVersion) as ctx:
            store.create_request(
                self.actor(), "cmd-2", dict(PAYLOAD), NOW, expected_version=0
            )
        self.assertEqual(ctx.exception.fields["current_version"], 1)

    def test_new_request_with_nonzero_expected_version_is_stale(self):
        store = self.open_store()
        with self.assertRaises(StaleVersion) as ctx:
            store.create_request(
                self.actor(), "cmd-1", dict(PAYLOAD), NOW, expected_version=3
            )
        self.assertEqual(ctx.exception.fields["current_version"], 0)

    def test_product_outside_grant_scope_forbidden(self):
        store = self.open_store()
        other = dict(PAYLOAD, product_id="other-product")
        with self.assertRaises(Forbidden):
            store.create_request(self.actor(), "cmd-1", other, NOW)

    def test_missing_operation_forbidden(self):
        self.write_mapping(mapping_entries(operations=["read_request"]))
        store = self.open_store()
        with self.assertRaises(Forbidden):
            store.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)

    def test_read_missing_request_not_found_and_audited(self):
        store = self.open_store()
        with self.assertRaises(NotFound):
            store.get_request(self.actor(), "R404", NOW)
        self.assertEqual(store.list_audit()[-1]["code"], "not_found")


class CrashAtomicityTest(StoreTestCase):
    def _crashing_hook(self, point_name):
        def hook(point):
            if point == point_name:
                raise RuntimeError(f"simulated crash at {point}")

        return hook

    def test_interrupted_transaction_leaves_no_partial_record(self):
        for point in ("after_request_insert", "after_fact_insert", "before_commit"):
            with self.subTest(point=point):
                db = Path(self.tmp.name) / f"crash-{point}.sqlite"
                store = RequestStore(db, fault_hook=self._crashing_hook(point))
                with self.assertRaises(RuntimeError):
                    store.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)
                # The transaction was rolled back, not left dangling.
                self.assertFalse(store._conn.in_transaction)
                store.close()

                reopened = RequestStore(db)
                self.assertEqual(reopened.list_facts(), [])
                self.assertEqual(reopened.list_pending_operations(), [])
                with self.assertRaises(NotFound):
                    reopened.get_request(self.actor(), "R1", NOW)
                # The same command may be issued cleanly afterwards.
                outcome = reopened.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)
                self.assertFalse(outcome["replayed"])
                self.assertEqual(len(reopened.list_facts()), 1)
                reopened.close()


class SchemaGuardTest(StoreTestCase):
    def test_v11_store_migrates_to_v12_preserving_rows(self):
        store = self.open_store()
        store.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)
        db_path = self.db
        store.close()
        raw = sqlite3.connect(db_path)
        raw.execute("ALTER TABLE admissions DROP COLUMN max_snapshot_age_seconds")
        raw.execute("PRAGMA user_version=11")
        raw.commit()
        raw.close()
        reopened = self.open_store()
        version = reopened._conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(version, 24)
        columns = {
            row[1]
            for row in reopened._conn.execute("PRAGMA table_info(admissions)")
        }
        self.assertIn("max_snapshot_age_seconds", columns)
        self.assertEqual(len(reopened.list_facts()), 1)

    def test_v12_store_migrates_to_v13_preserving_rows(self):
        store = self.open_store()
        store.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)
        db_path = self.db
        store.close()
        raw = sqlite3.connect(db_path)
        raw.execute("DROP TABLE allowance_reservations")
        raw.execute("PRAGMA user_version=12")
        raw.commit()
        raw.close()
        reopened = self.open_store()
        version = reopened._conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(version, 24)
        tables = {
            row[0]
            for row in reopened._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        self.assertIn("allowance_reservations", tables)
        self.assertEqual(len(reopened.list_facts()), 1)

    def test_pre_release_v13_without_overrun_column_is_repaired(self):
        store = self.open_store()
        store.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)
        db_path = self.db
        store.close()
        raw = sqlite3.connect(db_path)
        raw.execute(
            "INSERT INTO allowance_reservations (reservation_id, admission_id,"
            " operation_id, allowance_key, actor_id, grant_id, budget_digest, unit,"
            " denominator, windows_json, window_key, max_bound, state, created_at,"
            " updated_at) VALUES ('rsv-1', 'adm-1', 'op-1', 'allowance:synthetic',"
            " 'alice', 'grant-alice', 'digest', 'request', 100, '[]', 'fixed', 10,"
            " 'outstanding', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )
        raw.execute("ALTER TABLE allowance_reservations DROP COLUMN overrun")
        raw.commit()
        raw.close()
        reopened = self.open_store()
        columns = {
            row[1]
            for row in reopened._conn.execute(
                "PRAGMA table_info(allowance_reservations)"
            ).fetchall()
        }
        self.assertIn("overrun", columns)
        self.assertEqual(
            reopened._conn.execute("PRAGMA user_version").fetchone()[0], 24
        )
        self.assertEqual(len(reopened.list_facts()), 1)
        row = reopened._conn.execute(
            "SELECT state, overrun FROM allowance_reservations"
            " WHERE reservation_id = 'rsv-1'"
        ).fetchone()
        self.assertEqual(tuple(row), ("outstanding", 0))

    def test_v13_store_migrates_to_v14_preserving_reservations(self):
        store = self.open_store()
        store.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)
        db_path = self.db
        store.close()
        raw = sqlite3.connect(db_path)
        raw.execute(
            "INSERT INTO allowance_reservations (reservation_id, admission_id,"
            " operation_id, allowance_key, actor_id, grant_id, budget_digest, unit,"
            " denominator, windows_json, window_key, max_bound, state,"
            " confirmed_amount, settled_window_key, overrun, created_at, updated_at)"
            " VALUES ('rsv-1', 'adm-1', 'op-1', 'allowance:synthetic', 'alice',"
            " 'grant-alice', 'digest', 'request', 100, '[]', 'fixed', 10,"
            " 'settled', 10, 'fixed', 1, '2026-01-01T00:00:00Z',"
            " '2026-01-01T00:00:00Z')"
        )
        for column in (
            "request_bound",
            "warning_threshold",
            "hard_limit",
            "pause_on_threshold",
            "allowance_warning",
        ):
            raw.execute(f"ALTER TABLE allowance_reservations DROP COLUMN {column}")
        raw.execute("PRAGMA user_version=13")
        raw.commit()
        raw.close()
        reopened = self.open_store()
        version = reopened._conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(version, 24)
        row = reopened._conn.execute(
            "SELECT state, confirmed_amount, overrun, warning_threshold,"
            " allowance_warning FROM allowance_reservations"
            " WHERE reservation_id = 'rsv-1'"
        ).fetchone()
        self.assertEqual(tuple(row), ("settled", 10, 1, None, 0))
        self.assertEqual(len(reopened.list_facts()), 1)

    def test_v14_store_migrates_to_v15_preserving_rows(self):
        store = self.open_store()
        store.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)
        db_path = self.db
        store.close()
        raw = sqlite3.connect(db_path)
        raw.execute("DROP TABLE reconciliation_results")
        raw.execute("DROP TABLE reconciliation_evidence")
        raw.execute("PRAGMA user_version=14")
        raw.commit()
        raw.close()
        reopened = self.open_store()
        version = reopened._conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(version, 24)
        tables = {
            row[0]
            for row in reopened._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        self.assertIn("reconciliation_evidence", tables)
        self.assertIn("reconciliation_results", tables)
        self.assertEqual(len(reopened.list_facts()), 1)

    def test_v15_store_migrates_to_v16_preserving_rows(self):
        store = self.open_store()
        store.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)
        db_path = self.db
        store.close()
        raw = sqlite3.connect(db_path)
        raw.execute("DROP TABLE handoff_snapshots")
        raw.execute("PRAGMA user_version=15")
        raw.commit()
        raw.close()
        reopened = self.open_store()
        version = reopened._conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(version, 24)
        tables = {
            row[0]
            for row in reopened._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        self.assertIn("handoff_snapshots", tables)
        self.assertEqual(len(reopened.list_facts()), 1)

    def test_v16_store_migrates_to_v17_preserving_rows(self):
        store = self.open_store()
        store.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)
        db_path = self.db
        store.close()
        raw = sqlite3.connect(db_path)
        raw.execute("DROP TABLE handoff_approvals")
        raw.execute("PRAGMA user_version=16")
        raw.commit()
        raw.close()
        reopened = self.open_store()
        version = reopened._conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(version, 24)
        tables = {
            row[0]
            for row in reopened._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        self.assertIn("handoff_approvals", tables)
        self.assertEqual(len(reopened.list_facts()), 1)

    def test_v17_store_migrates_to_v18_preserving_rows(self):
        store = self.open_store()
        store.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)
        db_path = self.db
        store.close()
        raw = sqlite3.connect(db_path)
        raw.execute("DROP TABLE handoff_grants")
        raw.execute("PRAGMA user_version=17")
        raw.commit()
        raw.close()
        reopened = self.open_store()
        version = reopened._conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(version, 24)
        tables = {
            row[0]
            for row in reopened._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        self.assertIn("handoff_grants", tables)
        self.assertEqual(len(reopened.list_facts()), 1)

    def test_v18_store_migrates_to_v19_preserving_plan_rows(self):
        store = self.open_store()
        store.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)
        db_path = self.db
        store.close()
        raw = sqlite3.connect(db_path)
        raw.execute("ALTER TABLE plans DROP COLUMN allowance_policy_json")
        raw.execute("ALTER TABLE plans DROP COLUMN allowance_policy_digest")
        raw.execute("ALTER TABLE plans DROP COLUMN allowance_exempt")
        raw.execute(
            "INSERT INTO plans (plan_id, request_id, product_id, revision, mode,"
            " requirements_digest, criteria_digest, target_digest, budget_digest,"
            " plan_digest, created_by, creator_grant_id, created_at)"
            " VALUES ('R1-plan-r1', 'R1', 'factorist', 1, 'supervised', ?, ?, ?, ?, ?,"
            " 'creator', 'grant-creator', '2026-01-01T00:00:00Z')",
            ("a" * 64, "b" * 64, "c" * 64, "d" * 64, "e" * 64),
        )
        raw.execute("PRAGMA user_version=18")
        raw.commit()
        raw.close()
        reopened = self.open_store()
        version = reopened._conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(version, 24)
        columns = {
            row[1]
            for row in reopened._conn.execute("PRAGMA table_info(plans)").fetchall()
        }
        self.assertIn("allowance_policy_json", columns)
        self.assertIn("allowance_policy_digest", columns)
        self.assertIn("allowance_exempt", columns)
        self.assertEqual(len(reopened.list_facts()), 1)
        plan_rows = reopened._conn.execute(
            "SELECT allowance_policy_json, allowance_exempt FROM plans"
            " WHERE plan_id = 'R1-plan-r1'"
        ).fetchall()
        self.assertEqual(len(plan_rows), 1)
        self.assertEqual(tuple(plan_rows[0]), (None, 0))

    def test_v19_store_migrates_to_v20_preserving_plan_rows(self):
        store = self.open_store()
        store.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)
        db_path = self.db
        store.close()
        raw = sqlite3.connect(db_path)
        raw.execute("ALTER TABLE plans DROP COLUMN route_authority_json")
        raw.execute("ALTER TABLE plans DROP COLUMN route_authority_digest")
        raw.execute(
            "INSERT INTO plans (plan_id, request_id, product_id, revision, mode,"
            " requirements_digest, criteria_digest, target_digest, budget_digest,"
            " plan_digest, created_by, creator_grant_id, created_at)"
            " VALUES ('R1-plan-r1', 'R1', 'factorist', 1, 'supervised', ?, ?, ?, ?, ?,"
            " 'creator', 'grant-creator', '2026-01-01T00:00:00Z')",
            ("a" * 64, "b" * 64, "c" * 64, "d" * 64, "e" * 64),
        )
        raw.execute("PRAGMA user_version=19")
        raw.commit()
        raw.close()
        reopened = self.open_store()
        version = reopened._conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(version, 24)
        columns = {
            row[1]
            for row in reopened._conn.execute("PRAGMA table_info(plans)").fetchall()
        }
        self.assertIn("route_authority_json", columns)
        self.assertIn("route_authority_digest", columns)
        self.assertEqual(len(reopened.list_facts()), 1)
        plan_rows = reopened._conn.execute(
            "SELECT route_authority_json, route_authority_digest FROM plans"
            " WHERE plan_id = 'R1-plan-r1'"
        ).fetchall()
        self.assertEqual(len(plan_rows), 1)
        self.assertEqual(tuple(plan_rows[0]), (None, None))

    def test_v20_store_reopens_with_held_reservation_intact(self):
        # No schema bump in RM04: a populated v20 store with an
        # outstanding reservation and a held attempt must reopen
        # idempotently with exposure preserved.
        store = self.open_store()
        store.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)
        store._conn.execute(
            "INSERT INTO allowance_reservations (reservation_id, admission_id,"
            " operation_id, allowance_key, actor_id, grant_id, budget_digest, unit,"
            " denominator, windows_json, window_key, max_bound, state, created_at, updated_at)"
            " VALUES ('rsv-held', 'adm-held', 'op-held', 'allowance:synthetic-shared-001',"
            " 'olga', 'grant-olga', ?, 'request', 100, ?, ?, 40, 'outstanding', ?, ?)",
            (
                "d" * 64,
                '[{"kind": "rolling", "key": "1764547200:1767139200",'
                ' "start": 1764547200, "end": 1767139200}]',
                "1764547200:1767139200",
                NOW,
                NOW,
            ),
        )
        store.close()
        reopened = self.open_store()
        version = reopened._conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(version, 24)
        reservation = reopened.get_allowance_reservation(
            "allowance:synthetic-shared-001", "op-held"
        )
        self.assertEqual(reservation["state"], "outstanding")
        balances = reopened.allowance_balances(
            "allowance:synthetic-shared-001", "1764547200:1767139200"
        )
        self.assertEqual(balances["outstanding"], 40)

    def test_incompatible_existing_schema_is_refused(self):
        legacy = sqlite3.connect(self.db)
        legacy.execute(
            "CREATE TABLE facts (sequence INTEGER PRIMARY KEY, request_id TEXT)"
        )
        legacy.commit()
        legacy.close()
        with self.assertRaises(SchemaIncompatible):
            RequestStore(self.db)


class ConcurrencyTest(StoreTestCase):
    def test_concurrent_duplicate_commands_mutate_once(self):
        # Initialize the database once up front so the barrier races the
        # commands (BEGIN IMMEDIATE serialization), not schema setup.
        RequestStore(self.db).close()
        barrier = threading.Barrier(2)
        outcomes = []
        errors = []

        def worker():
            store = RequestStore(self.db)
            try:
                barrier.wait(timeout=10)
                outcomes.append(
                    store.create_request(self.actor(), "cmd-1", dict(PAYLOAD), NOW)
                )
            except BaseException as exc:  # noqa: BLE001 - asserted below
                errors.append(exc)
            finally:
                store.close()

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(errors, [])
        self.assertEqual(len(outcomes), 2)
        self.assertEqual(
            sorted(o["replayed"] for o in outcomes), [False, True]
        )
        store = self.open_store()
        self.assertEqual(len(store.list_facts()), 1)
        self.assertEqual(len(store.list_pending_operations()), 1)


class CliTest(StoreTestCase):
    def run_cli(self, *args):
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

    def test_cli_create_restart_read_and_forged_principal(self):
        created = self.run_cli(
            "--external-id", "os:alice",
            "create-request",
            "--command-id", "cmd-1",
            "--request-id", "R1",
            "--product", "factorist",
            "--title", "Shorten manifest display",
            "--reason", "trial request",
        )
        self.assertEqual(created.returncode, 0, created.stdout + created.stderr)
        created_doc = json.loads(created.stdout)
        self.assertTrue(created_doc["ok"])
        self.assertEqual(created_doc["version"], 1)

        # A fresh process (restart) reads the same record at its sequence.
        read = self.run_cli(
            "--external-id", "os:alice", "read", "--request-id", "R1"
        )
        self.assertEqual(read.returncode, 0, read.stdout + read.stderr)
        read_doc = json.loads(read.stdout)
        self.assertEqual(read_doc["sequence"], created_doc["sequence"])
        self.assertEqual(read_doc["head_sequence"], created_doc["sequence"])

        # An unmapped external identity is rejected, never trusted.
        forged = self.run_cli(
            "--external-id", "os:mallory",
            "create-request",
            "--command-id", "cmd-2",
            "--request-id", "R2",
            "--product", "factorist",
            "--title", "Forged",
        )
        self.assertEqual(forged.returncode, 2)
        self.assertEqual(json.loads(forged.stdout)["code"], "unknown_principal")
        # The forged-identity attempt is durably audited.
        store = self.open_store()
        self.assertIn(
            "unknown_principal", [row["code"] for row in store.list_audit()]
        )
        self.assertEqual(store.list_facts()[0]["reason"], "trial request")


if __name__ == "__main__":
    unittest.main()
