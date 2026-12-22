"""P12-RM05-F: durable final dispatch decision and scoped resume.

Offline, synthetic only. The allowance gate is rechecked serially
immediately before the sender (after preparation), so pauses,
resumes, and overrun settlements landing during preparation are
honored. Resume is bound to the allowance pool scope and blocked
by retained-unknown exposure.
"""

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.execution import ExecutionService  # noqa: E402
from factorist.store import AdmissionDenied, Forbidden, RequestStore  # noqa: E402
from test_product_allowance_pauses import KEY, WINDOW_KEY, AllowancePauseTest  # noqa: E402
from test_product_verification import FIXTURE, NOW, patched_validator  # noqa: E402


class _InterleaveClock:
    """Returns NOW; on the launch-boundary read (2nd call) runs effect."""

    def __init__(self, effect):
        self.effect = effect
        self.calls = 0

    def __call__(self):
        self.calls += 1
        if self.calls == 2 and self.effect is not None:
            self.effect()
        return NOW


class FinalDispatchTest(AllowancePauseTest):
    def _service_with_effect(self, effect):
        return ExecutionService(
            self.store, self.fake, self.target, self.adapter_path,
            Path(self.tmp.name) / "workspaces-rm05f",
            max_snapshot_age_seconds=3600,
            trusted_now_fn=_InterleaveClock(effect),
            host_adapter_binding=self.host_binding,
        )

    def _execute_w2(self, service, admitted, command_id):
        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        return service.execute(
            self.actor("os:olga"), command_id,
            {
                "admission_id": admitted["admission_id"],
                "plan_id": self.plan_id,
                "work_id": "W2",
                "product_id": "factorist",
                "selector": "demo/m",
                "expected_base_commit": self.base_commit,
                "target": {
                    "repo": "factorist",
                    "base_commit": self.base_commit,
                    "allowed_paths": ["scripts/validate_manifest.py"],
                },
                "allowed_paths": ["scripts/validate_manifest.py"],
                "freshness_evidence": {
                    "evaluated_at": FIXTURE["evaluated_at"],
                    "availability": FIXTURE["state"]["resources"]["A"]["availability"],
                    "discovery": FIXTURE["state"]["resources"]["A"]["discovery"],
                },
            },
            NOW,
        )

    def _insert_latch(self):
        raw = sqlite3.connect(self.db)
        raw.row_factory = sqlite3.Row
        row = raw.execute("SELECT budget_digest FROM allowance_reservations WHERE allowance_key=? ORDER BY created_at DESC LIMIT 1", (KEY,)).fetchone()
        plan = raw.execute("SELECT allowance_policy_digest, allowance_policy_json FROM plans WHERE product_id='factorist' ORDER BY revision DESC LIMIT 1").fetchone()
        digest = (plan["allowance_policy_digest"] if plan and plan["allowance_policy_digest"] else (row["budget_digest"] if row and row["budget_digest"] else "digest:test"))
        scope_id = "scope:factorist"
        if plan and plan["allowance_policy_json"]:
            try:
                pol = json.loads(plan["allowance_policy_json"])
                if isinstance(pol, dict) and pol.get("scope_id"):
                    scope_id = pol["scope_id"]
            except Exception:
                pass
        raw.execute(
            "INSERT OR IGNORE INTO allowance_latches VALUES (?, ?, 'factorist', ?, 'olga')",
            (KEY, WINDOW_KEY, NOW),
        )
        raw.execute("CREATE TABLE IF NOT EXISTS allowance_latch_bindings (allowance_key TEXT NOT NULL, window_key TEXT NOT NULL, product_id TEXT, policy_revision_digest TEXT, scope_id TEXT, period_key TEXT, generation INTEGER, binding TEXT, latched_at TEXT NOT NULL, latched_by TEXT NOT NULL, PRIMARY KEY (allowance_key, window_key))")
        raw.execute("INSERT OR REPLACE INTO allowance_latch_bindings VALUES (?, ?, 'factorist', ?, ?, ?, 0, 'bound_v1', ?, 'olga')", (KEY, WINDOW_KEY, digest, scope_id, WINDOW_KEY, NOW))
        raw.commit()
        raw.close()

    def test_pause_during_preparation_denied_at_final_gate(self):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        admitted = self._admit(max_bound=70)
        self.assertTrue(admitted["admitted"], admitted)
        before = self.fake.calls
        service = self._service_with_effect(self._insert_latch)
        outcome = self._execute_w2(service, admitted, "cmd-exec-rm05f-pause")
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("threshold_pause_latched", outcome["hold_reasons"])
        self.assertEqual(outcome["launches"], 0)
        self.assertEqual(outcome["internal_calls"], 0)
        self.assertEqual(self.fake.calls, before)

    def test_resume_during_preparation_allows_dispatch(self):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        admitted = self._admit(max_bound=70)
        self.assertTrue(admitted["admitted"], admitted)

        def resume():
            # Pause lands during preparation, then owner resumes it,
            # both before the final gate decision.
            self._insert_latch()
            other = RequestStore(self.db)
            try:
                other.resume_allowance(
                    self.actor("os:owner"), "cmd-resume-rm05f", KEY, NOW,
                    reason="Exposure reviewed during preparation",
                )
            finally:
                other.close()

        before = self.fake.calls
        service = self._service_with_effect(resume)
        outcome = self._execute_w2(service, admitted, "cmd-exec-rm05f-resume")
        self.assertEqual(outcome["state"], "completed", outcome)
        self.assertEqual(self.fake.calls, before + 1)
        self.assertEqual(self.store.latched_windows(KEY), set())

    def test_overrun_settlement_during_preparation_denied_final_gate(self):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        admitted = self._admit(max_bound=70)
        self.assertTrue(admitted["admitted"], admitted)
        reservation = self.store.get_allowance_reservation(KEY, "op-rm05-1")

        def settle_overrun():
            raw = sqlite3.connect(self.db)
            raw.execute(
                "INSERT INTO allowance_reservations (reservation_id, admission_id,"
                " operation_id, allowance_key, actor_id, grant_id, budget_digest, unit,"
                " denominator, windows_json, window_key, max_bound, state, created_at,"
                " updated_at) VALUES ('rsv-over-rm05f', 'adm-over-rm05f', 'op-over-rm05f',"
                " ?, 'olga', 'grant-olga', ?, 'request', 1000, ?, ?, 995, 'outstanding', ?, ?)",
                (KEY, reservation["budget_digest"], reservation["windows_json"],
                 reservation["window_key"], NOW, NOW),
            )
            raw.commit()
            raw.close()
            other = RequestStore(self.db)
            try:
                other.settle_allowance_reservation(
                    self.actor("os:olga"), KEY, "op-over-rm05f", 995, NOW,
                    window_key=WINDOW_KEY,
                )
            finally:
                other.close()

        before = self.fake.calls
        service = self._service_with_effect(settle_overrun)
        outcome = self._execute_w2(service, admitted, "cmd-exec-rm05f-overrun")
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("insufficient_capacity", outcome["hold_reasons"])
        self.assertEqual(self.fake.calls, before)

    def test_warning_only_policy_dispatches_at_threshold(self):
        self._amend_and_approve(self._policy(pause=False, warning=80))
        admitted = self._admit(max_bound=80)
        self.assertTrue(admitted["admitted"], admitted)
        self.assertTrue(admitted.get("allowance_warning"), admitted)
        before = self.fake.calls
        outcome = self._execute_w2(self.execution, admitted, "cmd-exec-rm05f-warn")
        self.assertEqual(outcome["state"], "completed", outcome)
        self.assertEqual(self.fake.calls, before + 1)
        self.assertEqual(self.store.latched_windows(KEY), set())

    def test_resume_blocked_by_retained_unknown_and_pool_scope(self):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        admitted = self._admit(max_bound=70)
        self.assertTrue(admitted["admitted"], admitted)
        self._insert_latch()
        # Other-product owner cannot resume this pool.
        doc = json.loads(self.mapping_path.read_text(encoding="utf-8"))
        doc["principals"].append({
            "external_id": "os:otherowner", "principal_id": "otherowner",
            "kind": "human", "grant_id": "grant-otherowner",
            "operations": ["read_request", "set_pause"], "products": ["other"],
            "expires_at": "2030-01-01T00:00:00Z", "revoked": False,
        })
        self.mapping_path.write_text(json.dumps(doc), encoding="utf-8")
        with self.assertRaises(Forbidden):
            self.store.resume_allowance(
                self.actor("os:otherowner"), "cmd-resume-rm05f-scope", KEY, NOW,
                reason="Wrong pool scope",
            )
        self.assertEqual(self.store.latched_windows(KEY), {WINDOW_KEY})
        # Retained-unknown exposure blocks effective resume.
        self.store.mark_allowance_unknown(self.actor("os:olga"), KEY, "op-rm05-1", NOW)
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.resume_allowance(
                self.actor("os:owner"), "cmd-resume-rm05f-unknown", KEY, NOW,
                reason="Try clear despite unknown",
            )
        self.assertEqual(ctx.exception.fields["reason"], "unknown_effects_outstanding")
        self.assertEqual(self.store.latched_windows(KEY), {WINDOW_KEY})
