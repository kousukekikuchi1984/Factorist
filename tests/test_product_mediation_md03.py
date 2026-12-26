"""P12-MD03 (#200): protected offline mediation opening/validation.

Exercises MediationService (src/factorist/mediation.py) against the
MD02 ledger: owner-decision/window/trusted-time revalidation,
independently resolved synthetic route binding, frozen payload,
exclusive expiry, and fail-closed denials with zero invocations.
Synthetic principals/clocks/resolver rows only; real adapters stay
unavailable on this path.
"""

from __future__ import annotations

import hashlib
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.execution import HostAdapterBinding  # noqa: E402
from factorist.mediation import MediationService  # noqa: E402
from factorist.store import AdmissionDenied  # noqa: E402
from test_product_capacity_windows import KEY, CapacityWindowsTest  # noqa: E402
from test_product_verification import NOW  # noqa: E402


def _digest(label):
    return hashlib.sha256(label.encode()).hexdigest()


class MediationOpenTest(CapacityWindowsTest):
    def setUp(self):
        super().setUp()
        doc = json.loads(self.mapping_path.read_text(encoding="utf-8"))
        for entry in doc["principals"]:
            if entry["external_id"] == "os:olga":
                entry["operations"] = sorted(
                    set(entry["operations"])
                    | {"open_mediation_generation", "register_mediation_request"}
                )
        self.mapping_path.write_text(json.dumps(doc), encoding="utf-8")
        self.service = MediationService(
            self.store, self.host_binding, resolver=self.evidence_resolver)

    def _setup_admitted(self, operation_id="op-md03-1"):
        self._amend_and_approve(self._policy(self._two_windows()))
        admitted = self._admit(operation_id=operation_id, command_id=f"cmd-md03-admit-{operation_id}")
        self.assertTrue(admitted["admitted"], admitted)
        reservation = self.store.get_allowance_reservation(KEY, operation_id)
        return admitted, reservation

    def _payload(self, admitted, reservation, **overrides):
        plan = self.store._conn.execute(
            "SELECT plan_digest, allowance_policy_digest FROM plans WHERE plan_id = ?",
            (self.plan_id,),
        ).fetchone()
        payload = {
            "generation_id": "gen-md03-1",
            "trial_ref": "trial-md03-1",
            "approval_ref": "approval-md03-1",
            "product_id": "factorist",
            "plan_revision_digest": plan["plan_digest"],
            "policy_digest": plan["allowance_policy_digest"],
            "admission_id": admitted["admission_id"],
            "reservation_id": reservation["reservation_id"],
            "allowance_key": reservation["allowance_key"],
            "window_key": reservation["window_key"],
            "destination_id": "dest-synthetic-1",
            "destination_digest": _digest("md03-destination"),
            "model_id": "model-synthetic-1",
            "model_variant": "v1",
            "account_ref": "acct",
            "binding_ref": "binding-md03-1",
        }
        payload.update(overrides)
        return payload

    def _load_fact(self, **field_overrides):
        fields = {
            "destination_id": "dest-synthetic-1",
            "destination_digest": _digest("md03-destination"),
            "model_id": "model-synthetic-1",
            "model_variant": "v1",
            "account_ref": "acct",
            "account_class": "free_synthetic",
            "charge_amount": 0,
            "mediation_exclusive": True,
            "launcher_agent": "codex",
            "adapter_executable": "codex-acp",
            "adapter_version": "2.13.0",
        }
        fields.update(field_overrides)
        self.evidence_resolver.load({
            "kind": "mediation_route_binding",
            "scope": {"product_id": "factorist", "plan_id": self.plan_id},
            "subject": {},
            "source_authority": "synthetic_host",
            "source_id": "binding-md03-1",
            "source_revision": "1",
            "source_content_digest": _digest("md03-binding"),
            "row_locator": "synthetic:md03:1",
            "normalized_row_digest": _digest("md03-binding-norm"),
            "observed_at": NOW,
            "fields": fields,
        })

    def _assert_no_generation(self):
        rows = self.store._conn.execute(
            "SELECT COUNT(*) FROM mediation_generations").fetchone()[0]
        self.assertEqual(rows, 0)
        self.assertEqual(self.fake.calls, 1, "denied open must cause zero invocations beyond prelude")

    def test_positive_open_expires_at_approval_plus_24h(self):
        admitted, reservation = self._setup_admitted()
        self._load_fact()
        result = self.service.open_generation(
            self.actor("os:olga"), "cmd-md03-open",
            self._payload(admitted, reservation), NOW)
        self.assertEqual(result["state"], "open")
        gen = self.store.get_mediation_generation("gen-md03-1")
        self.assertEqual(gen["expires_at"], "2026-01-02T00:00:00.000000Z")
        self.assertEqual(len(gen["route_digest"]), 64)
        self.assertEqual(self.fake.calls, 1)

    def test_missing_binding_fact_denied_zero_invocations(self):
        admitted, reservation = self._setup_admitted()
        with self.assertRaises(AdmissionDenied) as ctx:
            self.service.open_generation(
                self.actor("os:olga"), "cmd-md03-open",
                self._payload(admitted, reservation), NOW)
        self.assertEqual(ctx.exception.fields["reason"], "route_binding_unresolved")
        self._assert_no_generation()

    def test_mismatched_route_denied(self):
        admitted, reservation = self._setup_admitted()
        self._load_fact()
        with self.assertRaises(AdmissionDenied) as ctx:
            self.service.open_generation(
                self.actor("os:olga"), "cmd-md03-open",
                self._payload(admitted, reservation, model_id="model-other"), NOW)
        self.assertEqual(ctx.exception.fields["reason"], "mismatched_route")
        self._assert_no_generation()

    def test_unverified_exclusivity_and_charge_denied(self):
        admitted, reservation = self._setup_admitted()
        self._load_fact(mediation_exclusive=False)
        with self.assertRaises(AdmissionDenied) as ctx:
            self.service.open_generation(
                self.actor("os:olga"), "cmd-md03-open",
                self._payload(admitted, reservation), NOW)
        self.assertEqual(ctx.exception.fields["reason"], "fanout_unenforceable")
        self._assert_no_generation()

    def test_paid_account_fact_denied(self):
        admitted, reservation = self._setup_admitted()
        self._load_fact(charge_amount=7)
        with self.assertRaises(AdmissionDenied) as ctx:
            self.service.open_generation(
                self.actor("os:olga"), "cmd-md03-open",
                self._payload(admitted, reservation), NOW)
        self.assertEqual(ctx.exception.fields["reason"], "charge_not_zero")
        self._assert_no_generation()

    def test_opaque_host_binding_denied_even_with_valid_fact(self):
        admitted, reservation = self._setup_admitted()
        self._load_fact()
        opaque_service = MediationService(
            self.store,
            HostAdapterBinding(
                launcher_agent="codex", adapter_executable="codex-acp",
                adapter_version="2.13.0", fanout_enforcement="opaque"),
            resolver=self.evidence_resolver,
        )
        with self.assertRaises(AdmissionDenied) as ctx:
            opaque_service.open_generation(
                self.actor("os:olga"), "cmd-md03-open",
                self._payload(admitted, reservation), NOW)
        self.assertEqual(ctx.exception.fields["reason"], "fanout_unenforceable")
        self._assert_no_generation()

    def test_changed_payload_after_freeze_does_not_change_open(self):
        admitted, reservation = self._setup_admitted()
        self._load_fact()
        payload = self._payload(admitted, reservation)
        frozen = self.service.prepare_open(payload)
        payload["model_id"] = "model-evil-after-freeze"
        result = self.service.open_generation(
            self.actor("os:olga"), "cmd-md03-open", frozen, NOW)
        self.assertEqual(result["state"], "open")
        gen = self.store.get_mediation_generation("gen-md03-1")
        expected_route = self.service.validate_open(
            self.service.prepare_open(self._payload(admitted, reservation)), NOW)["route_digest"]
        self.assertEqual(gen["route_digest"], expected_route)

    def test_caller_trust_flag_rejected_at_freeze(self):
        admitted, reservation = self._setup_admitted()
        self._load_fact()
        payload = self._payload(admitted, reservation, override_trust=True)
        with self.assertRaises(AdmissionDenied) as ctx:
            self.service.prepare_open(payload)
        self.assertEqual(ctx.exception.fields["reason"], "caller_trust_flag_rejected")
        self._assert_no_generation()

    def test_expiry_is_exclusive_at_approval_plus_24h(self):
        admitted, reservation = self._setup_admitted()
        self._load_fact()
        with self.assertRaises(AdmissionDenied) as ctx:
            self.service.open_generation(
                self.actor("os:olga"), "cmd-md03-open",
                self._payload(admitted, reservation), "2026-01-02T00:00:00Z")
        self.assertEqual(ctx.exception.fields["reason"], "stale_generation")
        self._assert_no_generation()

    def test_just_before_expiry_succeeds(self):
        admitted, reservation = self._setup_admitted()
        self._load_fact()
        result = self.service.open_generation(
            self.actor("os:olga"), "cmd-md03-open",
            self._payload(admitted, reservation), "2026-01-01T23:59:59Z")
        self.assertEqual(result["state"], "open")

    def test_policy_digest_mismatch_denied(self):
        admitted, reservation = self._setup_admitted()
        self._load_fact()
        with self.assertRaises(AdmissionDenied) as ctx:
            self.service.open_generation(
                self.actor("os:olga"), "cmd-md03-open",
                self._payload(admitted, reservation, policy_digest=_digest("wrong-policy")), NOW)
        self.assertEqual(ctx.exception.fields["reason"], "mediation_scope_mismatch")
        self._assert_no_generation()

    def test_missing_owner_decision_denied(self):
        admitted, reservation = self._setup_admitted()
        self._load_fact()
        # Fresh plan revision with no run-approval grant (grants are
        # immutable, so build the unapproved binding as fixture rows).
        amended = self.approvals.amend_plan(
            self.actor("os:carol"), "cmd-md03-amend-nogrant",
            {"plan_id": self.plan_id, **self._semantic(self._policy(self._two_windows()))}, NOW,
        )
        new_plan_id = amended["plan_id"]
        new_plan = self.store._conn.execute(
            "SELECT plan_digest, allowance_policy_digest FROM plans WHERE plan_id = ?",
            (new_plan_id,),
        ).fetchone()
        conn = self.store._conn
        conn.execute(
            "INSERT INTO admissions (admission_id, evaluation_id, request_id, plan_id,"
            " work_id, product_id, resource, agent, selector, model, provider, account,"
            " profile, launcher_agent, adapter_executable, adapter_version, state,"
            " created_by, grant_id, created_at)"
            " VALUES ('adm-md03-nogrant', 'eval-md03-nogrant', 'R1', ?, 'W2', 'factorist',"
            " 'res', 'codex', 'demo/m', 'm', 'prov', 'acct', 'prof', 'codex',"
            " 'codex-acp', '2.13.0', 'admitted', 'olga', 'grant-olga', ?)",
            (new_plan_id, NOW),
        )
        conn.execute(
            "INSERT INTO allowance_reservations (reservation_id, admission_id,"
            " operation_id, allowance_key, actor_id, grant_id, budget_digest, unit,"
            " denominator, windows_json, window_key, max_bound, state, created_at,"
            " updated_at) VALUES ('rsv-md03-nogrant', 'adm-md03-nogrant', 'op-md03-nogrant', ?,"
            " 'olga', 'grant-olga', ?, 'request', 100, ?, ?, 10, 'outstanding', ?, ?)",
            (KEY, reservation["budget_digest"], reservation["windows_json"],
             reservation["window_key"], NOW, NOW),
        )
        fake_admitted = {"admission_id": "adm-md03-nogrant"}
        fake_reservation = {"reservation_id": "rsv-md03-nogrant",
                            "allowance_key": KEY,
                            "window_key": reservation["window_key"]}
        # _payload reads digests for self.plan_id; override with the new plan's.
        payload = self._payload(fake_admitted, fake_reservation)
        payload["plan_revision_digest"] = new_plan["plan_digest"]
        payload["policy_digest"] = new_plan["allowance_policy_digest"]
        # Resolver fact is scoped to the original plan; re-scope by loading
        # a second fact for the new plan is unnecessary because the
        # missing-grant check must fire before route resolution.
        with self.assertRaises(AdmissionDenied) as ctx:
            self.service.open_generation(self.actor("os:olga"), "cmd-md03-open", payload, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "missing_owner_decision")
        self._assert_no_generation()

    def test_attempt_completed_denied(self):
        admitted, reservation = self._setup_admitted()
        self._load_fact()
        existing = self.store._conn.execute(
            "SELECT * FROM attempts ORDER BY created_at DESC LIMIT 1").fetchone()
        cols = [r[1] for r in self.store._conn.execute("PRAGMA table_info(attempts)")]
        row = dict(existing)
        row.update({
            "attempt_id": "attempt-md03-done", "admission_id": admitted["admission_id"],
            "intent_id": "intent-md03-done", "state": "completed",
            "finished_at": "2026-01-01T01:00:00Z",
        })
        self.store._conn.execute(
            f"INSERT INTO attempts ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
            tuple(row[c] for c in cols),
        )
        with self.assertRaises(AdmissionDenied) as ctx:
            self.service.open_generation(
                self.actor("os:olga"), "cmd-md03-open",
                self._payload(admitted, reservation), NOW)
        self.assertEqual(ctx.exception.fields["reason"], "stale_generation")
        self._assert_no_generation()


if __name__ == "__main__":
    unittest.main()
