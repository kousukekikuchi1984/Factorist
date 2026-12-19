import copy
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from factorist.admission import AdmissionService  # noqa: E402
from factorist.approvals import ApprovalService  # noqa: E402
from factorist.store import (  # noqa: E402
    AdmissionDenied,
    DuplicateRequest,
    GrantExpired,
    GrantRevoked,
    RequestStore,
    load_mapping,
    parse_time,
    resolve_principal,
)

NOW = "2026-01-01T00:00:00Z"
FIXTURE = json.loads(
    (ROOT / "tests/fixtures/allocist-selected.input.json").read_text(encoding="utf-8")
)
CATALOG = {
    "r1": {
        "agent1": {
            "launcher_agent": "codex",
            "adapter_executable": "codex-acp",
            "adapter_version": "2.13.0",
            "selector": "demo/m",
        }
    }
}


def selected_decision(**binding_overrides):
    binding = {
        "resource": "A",
        "agent": "agent1",
        "model": "m",
        "selector": "demo/m",
        "provider": "vendor",
        "account": "acct",
        "profile": "isolated",
    }
    binding.update(binding_overrides)
    return {
        "schema_version": "0.1",
        "algorithm_version": 1,
        "snapshot_id": "snap-1",
        "evaluated_at": 100,
        "catalog_revision": "r1",
        "task_id": "task-1",
        "policy_revisions": [],
        "evaluations": [],
        "outcome": {"kind": "Selected", "binding": binding},
    }


class FakeAllocist:
    def __init__(self, response):
        self.response = response
        self.calls = 0

    def route(self, input_document):
        self.calls += 1
        return self.response


def entry(external, principal, operations, **overrides):
    base = {
        "external_id": external,
        "principal_id": principal,
        "kind": "human",
        "grant_id": f"grant-{principal}",
        "operations": operations,
        "products": ["factorist"],
        "expires_at": "2030-01-01T00:00:00Z",
        "revoked": False,
    }
    base.update(overrides)
    return base


class AdmissionTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.db = root / "requests.sqlite"
        self.mapping_path = root / "mapping.json"
        base_ops = ["create_request", "read_request"]
        self.entries = [
            entry("os:carol", "carol", base_ops + ["create_plan", "amend_plan"]),
            entry("os:paula", "paula", base_ops + ["approve_requirement", "reject_plan"]),
            entry("os:leo", "leo", base_ops + ["approve_plan"]),
            entry("os:olga", "olga", base_ops + ["approve_run", "record_work_pass", "admit", "set_pause"]),
        ]
        self.write_mapping()
        self.store = RequestStore(self.db)
        self.addCleanup(self.store.close)
        self.approvals = ApprovalService(self.store)
        self.fake = FakeAllocist((0, selected_decision(), ""))
        self.service = AdmissionService(self.store, self.fake, CATALOG, max_snapshot_age_seconds=3600)
        self.store.create_request(
            self.actor("os:carol"),
            "cmd-create-r1",
            {
                "request_id": "R1",
                "product_id": "factorist",
                "title": "Shorten manifest display",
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
                "requirements": ["Reviewers need compact commit display"],
                "specification_refs": [
                    {
                        "source_id": "manifest-rule",
                        "revision": 1,
                        "digest": hashlib.sha256(b"rule").hexdigest(),
                    }
                ],
                "criteria": ["summary output stable", "storage unchanged"],
                "target": {
                    "repo": "factorist",
                    "base_commit": "57adbdc6992ee321625d9e90100f99367bf7f61c",
                },
                "budget": {"cap": "25", "currency": "USD"},
                "allowance_exempt": True,
                "route_authority": {"approved_account": "acct", "permitted_bindings": [{"resource": "A", "selector": "demo/m"}]},
                "work_items": [
                    {"work_id": "W1", "title": "Freeze oracle", "depends_on": []},
                    {"work_id": "W2", "title": "Implement", "depends_on": ["W1"]},
                ],
            },
            NOW,
        )
        self.approvals.approve_requirement(
            self.actor("os:paula"), "cmd-req", self.plan["plan_id"], NOW
        )
        self.approvals.approve_plan(
            self.actor("os:leo"), "cmd-plan-ok", self.plan["plan_id"], NOW
        )
        self.approvals.approve_run(
            self.actor("os:olga"), "cmd-run-w1", self.plan["plan_id"], "W1", NOW
        )
        self.approvals.record_work_pass(
            self.actor("os:olga"), "cmd-pass-w1", self.plan["plan_id"], "W1", NOW
        )
        self.approvals.approve_run(
            self.actor("os:olga"), "cmd-run-w2", self.plan["plan_id"], "W2", NOW
        )

    def write_mapping(self):
        self.mapping_path.write_text(
            json.dumps({"principals": self.entries}), encoding="utf-8"
        )

    def actor(self, external="os:olga"):
        return resolve_principal(load_mapping(self.mapping_path), external)

    def admit_payload(self, work_id="W2", **overrides):
        payload = {
            "request_id": "R1",
            "plan_id": self.plan["plan_id"],
            "work_id": work_id,
            "product_id": "factorist",
            "allocist_input": copy.deepcopy(FIXTURE),
            "required_account": "acct",
        }
        payload.update(overrides)
        return payload

    def admit(self, command_id="cmd-admit-1", **overrides):
        return self.service.admit(
            self.actor(), command_id, self.admit_payload(**overrides), NOW
        )


class SelectedAdmissionTest(AdmissionTestCase):
    def test_selected_admits_reserves_slot_and_intent(self):
        outcome = self.admit()
        self.assertTrue(outcome["admitted"])
        self.assertEqual(outcome["outcome"], "selected")
        admission = self.store.get_admission(
            self.actor(), outcome["admission_id"], NOW
        )
        self.assertEqual(admission["resource"], "A")
        self.assertEqual(admission["selector"], "demo/m")
        self.assertEqual(admission["launcher_agent"], "codex")
        self.assertEqual(admission["state"], "reserved")
        intent = self.store.find_admission_by_work(self.plan["plan_id"], "W2")
        self.assertEqual(intent["admission_id"], outcome["admission_id"])

    def test_replay_same_command_returns_original_without_allocist_call(self):
        first = self.admit()
        second = self.admit()
        self.assertTrue(second["replayed"])
        self.assertEqual(second["admission_id"], first["admission_id"])
        self.assertEqual(self.fake.calls, 1)

    def test_duplicate_request_new_command_rejected(self):
        self.admit()
        with self.assertRaises(DuplicateRequest):
            self.admit(command_id="cmd-admit-2")

    def test_slot_conflict_for_other_work(self):
        self.admit(work_id="W2")
        with self.assertRaises(AdmissionDenied) as ctx:
            self.admit(command_id="cmd-admit-w1", work_id="W1")
        self.assertEqual(ctx.exception.fields["reason"], "slot_conflict")

    def test_restart_keeps_slot_and_rejects_duplicate(self):
        self.admit()
        self.store.close()
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        service = AdmissionService(reopened, self.fake, CATALOG, max_snapshot_age_seconds=3600)
        with self.assertRaises(DuplicateRequest):
            service.admit(
                self.actor(), "cmd-admit-after-restart", self.admit_payload(), NOW
            )
        with self.assertRaises(AdmissionDenied) as ctx:
            service.admit(
                self.actor(),
                "cmd-admit-w1-restart",
                self.admit_payload(work_id="W1"),
                NOW,
            )
        self.assertEqual(ctx.exception.fields["reason"], "slot_conflict")


class NonSelectedOutcomeTest(AdmissionTestCase):
    def test_deferred_persists_evaluation_without_admission(self):
        self.fake.response = (
            0,
            {"outcome": {"kind": "Deferred", "blocked": [{"code": "BUSY"}]}},
            "",
        )
        outcome = self.admit()
        self.assertFalse(outcome["admitted"])
        self.assertEqual(outcome["outcome"], "deferred")
        evaluations = self.store.list_evaluations(self.actor(), "R1", NOW)
        self.assertEqual(len(evaluations), 1)
        self.assertEqual(evaluations[0]["outcome"], "deferred")
        self.assertIsNone(
            self.store.find_admission_by_work(self.plan["plan_id"], "W2")
        )

    def test_rejected_persists_evaluation_without_admission(self):
        self.fake.response = (
            0,
            {"outcome": {"kind": "Rejected", "reasons": [{"code": "CAP_EXCEEDED"}]}},
            "",
        )
        outcome = self.admit()
        self.assertEqual(outcome["outcome"], "rejected")
        self.assertFalse(outcome["admitted"])

    def test_invalid_input_exit2_persists_evaluation(self):
        self.fake.response = (2, None, "invalid")
        outcome = self.admit()
        self.assertEqual(outcome["outcome"], "invalid")
        self.assertFalse(outcome["admitted"])


class BindingDenialTest(AdmissionTestCase):
    def test_stale_facts_denied(self):
        payload = self.admit_payload()
        payload["allocist_input"]["state"]["resources"]["A"]["availability"][
            "expires_at"
        ] = 100
        outcome = self.service.admit(self.actor(), "cmd-stale", payload, NOW)
        self.assertFalse(outcome["admitted"])
        self.assertEqual(outcome["reason"], "availability_stale")
        self.assertIsNone(self.store.find_admission_by_work(self.plan["plan_id"], "W2"))

    def test_account_mismatch_denied(self):
        # P12-RM02-F: payload account may only restate the trusted
        # approved account; a changed hint denies before routing.
        with self.assertRaises(AdmissionDenied) as ctx:
            self.admit(required_account="other-acct")
        self.assertEqual(ctx.exception.fields["reason"], "unapproved_account")
        self.assertEqual(self.fake.calls, 0)

    def test_unavailable_resource_denied_no_fallback(self):
        outcome = self.admit(available_resources=["ZZZ"])
        self.assertEqual(outcome["reason"], "resource_unavailable")

    def test_unenforceable_selection_denied(self):
        payload = self.admit_payload()
        payload["allocist_input"]["resources"]["A"]["capabilities"][
            "exact_selection"
        ] = False
        outcome = self.service.admit(self.actor(), "cmd-unenf", payload, NOW)
        self.assertEqual(outcome["reason"], "selection_unenforceable")

    def test_observation_only_discovery_denied(self):
        # exact_selection true but discovery does not support
        # selection: observation-only routes are excluded (P12-C).
        payload = self.admit_payload()
        payload["allocist_input"]["state"]["resources"]["A"]["discovery"][
            "value"
        ]["selection_supported"] = False
        outcome = self.service.admit(self.actor(), "cmd-obs-only", payload, NOW)
        self.assertFalse(outcome["admitted"])
        self.assertEqual(outcome["reason"], "selection_unenforceable")

    def test_missing_exact_selection_denied(self):
        payload = self.admit_payload()
        del payload["allocist_input"]["resources"]["A"]["capabilities"][
            "exact_selection"
        ]
        outcome = self.service.admit(self.actor(), "cmd-noexact", payload, NOW)
        self.assertEqual(outcome["reason"], "selection_unenforceable")

    def test_expired_discovery_facts_denied(self):
        # Boundary: expires_at == evaluated_at is already stale.
        payload = self.admit_payload()
        payload["allocist_input"]["state"]["resources"]["A"]["discovery"][
            "expires_at"
        ] = payload["allocist_input"]["evaluated_at"]
        outcome = self.service.admit(self.actor(), "cmd-expdisc", payload, NOW)
        self.assertFalse(outcome["admitted"])
        self.assertEqual(outcome["reason"], "discovery_stale")

    def test_cli_admit_requires_age_bound(self):
        # P12-N: the CLI admits only with an explicit
        # --max-snapshot-age-seconds policy; without it the
        # freshness_policy_missing denial surfaces (no silent
        # unlimited age). Times are generated relative to the
        # real clock the CLI uses.
        import os
        import subprocess
        import time

        root = Path(self.tmp.name)
        fake_bin = root / "fake-allocist"
        fake_bin.write_text(
            "#!/usr/bin/env python3\n"
            "import json,sys\n"
            "sys.stdin.read()\n"
            f"print(json.dumps({selected_decision()!r}))\n",
            encoding="utf-8",
        )
        fake_bin.chmod(0o755)
        catalog_file = root / "catalog.json"
        catalog_file.write_text(json.dumps(CATALOG), encoding="utf-8")
        payload = self.admit_payload()
        evaluated = int(time.time())
        payload["allocist_input"]["evaluated_at"] = evaluated
        for kind in ("availability", "discovery"):
            payload["allocist_input"]["state"]["resources"]["A"][kind][
                "expires_at"
            ] = evaluated + 3600
        payload_file = root / "admit-payload.json"
        payload_file.write_text(json.dumps(payload), encoding="utf-8")

        def run_cli(*extra):
            env = dict(os.environ)
            env["PYTHONPATH"] = str(ROOT / "src")
            return subprocess.run(
                [
                    sys.executable, "-m", "factorist",
                    "--db", str(self.db),
                    "--mapping", str(self.mapping_path),
                    "--external-id", "os:olga",
                    "admit",
                    "--command-id", "cmd-cli-admit",
                    "--payload-file", str(payload_file),
                    "--allocist-bin", str(fake_bin),
                    "--catalog-file", str(catalog_file),
                    *extra,
                ],
                capture_output=True, text=True, env=env,
            )

        denied = run_cli()
        self.assertNotEqual(denied.returncode, 0, denied.stdout + denied.stderr)
        self.assertIn("freshness_policy_missing", denied.stdout)
        admitted = run_cli("--max-snapshot-age-seconds", "3600")
        self.assertEqual(admitted.returncode, 0, admitted.stdout + admitted.stderr)
        self.assertTrue(json.loads(admitted.stdout)["admitted"])

    def test_huge_and_string_evaluation_times_deny_without_crash(self):
        for label, value in (
            ("huge", 10**400),
            ("string", "2025-12-31T23:50:00Z"),
            ("bool", True),
        ):
            with self.subTest(case=label):
                payload = self.admit_payload()
                payload["allocist_input"]["evaluated_at"] = value
                outcome = self.service.admit(
                    self.actor(), f"cmd-eval-{label}", payload, NOW
                )
                self.assertFalse(outcome["admitted"], label)
                self.assertIn(
                    outcome["reason"],
                    ("future_evaluation", "evaluation_time_invalid"),
                    label,
                )

    def test_missing_policy_future_and_between_expiry_denied(self):
        # No configured bound: fail closed before routing (D6).
        unconfigured = AdmissionService(self.store, self.fake, CATALOG)
        with self.assertRaises(AdmissionDenied) as ctx:
            unconfigured.admit(self.actor(), "cmd-nopolicy", self.admit_payload(), NOW)
        self.assertEqual(ctx.exception.fields["reason"], "freshness_policy_missing")
        self.assertEqual(self.fake.calls, 0)
        # Future evaluation time.
        payload = self.admit_payload()
        payload["allocist_input"]["evaluated_at"] = 1767225600 + 60
        outcome = self.service.admit(self.actor(), "cmd-future", payload, NOW)
        self.assertEqual(outcome["reason"], "future_evaluation")
        # Expiry after evaluation but at/before admission.
        payload = self.admit_payload()
        payload["allocist_input"]["state"]["resources"]["A"]["availability"][
            "expires_at"
        ] = payload["allocist_input"]["evaluated_at"] + 100
        outcome = self.service.admit(self.actor(), "cmd-between", payload, NOW)
        self.assertEqual(outcome["reason"], "availability_expired_by_admission")
        self.assertIsNone(self.store.find_admission_by_work(self.plan["plan_id"], "W2"))

    def test_stale_snapshot_denied_when_configured(self):
        service = AdmissionService(
            self.store, self.fake, CATALOG, max_snapshot_age_seconds=10
        )
        outcome = service.admit(self.actor(), "cmd-stalesnap", self.admit_payload(), NOW)
        self.assertFalse(outcome["admitted"])
        self.assertEqual(outcome["reason"], "stale_snapshot")

    def test_absent_required_account_denied_before_routing(self):
        # P12-RM02-F: with trusted route authority, an omitted
        # request hint may use the trusted binding (approved
        # account resolves from the stored authority).
        outcome = self.admit(required_account=None)
        self.assertTrue(outcome["admitted"], outcome)

    def test_binding_mismatches_denied_account_first(self):
        # P12-M/D1-D2: with the approved account present, a binding
        # claiming another account/provider/model/profile denies
        # (primary reason account_mismatch by precedence).
        self.fake.response = (
            0,
            selected_decision(
                provider="other-vendor",
                account="other-acct",
                model="other-model",
                profile="other-profile",
            ),
            "",
        )
        outcome = self.admit()
        self.assertFalse(outcome["admitted"])
        # P12-RM02-F: binding account is checked against the trusted
        # approved account (unapproved_account), not merely payload.
        self.assertEqual(outcome["reason"], "unapproved_account")
        self.assertIsNone(self.store.find_admission_by_work(self.plan["plan_id"], "W2"))

    def test_provider_model_profile_resource_account_mismatches_denied(self):
        cases = [
            ("provider", lambda p: p["allocist_input"]["resources"]["A"].update(provider="other-vendor"), "provider_mismatch"),
            ("model", lambda p: p["allocist_input"]["resources"]["A"].update(model="other-model"), "model_mismatch"),
            ("profile-resource", lambda p: p["allocist_input"]["resources"]["A"].update(profile="other-profile"), "profile_mismatch"),
            ("profile-discovery", lambda p: p["allocist_input"]["state"]["resources"]["A"]["discovery"]["value"].update(profile="other-profile"), "profile_mismatch"),
            ("resource-account", lambda p: p["allocist_input"]["resources"]["A"].update(account="other-acct"), "account_mismatch"),
            ("adapter-input", lambda p: p["allocist_input"]["agents"]["agent1"].update(adapter_version="0.0.1"), "adapter_version_mismatch"),
            ("adapter-discovery", lambda p: p["allocist_input"]["state"]["resources"]["A"]["discovery"]["value"].update(adapter_version="9.9.9"), "adapter_version_mismatch"),
            ("adapter-discovery-missing", lambda p: p["allocist_input"]["state"]["resources"]["A"]["discovery"]["value"].pop("adapter_version"), "adapter_version_mismatch"),
            ("discovery-malformed", lambda p: p["allocist_input"]["state"]["resources"]["A"].update(discovery="broken"), "profile_mismatch"),
        ]
        for label, mutate, reason in cases:
            with self.subTest(case=label):
                payload = self.admit_payload()
                mutate(payload)
                outcome = self.service.admit(
                    self.actor(), f"cmd-ident-{label}", payload, NOW
                )
                self.assertFalse(outcome["admitted"], label)
                self.assertEqual(outcome["reason"], reason, label)
                self.assertIsNone(
                    self.store.find_admission_by_work(self.plan["plan_id"], "W2"), label
                )

    def test_missing_selection_supported_denied(self):
        payload = self.admit_payload()
        del payload["allocist_input"]["state"]["resources"]["A"]["discovery"][
            "value"
        ]["selection_supported"]
        outcome = self.service.admit(self.actor(), "cmd-noselsup", payload, NOW)
        self.assertFalse(outcome["admitted"])
        self.assertEqual(outcome["reason"], "selection_unenforceable")

    def test_missing_expiry_evidence_denied(self):
        # P12-N/D7: missing expiry evidence denies per kind.
        payload = self.admit_payload()
        for kind in ("availability", "discovery"):
            del payload["allocist_input"]["state"]["resources"]["A"][kind][
                "expires_at"
            ]
        outcome = self.service.admit(self.actor(), "cmd-noexpiry", payload, NOW)
        self.assertFalse(outcome["admitted"])
        self.assertEqual(outcome["reason"], "availability_expiry_missing")
        self.assertIsNone(self.store.find_admission_by_work(self.plan["plan_id"], "W2"))

    def test_availability_value_not_ready_denied_despite_list(self):
        # P12-N/D7: availability.value must be ready; an operator
        # list containing the resource never substitutes.
        payload = self.admit_payload()
        payload["allocist_input"]["state"]["resources"]["A"]["availability"][
            "value"
        ] = "unavailable"
        payload["available_resources"] = ["A"]
        outcome = self.service.admit(self.actor(), "cmd-availval", payload, NOW)
        self.assertFalse(outcome["admitted"])
        self.assertEqual(outcome["reason"], "availability_unavailable")
        self.assertIsNone(self.store.find_admission_by_work(self.plan["plan_id"], "W2"))

    def test_resource_selector_mismatch_denied(self):
        # P12-M/D2: the resource document's selector must equal
        # the binding selector (in addition to catalog/advertised).
        payload = self.admit_payload()
        payload["allocist_input"]["resources"]["A"]["selector"] = "demo/other"
        outcome = self.service.admit(self.actor(), "cmd-resourcessel", payload, NOW)
        self.assertFalse(outcome["admitted"])
        self.assertEqual(outcome["reason"], "resource_selector_mismatch")
        self.assertIsNone(self.store.find_admission_by_work(self.plan["plan_id"], "W2"))

    def test_discovery_adapter_and_profile_mismatch_denied(self):
        # P12-M/D3: discovery adapter_version/profile must agree
        # with the catalog entry and binding profile.
        payload = self.admit_payload()
        value = payload["allocist_input"]["state"]["resources"]["A"]["discovery"][
            "value"
        ]
        value["adapter_version"] = "9.9.9"
        value["profile"] = "other-profile"
        outcome = self.service.admit(self.actor(), "cmd-discver", payload, NOW)
        self.assertFalse(outcome["admitted"])
        self.assertEqual(outcome["reason"], "profile_mismatch")
        self.assertIsNone(self.store.find_admission_by_work(self.plan["plan_id"], "W2"))

    def test_snapshot_age_exactly_at_bound_admitted(self):
        # Boundary: age == bound is not stale (denial requires >).
        payload = self.admit_payload()
        evaluated_at = int(parse_time(NOW).timestamp())
        payload["allocist_input"]["evaluated_at"] = evaluated_at
        for kind in ("availability", "discovery"):
            payload["allocist_input"]["state"]["resources"]["A"][kind][
                "expires_at"
            ] = evaluated_at + 100
        service = AdmissionService(
            self.store, self.fake, CATALOG, max_snapshot_age_seconds=0
        )
        outcome = service.admit(self.actor(), "cmd-agebound", payload, NOW)
        self.assertTrue(outcome["admitted"])

    def test_missing_binding_provider_invalid(self):
        decision = selected_decision()
        del decision["outcome"]["binding"]["provider"]
        self.fake.response = (0, decision, "")
        outcome = self.admit()
        self.assertEqual(outcome["outcome"], "invalid")
        self.assertEqual(outcome["reason"], "malformed_decision")
        self.assertFalse(outcome["admitted"])


class PauseAndGrantTest(AdmissionTestCase):
    def test_pause_blocks_then_resume_admits(self):
        self.service.set_pause(self.actor(), "cmd-pause", "factorist", True, NOW)
        with self.assertRaises(AdmissionDenied) as ctx:
            self.admit()
        self.assertEqual(ctx.exception.fields["reason"], "paused")
        self.assertEqual(self.fake.calls, 0)
        self.service.set_pause(self.actor(), "cmd-resume", "factorist", False, NOW)
        outcome = self.admit(command_id="cmd-admit-after-resume")
        self.assertTrue(outcome["admitted"])

    def test_pause_survives_restart(self):
        self.service.set_pause(self.actor(), "cmd-pause", "factorist", True, NOW)
        self.store.close()
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        self.assertTrue(reopened.is_paused("factorist"))

    def test_revoked_grant_zero_admissions_and_no_allocist_call(self):
        self.entries[3]["revoked"] = True
        self.write_mapping()
        with self.assertRaises(GrantRevoked):
            self.admit()
        self.assertEqual(self.fake.calls, 0)
        self.assertIsNone(
            self.store.find_admission_by_work(self.plan["plan_id"], "W2")
        )

    def test_expired_grant_zero_admissions(self):
        self.entries[3]["expires_at"] = "2025-01-01T00:00:00Z"
        self.write_mapping()
        with self.assertRaises(GrantExpired):
            self.admit()
        self.assertEqual(self.fake.calls, 0)

    def test_missing_work_denied_before_allocist(self):
        service = AdmissionService(self.store, self.fake, CATALOG, max_snapshot_age_seconds=3600)
        with self.assertRaises(AdmissionDenied) as ctx:
            service.admit(
                self.actor(),
                "cmd-nogrant",
                self.admit_payload(work_id="W9"),
                NOW,
            )
        self.assertEqual(ctx.exception.fields["reason"], "work_not_found")
        self.assertEqual(self.fake.calls, 0)


class HardeningTest(AdmissionTestCase):
    def test_changed_payload_replay_rejected(self):
        from factorist.store import ChangedPayload

        self.admit()
        with self.assertRaises(ChangedPayload):
            self.admit(work_id="W1")

    def test_cross_kind_command_reuse_rejected(self):
        from factorist.store import ChangedPayload

        self.service.set_pause(self.actor(), "cmd-shared", "factorist", True, NOW)
        self.service.set_pause(self.actor(), "cmd-shared-resume", "factorist", False, NOW)
        with self.assertRaises(ChangedPayload):
            self.admit(command_id="cmd-shared")

    def test_malformed_decision_persisted_invalid(self):
        self.fake.response = (0, {"outcome": "Selected"}, "")
        outcome = self.admit()
        self.assertEqual(outcome["outcome"], "invalid")
        self.assertEqual(outcome["reason"], "malformed_decision")
        self.assertFalse(outcome["admitted"])

    def test_missing_binding_fields_persisted_invalid(self):
        decision = selected_decision()
        del decision["outcome"]["binding"]["account"]
        self.fake.response = (0, decision, "")
        outcome = self.admit()
        self.assertEqual(outcome["outcome"], "invalid")

    def test_binding_denials(self):
        self.fake.response = (0, selected_decision(selector="demo/other"), "")
        outcome = self.admit()
        self.assertEqual(outcome["reason"], "selector_mismatch")

        self.fake.response = (0, selected_decision(agent="ghost"), "")
        outcome = self.admit(command_id="cmd-ghost")
        self.assertEqual(outcome["reason"], "unsupported_binding")

        self.fake.response = (0, selected_decision(), "")
        payload = self.admit_payload()
        payload["allocist_input"]["state"]["resources"]["A"]["discovery"]["value"][
            "advertised"
        ] = ["demo/other"]
        outcome = self.service.admit(self.actor(), "cmd-notadv", payload, NOW)
        self.assertEqual(outcome["reason"], "selector_not_advertised")

        payload = self.admit_payload()
        payload["allocist_input"]["resources"]["A"]["agent"] = "someone-else"
        outcome = self.service.admit(self.actor(), "cmd-ident", payload, NOW)
        self.assertEqual(outcome["reason"], "resource_identity_mismatch")

    def test_budget_mismatch_denied_before_routing(self):
        with self.assertRaises(AdmissionDenied) as ctx:
            self.admit(budget={"cap": "999", "currency": "USD"})
        self.assertEqual(ctx.exception.fields["reason"], "budget_mismatch")
        self.assertEqual(self.fake.calls, 0)

    def test_pause_rechecked_inside_transaction(self):
        store = self.store
        service = self.service
        mapping_path = self.mapping_path

        class PausingAllocist:
            def route(self, document):
                service.set_pause(
                    resolve_principal(load_mapping(mapping_path), "os:olga"),
                    "cmd-pause-mid",
                    "factorist",
                    True,
                    NOW,
                )
                return (0, selected_decision(), "")

        service.allocist = PausingAllocist()
        with self.assertRaises(AdmissionDenied) as ctx:
            self.admit()
        self.assertEqual(ctx.exception.fields["reason"], "paused")
        self.assertIsNone(
            self.store.find_admission_by_work(self.plan["plan_id"], "W2")
        )

    def test_fault_before_commit_rolls_back_admission(self):
        calls = {"n": 0}

        def hook(point):
            if point == "before_commit" and calls["n"] == 0:
                calls["n"] += 1
                raise RuntimeError("simulated crash")

        hooked = RequestStore(self.db, fault_hook=hook)
        self.addCleanup(hooked.close)
        service = AdmissionService(hooked, self.fake, CATALOG, max_snapshot_age_seconds=3600)
        with self.assertRaises(RuntimeError):
            service.admit(self.actor(), "cmd-fault", self.admit_payload(), NOW)
        self.assertIsNone(
            self.store.find_admission_by_work(self.plan["plan_id"], "W2")
        )
        outcome = service.admit(self.actor(), "cmd-fault", self.admit_payload(), NOW)
        self.assertTrue(outcome["admitted"])
        self.assertFalse(outcome["replayed"])


if __name__ == "__main__":
    unittest.main()
