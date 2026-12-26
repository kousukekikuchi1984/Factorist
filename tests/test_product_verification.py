import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.acceptance import AcceptanceService  # noqa: E402
from factorist.admission import AdmissionService  # noqa: E402
from factorist.approvals import ApprovalService  # noqa: E402
from factorist.context import ContextService  # noqa: E402
from factorist.contextist_adapter import ContextistAdapterError  # noqa: E402
from factorist.execution import ExecutionService, HostAdapterBinding  # noqa: E402
from factorist.oracle import VerificationService  # noqa: E402
from factorist.evidence_resolver import PreloadedResolver  # noqa: E402
from factorist.store import (  # noqa: E402
    PrerequisiteMissing,
    RequestStore,
    SelfReview,
    WrongDigest,
    canonical_json,
    load_mapping,
    resolve_principal,
)
from test_product_admission import CATALOG, selected_decision  # noqa: E402
from test_product_execution import FakeDelegist  # noqa: E402


class FakeAllocist:
    def __init__(self):
        self.calls = 0

    def route(self, document):
        self.calls += 1
        return (0, selected_decision(), "")

NOW = "2026-01-01T00:00:00Z"
FIXTURE = json.loads(
    (ROOT / "tests/fixtures/allocist-selected.input.json").read_text(encoding="utf-8")
)
SUMMARY_SNIPPET = '''    if "--summary" in argv:
        _idx = argv.index("--summary")
        _path = argv[_idx + 1] if len(argv) > _idx + 1 else "workspace/manifest.json"
        try:
            _data = json.loads(Path(_path).read_text(encoding="utf-8"))
        except Exception as _exc:
            print(str(_exc), file=sys.stderr)
            return 1
        _errors = validate(_data)
        if _errors:
            for _err in _errors:
                print(_err, file=sys.stderr)
            return 1
        for _comp in _data["components"]:
            print(f"{_comp['name']} {_comp['object_format']} {_comp['commit'][:12]}")
        return 0
'''


def patched_validator(mutant=False):
    original = (ROOT / "scripts/validate_manifest.py").read_text(encoding="utf-8")
    if mutant:
        return original.replace("len(commit) != LENGTHS[fmt]", "False")
    marker = "def main(argv):\n"
    assert marker in original
    return original.replace(marker, marker + SUMMARY_SNIPPET, 1)


class FakeSyncAdapter:
    """Contextist stand-in with per-principal command receipt dedupe."""

    def __init__(self):
        self.head = {"revision": 1, "generation": 1}
        self.receipts = {}
        self.observations = []
        self.fail_once_on = None
        self.evidence_ids = set()
        self.checkpoint_next_step = None

    def initialize(self, work_id, title, command_id):
        return dict(self.head)

    def read(self, work_id, supplemental_limit=100):
        mandatory = {"objectives": [], "constraints": [], "questions": []}
        if self.checkpoint_next_step is not None:
            mandatory["checkpoint"] = {"?nextStep": self.checkpoint_next_step}
        return {
            "head": dict(self.head),
            "mandatory": mandatory,
            "supplemental": {"observations": list(self.observations)},
        }

    def read_evidence(self, work_id, evidence_id):
        if evidence_id not in self.evidence_ids:
            raise ContextistAdapterError("not_found", "no such evidence")
        return {"id": evidence_id}

    def commit(self, work_id, expected, command_id, change):
        payload = json.dumps(change, sort_keys=True)
        if command_id in self.receipts:
            old_payload, old_head = self.receipts[command_id]
            if old_payload != payload:
                raise ContextistAdapterError("command_conflict", "changed payload")
            return old_head
        if self.fail_once_on and command_id.endswith(self.fail_once_on):
            self.fail_once_on = None
            raise ContextistAdapterError("busy", "store busy")
        self.head = {
            "revision": self.head["revision"] + 1,
            "generation": self.head["generation"],
        }
        self.receipts[command_id] = (payload, dict(self.head))
        if change.get("type") == "record_observation":
            self.observations.append({"?observation": change.get("id")})
        elif change.get("type") == "register_evidence":
            self.evidence_ids.add(change.get("id"))
        elif change.get("type") == "save_checkpoint":
            self.checkpoint_next_step = change.get("next_step")
        return dict(self.head)


def entry(external, principal, operations):
    return {
        "external_id": external,
        "principal_id": principal,
        "kind": "human",
        "grant_id": f"grant-{principal}",
        "operations": operations,
        "products": ["factorist"],
        "expires_at": "2030-01-01T00:00:00Z",
        "revoked": False,
    }


BASE_OPS = ["create_request", "read_request"]


class VerificationTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.target = root / "target"
        (self.target / "scripts").mkdir(parents=True)
        (self.target / "workspace").mkdir(parents=True)
        (self.target / "tests").mkdir(parents=True)
        shutil.copy2(ROOT / "scripts/validate_manifest.py", self.target / "scripts/validate_manifest.py")
        shutil.copy2(ROOT / "workspace/manifest.json", self.target / "workspace/manifest.json")
        shutil.copy2(ROOT / "tests/test_manifest.py", self.target / "tests/test_manifest.py")
        self._git("init", "-q")
        self._git("config", "user.email", "trial@example.invalid")
        self._git("config", "user.name", "Trial")
        self._git("add", "-A")
        self._git("commit", "-qm", "base")
        self.base_commit = self._git("rev-parse", "HEAD")
        self.db = root / "requests.sqlite"
        self.mapping_path = root / "mapping.json"
        self.mapping_path.write_text(
            json.dumps(
                {
                    "principals": [
                        entry("os:carol", "carol", BASE_OPS + ["create_plan", "amend_plan"]),
                        entry("os:paula", "paula", BASE_OPS + ["approve_requirement"]),
                        entry("os:leo", "leo", BASE_OPS + ["approve_plan"]),
                        entry(
                            "os:olga",
                            "olga",
                            BASE_OPS
                            + ["approve_run", "record_work_pass", "admit", "execute", "initialize_context", "accept_attempt", "set_pause", "stop_attempt", "confirm_containment", "inspect_attempt", "reconcile_attempt", "record_observation"],
                        ),
                        entry("os:vera", "vera", BASE_OPS + ["verify_attempt", "accept_attempt"]),
                        entry("os:rhea", "rhea", BASE_OPS + ["accept_attempt"]),
                    ]
                }
            ),
            encoding="utf-8",
        )
        # P12-TB08: host resolver for independently captured external
        # facts. Tests preload frozen rows via preload_external_fact;
        # without a preload the external kinds stay unresolved.
        self.evidence_resolver = PreloadedResolver()
        self.store = RequestStore(self.db, evidence_resolver=self.evidence_resolver)
        self.addCleanup(self.store.close)
        self.approvals = ApprovalService(self.store)
        self.admission = AdmissionService(self.store, FakeAllocist(), CATALOG, max_snapshot_age_seconds=3600)
        self.adapter_path = root / "codex-acp"
        self.adapter_path.write_text("#!/bin/sh\n", encoding="utf-8")
        self.adapter_path.chmod(0o755)
        self.fake = FakeDelegist(self.adapter_path, root / "launches.log")
        # TB03: authorized positive fixture — host binding for the
        # concrete catalog identity (codex / codex-acp / 2.13.0)
        # with exclusively mediated egress via FakeDelegist.
        self.host_binding = HostAdapterBinding(
            launcher_agent="codex", adapter_executable="codex-acp",
            adapter_version="2.13.0", fanout_enforcement="mediated")
        self.execution = ExecutionService(
            self.store, self.fake, self.target, self.adapter_path, root / "workspaces",
            max_snapshot_age_seconds=3600,
         synthetic_clock=True, host_adapter_binding=self.host_binding)
        self.verifier = VerificationService(self.store, self.target, root / "workspaces")
        self.sync_adapter = FakeSyncAdapter()
        self.context = ContextService(self.store, self.sync_adapter, root)
        self.acceptance = AcceptanceService(self.store, self.sync_adapter)
        self.prepare()

    def _git(self, *args):
        result = subprocess.run(
            ["git", "-C", str(self.target), *args],
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip()

    def actor(self, external):
        return resolve_principal(load_mapping(self.mapping_path), external)

    def preload_external_fact(self, record, attempt_id):
        """Freeze one external evidence payload as an independent resolver row.

        The frozen fields are the decision-bearing fields of the
        record; recording mutated evidence afterwards must mismatch.
        """
        kind = record["kind"]
        fields = {
            f: record[f]
            for f in RequestStore._EXTERNAL_DECISION_FIELDS[kind]
            if f in record
        }
        _key = (kind, record["record_id"], attempt_id, canonical_json(fields))
        _loaded = getattr(self, "_preloaded_external_keys", None)
        if _loaded is None:
            _loaded = self._preloaded_external_keys = set()
        if _key in _loaded:
            return
        _loaded.add(_key)
        digest = hashlib.sha256(canonical_json(fields).encode("utf-8")).hexdigest()
        self.evidence_resolver.load({
            "kind": kind,
            "scope": {"product_id": "factorist", "attempt_id": attempt_id},
            "subject": {"attempt_id": attempt_id, "product_id": "factorist"},
            "source_authority": RequestStore._EVIDENCE_SOURCES[kind],
            "source_id": record["record_id"],
            "source_revision": "1",
            "source_content_digest": digest,
            "row_locator": f"locator:{record['record_id']}",
            "normalized_row_digest": digest,
            "observed_at": "2025-12-31T00:00:00.000000Z",
            "fields": fields,
        })

    def prepare(self):
        self.store.create_request(
            self.actor("os:carol"),
            "cmd-create-r1",
            {
                "request_id": "R1",
                "product_id": "factorist",
                "title": "Manifest summary feature",
            },
            NOW,
        )
        self.plan = self.approvals.create_plan(
            self.actor("os:carol"),
            "cmd-plan-1",
            {
                "request_id": "R1",
                "product_id": "factorist",
                "mode": "supervised",
                "requirements": ["Compact display"],
                "specification_refs": [
                    {
                        "source_id": "manifest-rule",
                        "revision": 1,
                        "digest": hashlib.sha256(b"rule").hexdigest(),
                    }
                ],
                "criteria": ["summary output stable", "storage unchanged"],
                "target": {"repo": "factorist", "base_commit": self.base_commit},
                "budget": {"cap": "25", "currency": "USD"},
                "allowance_exempt": True,
                "route_authority": {"approved_account": "acct", "permitted_bindings": [{"resource": "A", "selector": "demo/m"}]},
                "work_items": [
                    {"work_id": "W1", "title": "Implement", "depends_on": []},
                    {"work_id": "W2", "title": "Follow-up", "depends_on": ["W1"]},
                ],
            },
            NOW,
        )
        self.plan_id = self.plan["plan_id"]
        self.approvals.approve_requirement(
            self.actor("os:paula"), "cmd-req", self.plan_id, NOW
        )
        self.approvals.approve_plan(self.actor("os:leo"), "cmd-plan-ok", self.plan_id, NOW)
        self.approvals.approve_run(
            self.actor("os:olga"), "cmd-run-w1", self.plan_id, "W1", NOW
        )
        self.approvals.record_work_pass(
            self.actor("os:olga"), "cmd-pass-w1", self.plan_id, "W1", NOW
        )
        self.approvals.approve_run(
            self.actor("os:olga"), "cmd-run-w2", self.plan_id, "W2", NOW
        )
        self.admitted = self.admission.admit(
            self.actor("os:olga"),
            "cmd-admit-1",
            {
                "request_id": "R1",
                "plan_id": self.plan_id,
                "work_id": "W1",
                "product_id": "factorist",
                "allocist_input": FIXTURE,
                "required_account": "acct",
            },
            NOW,
        )
        self.context.initialize_work_context(
            self.actor("os:olga"),
            "cmd-init-ctx",
            {
                "request_id": "R1",
                "product_id": "factorist",
                "contextist_work_id": "factorist-r1",
                "title": "R1 context",
            },
            NOW,
        )

    def execute(self, modifies, command_id="cmd-exec-1", allowed=None, internal_sink=None):
        self.fake.modifies = modifies
        payload = {
            "admission_id": self.admitted["admission_id"],
            "plan_id": self.plan_id,
            "work_id": "W1",
            "product_id": "factorist",
            "selector": "demo/m",
            "expected_base_commit": self.base_commit,
            "target": {"repo": "factorist", "base_commit": self.base_commit},
            "allowed_paths": allowed or ["scripts/validate_manifest.py"],
            "freshness_evidence": {
                "evaluated_at": FIXTURE["evaluated_at"],
                "availability": FIXTURE["state"]["resources"]["A"]["availability"],
                "discovery": FIXTURE["state"]["resources"]["A"]["discovery"],
            },
        }
        return self.execution.execute(self.actor("os:olga"), command_id, payload, NOW, internal_sink=internal_sink)

    def verify(self, attempt_id, command_id="cmd-verify-1"):
        return self.verifier.verify_attempt(
            self.actor("os:vera"), command_id, attempt_id, NOW
        )


class HappyPathTest(VerificationTestCase):
    def test_reference_patch_verifies_accepts_and_syncs_once(self):
        outcome = self.execute(
            {"scripts/validate_manifest.py": patched_validator()}
        )
        self.assertEqual(outcome["state"], "completed")
        verification = self.verify(outcome["attempt_id"])
        self.assertEqual(verification["result"], "passed", verification)
        self.assertEqual(self.fake.calls, 1)
        accepted = self.acceptance.accept_and_sync(
            self.actor("os:rhea"),
            "cmd-accept-1",
            outcome["attempt_id"],
            verification["verification_id"],
            NOW,
        )
        self.assertTrue(accepted["synced"], accepted)
        self.assertEqual(len(self.sync_adapter.observations), 1)
        # Retry is a no-op: no duplicate observation, no new dispatch.
        again = self.acceptance.sync_acceptance(
            self.actor("os:rhea"), accepted["acceptance_id"], NOW
        )
        self.assertTrue(again["synced"])
        self.assertEqual(len(self.sync_adapter.observations), 1)
        self.assertEqual(self.fake.calls, 1)
        stored = self.acceptance.get_acceptance_by_attempt(
            self.actor("os:rhea"), outcome["attempt_id"], NOW
        )
        self.assertEqual(stored["acceptance_id"], accepted["acceptance_id"])

    def test_sync_interrupt_retries_without_duplicate_observation(self):
        outcome = self.execute(
            {"scripts/validate_manifest.py": patched_validator()}
        )
        verification = self.verify(outcome["attempt_id"])
        self.sync_adapter.fail_once_on = "-observation"
        first = self.acceptance.accept_and_sync(
            self.actor("os:rhea"),
            "cmd-accept-1",
            outcome["attempt_id"],
            verification["verification_id"],
            NOW,
        )
        self.assertFalse(first["synced"], first)
        retry = self.acceptance.sync_acceptance(
            self.actor("os:rhea"), first["acceptance_id"], NOW
        )
        self.assertTrue(retry["synced"], retry)
        self.assertEqual(len(self.sync_adapter.observations), 1)
        self.assertEqual(self.fake.calls, 1)

    def test_two_work_items_both_sync(self):
        first_outcome = self.execute(
            {"scripts/validate_manifest.py": patched_validator()}
        )
        first_verification = self.verify(first_outcome["attempt_id"])
        first_accepted = self.acceptance.accept_and_sync(
            self.actor("os:rhea"),
            "cmd-accept-w1",
            first_outcome["attempt_id"],
            first_verification["verification_id"],
            NOW,
        )
        self.assertTrue(first_accepted["synced"], first_accepted)
        # Free the slot via completed-attempt reconciliation.
        self.execution.reconcile(
            self.actor("os:olga"),
            "cmd-reconcile-w1",
            first_outcome["attempt_id"],
            "accept_outcome",
            NOW,
        )
        admitted2 = self.admission.admit(
            self.actor("os:olga"),
            "cmd-admit-w2",
            {
                "request_id": "R1",
                "plan_id": self.plan_id,
                "work_id": "W2",
                "product_id": "factorist",
                "allocist_input": FIXTURE,
                "required_account": "acct",
            },
            NOW,
        )
        self.assertTrue(admitted2["admitted"], admitted2)
        # Execute W2 through the service with its own admission.
        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        second_outcome = self.execution.execute(
            self.actor("os:olga"),
            "cmd-exec-w2",
            {
                "admission_id": admitted2["admission_id"],
                "plan_id": self.plan_id,
                "work_id": "W2",
                "product_id": "factorist",
                "selector": "demo/m",
                "expected_base_commit": self.base_commit,
                "target": {"repo": "factorist", "base_commit": self.base_commit},
                "allowed_paths": ["scripts/validate_manifest.py"],
                "freshness_evidence": {
                    "evaluated_at": FIXTURE["evaluated_at"],
                    "availability": FIXTURE["state"]["resources"]["A"]["availability"],
                    "discovery": FIXTURE["state"]["resources"]["A"]["discovery"],
                },
            },
            NOW,
        )
        self.assertEqual(second_outcome["state"], "completed", second_outcome)
        second_verification = self.verify(
            second_outcome["attempt_id"], command_id="cmd-verify-w2"
        )
        self.assertEqual(second_verification["result"], "passed", second_verification)
        second_accepted = self.acceptance.accept_and_sync(
            self.actor("os:rhea"),
            "cmd-accept-w2",
            second_outcome["attempt_id"],
            second_verification["verification_id"],
            NOW,
        )
        self.assertTrue(second_accepted["synced"], second_accepted)
        self.assertEqual(len(self.sync_adapter.observations), 2)

    def test_reverify_without_relaunch(self):
        outcome = self.execute(
            {"scripts/validate_manifest.py": patched_validator()}
        )
        first = self.verify(outcome["attempt_id"], "cmd-verify-1")
        second = self.verify(outcome["attempt_id"], "cmd-verify-2")
        self.assertEqual(first["result"], "passed")
        self.assertEqual(second["result"], "passed")
        self.assertNotEqual(first["verification_id"], second["verification_id"])
        self.assertEqual(self.fake.calls, 1)


class NegativeControlTest(VerificationTestCase):
    def test_noop_patch_fails_verification(self):
        outcome = self.execute(
            {"greeting.txt": "hello from the mock ACP peer\n"},
            allowed=["greeting.txt"],
        )
        self.assertEqual(outcome["state"], "completed")
        verification = self.verify(outcome["attempt_id"])
        self.assertEqual(verification["result"], "failed")
        failed = [c["id"] for c in verification["checks"] if c["status"] == "failed"]
        self.assertIn("summary_format", failed)
        with self.assertRaises(PrerequisiteMissing):
            self.acceptance.accept(
                self.actor("os:rhea"),
                "cmd-accept-noop",
                outcome["attempt_id"],
                verification["verification_id"],
                NOW,
            )

    def test_short_pin_mutation_fails_verification(self):
        outcome = self.execute(
            {"scripts/validate_manifest.py": patched_validator(mutant=True)}
        )
        verification = self.verify(outcome["attempt_id"])
        self.assertEqual(verification["result"], "failed", verification)
        failed = [c["id"] for c in verification["checks"] if c["status"] == "failed"]
        self.assertIn("abbreviated_storage_rejected", failed)


class AcceptanceGuardTest(VerificationTestCase):
    def test_missing_identity_evidence_blocks_acceptance(self):
        self.fake.report = None
        outcome = self.execute(
            {"scripts/validate_manifest.py": patched_validator()}
        )
        self.assertEqual(outcome["state"], "held")
        verification = self.verify(outcome["attempt_id"])
        with self.assertRaises(PrerequisiteMissing):
            self.acceptance.accept(
                self.actor("os:rhea"),
                "cmd-accept-noidentity",
                outcome["attempt_id"],
                verification["verification_id"],
                NOW,
            )

    def test_insufficient_identity_blocks_acceptance_after_reconcile(self):
        # P12-Q blocking regression: a present report with no
        # model_selection is held insufficient; reconciling it
        # must not make it acceptable.
        self.fake.report = {"exit_code": 0}
        outcome = self.execute(
            {"scripts/validate_manifest.py": patched_validator()}
        )
        self.assertEqual(outcome["state"], "held")
        self.assertIn("missing_identity_evidence", outcome["hold_reasons"])
        self.execution.request_stop(
            self.actor("os:olga"), "cmd-stop-noidentity", outcome["attempt_id"], NOW
        )
        self.execution.confirm_containment(
            self.actor("os:olga"), "cmd-contain-noidentity",
            outcome["attempt_id"], True, NOW,
        )
        self.execution.record_inspection(
            self.actor("os:olga"),
            "cmd-inspect-noidentity",
            outcome["attempt_id"],
            {
                "launches": 1,
                "descendants": [],
                "changed_paths": ["scripts/validate_manifest.py"],
                "report_present": True,
                "external_effects_checked": True,
            },
            NOW,
        )
        self.execution.reconcile(
            self.actor("os:olga"),
            "cmd-reconcile-noidentity",
            outcome["attempt_id"],
            "accept_outcome",
            NOW,
        )
        verification = self.verify(outcome["attempt_id"])
        self.assertEqual(verification["result"], "passed", verification)
        with self.assertRaises(PrerequisiteMissing):
            self.acceptance.accept(
                self.actor("os:rhea"),
                "cmd-accept-insufficient",
                outcome["attempt_id"],
                verification["verification_id"],
                NOW,
            )

    def test_duplicate_acceptance_returns_existing(self):
        outcome = self.execute(
            {"scripts/validate_manifest.py": patched_validator()}
        )
        verification = self.verify(outcome["attempt_id"])
        first = self.acceptance.accept_and_sync(
            self.actor("os:rhea"),
            "cmd-accept-1",
            outcome["attempt_id"],
            verification["verification_id"],
            NOW,
        )
        second = self.acceptance.accept_and_sync(
            self.actor("os:rhea"),
            "cmd-accept-2",
            outcome["attempt_id"],
            verification["verification_id"],
            NOW,
        )
        self.assertEqual(second["acceptance_id"], first["acceptance_id"])
        self.assertEqual(len(self.sync_adapter.observations), 1)

    def test_launcher_cannot_verify_own_attempt(self):
        outcome = self.execute(
            {"scripts/validate_manifest.py": patched_validator()}
        )
        with self.assertRaises(SelfReview):
            self.verifier.verify_attempt(
                self.actor("os:olga"), "cmd-verify-self", outcome["attempt_id"], NOW
            )
    def test_wrong_digest_after_tamper_fails_verification(self):
        outcome = self.execute(
            {"scripts/validate_manifest.py": patched_validator()}
        )
        worker = (
            self.execution._attempt_root(
                self.plan_id, "W1", self.admitted["admission_id"]
            )
            / "worker"
        )
        (worker / "scripts" / "validate_manifest.py").write_text(
            "# tampered after attempt\n", encoding="utf-8"
        )
        verification = self.verify(outcome["attempt_id"])
        self.assertEqual(verification["result"], "failed")
        failed = [c["id"] for c in verification["checks"] if c["status"] == "failed"]
        self.assertIn("tree_digest_match", failed)

    def test_stale_criteria_and_self_acceptance_rejected(self):
        outcome = self.execute(
            {"scripts/validate_manifest.py": patched_validator()}
        )
        verification = self.verify(outcome["attempt_id"])
        self.assertEqual(verification["result"], "passed")
        with self.assertRaises(SelfReview):
            self.acceptance.accept(
                self.actor("os:olga"),
                "cmd-accept-self-launch",
                outcome["attempt_id"],
                verification["verification_id"],
                NOW,
            )
        with self.assertRaises(SelfReview):
            self.acceptance.accept(
                self.actor("os:vera"),
                "cmd-accept-self-verify",
                outcome["attempt_id"],
                verification["verification_id"],
                NOW,
            )
        # Amend criteria after verification: acceptance is stale.
        amended_semantic = {
            "plan_id": self.plan_id,
            "mode": "supervised",
            "requirements": ["Compact display"],
            "specification_refs": [
                {
                    "source_id": "manifest-rule",
                    "revision": 1,
                    "digest": hashlib.sha256(b"rule").hexdigest(),
                }
            ],
            "criteria": ["summary output stable", "storage unchanged", "extra criterion"],
            "target": {"repo": "factorist", "base_commit": self.base_commit},
            "budget": {"cap": "25", "currency": "USD"},
            "work_items": [
                {"work_id": "W1", "title": "Implement", "depends_on": []}
            ],
        }
        self.approvals.amend_plan(
            self.actor("os:carol"), "cmd-amend-1", amended_semantic, NOW
        )
        with self.assertRaises(WrongDigest):
            self.acceptance.accept(
                self.actor("os:rhea"),
                "cmd-accept-stale",
                outcome["attempt_id"],
                verification["verification_id"],
                NOW,
            )

    def test_unavailable_verifier_inconclusive_blocks_acceptance(self):
        outcome = self.execute(
            {"scripts/validate_manifest.py": patched_validator()}
        )
        worker = self.execution._attempt_root(
            self.plan_id, "W1", self.admitted["admission_id"]
        ) / "worker"
        import shutil as _shutil

        _shutil.rmtree(worker)
        verification = self.verify(outcome["attempt_id"])
        self.assertEqual(verification["result"], "inconclusive")
        with self.assertRaises(PrerequisiteMissing):
            self.acceptance.accept(
                self.actor("os:rhea"),
                "cmd-accept-inconclusive",
                outcome["attempt_id"],
                verification["verification_id"],
                NOW,
            )


class MigrationV10Test(VerificationTestCase):
    def test_v9_store_migrates_to_v10(self):
        self.store.close()
        raw = __import__("sqlite3").connect(self.db)
        raw.execute("DROP TABLE acceptances")
        raw.execute("DROP TABLE verifications")
        raw.execute("ALTER TABLE attempts DROP COLUMN base_commit")
        raw.execute("ALTER TABLE attempts DROP COLUMN allowed_paths_json")
        raw.execute("PRAGMA user_version=9")
        raw.commit()
        raw.close()
        reopened = RequestStore(self.db)
        version = reopened._conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(version, 24)
        # Pre-migration requests/context survive intact.
        request = reopened.get_request(self.actor("os:carol"), "R1", NOW)
        self.assertEqual(request["title"], "Manifest summary feature")
        self.assertIsNotNone(reopened.get_context_link("R1"))
        reopened.close()
        self.store = RequestStore(self.db)
        self.addCleanup(self.store.close)


if __name__ == "__main__":
    unittest.main()
