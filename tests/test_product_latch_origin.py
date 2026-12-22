"""P12-TB06: latch origin binding / legacy-latch preservation / resume revalidation."""

import json
import os
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.store import AdmissionDenied, RequestStore
from test_product_allowance_pauses import AllowancePauseTest, KEY, WINDOW_KEY, NOW


class LatchOriginTB06Test(AllowancePauseTest):

    def _bound_latch(self, policy_digest=None, scope_id="scope:factorist", period_key=WINDOW_KEY, generation=0, product_id="factorist", window_key=WINDOW_KEY):
        raw = sqlite3.connect(self.db)
        raw.row_factory = sqlite3.Row
        if policy_digest is None:
            row = raw.execute("SELECT budget_digest FROM allowance_reservations WHERE allowance_key=? ORDER BY created_at DESC LIMIT 1", (KEY,)).fetchone()
            policy_digest = row["budget_digest"] if row and row["budget_digest"] else "digest:test"
        raw.execute("CREATE TABLE IF NOT EXISTS allowance_latch_bindings (allowance_key TEXT NOT NULL, window_key TEXT NOT NULL, product_id TEXT, policy_revision_digest TEXT, scope_id TEXT, period_key TEXT, generation INTEGER, binding TEXT, latched_at TEXT NOT NULL, latched_by TEXT NOT NULL, PRIMARY KEY (allowance_key, window_key))")
        raw.execute("INSERT OR REPLACE INTO allowance_latches VALUES (?, ?, ?, ?, 'olga')", (KEY, window_key, product_id, NOW))
        raw.execute("INSERT OR REPLACE INTO allowance_latch_bindings VALUES (?, ?, ?, ?, ?, ?, ?, 'bound_v1', ?, 'olga')", (KEY, window_key, product_id, policy_digest, scope_id, period_key, generation, NOW))
        raw.commit(); raw.close()

    def test_legacy_unbound_latch_preserved_with_stable_reason(self):
        raw = sqlite3.connect(self.db)
        raw.execute("INSERT INTO allowance_latches VALUES (?, ?, 'factorist', ?, 'olga')", (KEY, WINDOW_KEY, NOW))
        raw.commit(); raw.close()
        before = self.fake.calls
        out = self.store.resume_allowance(self.actor("os:owner"), "cmd-tb06-legacy", KEY, NOW, reason="reviewed")
        self.assertFalse(out["replayed"])
        self.assertEqual(out["cleared"], [])
        self.assertEqual(out["preserved"], [{"window_key": WINDOW_KEY, "reason": "unbound_legacy_latch"}])
        self.assertEqual(self.store.latched_windows(KEY), {WINDOW_KEY})
        self.assertEqual(self.fake.calls, before)

    def test_verifiable_bound_latch_no_reservation_clears(self):
        self._bound_latch()
        before = self.fake.calls
        out = self.store.resume_allowance(self.actor("os:owner"), "cmd-tb06-bound-clear", KEY, NOW, reason="reviewed")
        self.assertEqual(out["cleared"], [WINDOW_KEY])
        self.assertEqual(out.get("preserved", []), [])
        self.assertEqual(self.store.latched_windows(KEY), set())
        self.assertEqual(self.fake.calls, before)

    def test_expired_period_latch_preserved(self):
        self._bound_latch(period_key="100:200", window_key="100:200")
        out = self.store.resume_allowance(self.actor("os:owner"), "cmd-tb06-expired", KEY, NOW, reason="reviewed")
        self.assertEqual(out["cleared"], [])
        self.assertEqual(out["preserved"][0]["reason"], "window_expired")
        self.assertIn("100:200", self.store.latched_windows(KEY))

    def test_policy_replacement_blocks_bound_resume(self):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        admitted = self._admit(max_bound=70)
        self.assertTrue(admitted["admitted"], admitted)
        # real policy replacement: amend+approve a different allowance policy
        real_old_digest = None
        raw = sqlite3.connect(self.db)
        raw.row_factory = sqlite3.Row
        row = raw.execute("SELECT allowance_policy_digest FROM plans WHERE plan_id=?", (admitted["plan_id"],)).fetchone()
        if row:
            real_old_digest = row["allowance_policy_digest"]
        raw.close()
        self.assertTrue(real_old_digest)
        self._bound_latch(policy_digest=real_old_digest, scope_id="scope:factorist")
        # replace with a materially different policy (different warning threshold)
        self._amend_and_approve(self._policy(pause=True, warning=50))
        out = self.store.resume_allowance(self.actor("os:owner"), "cmd-tb06-policy", KEY, NOW, reason="reviewed")
        self.assertEqual(out["cleared"], [])
        self.assertEqual(out["preserved"][0]["reason"], "policy_replaced")
        self.assertEqual(self.store.latched_windows(KEY), {WINDOW_KEY})


    def test_ambiguous_historical_rows_block(self):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        admitted = self._admit(max_bound=70)
        self.assertTrue(admitted["admitted"], admitted)
        # two outstanding reservations for same allowance/window with different
        # policy digests (ambiguous historical context) => preserve.
        raw = sqlite3.connect(self.db)
        raw.row_factory = sqlite3.Row
        base = dict(raw.execute("SELECT * FROM allowance_reservations WHERE admission_id=?", (admitted["admission_id"],)).fetchone())
        raw.close()
        # insert a conflicting outstanding reservation row (different operation/digest)
        raw = sqlite3.connect(self.db)
        raw.execute(
            """INSERT INTO allowance_reservations
            (reservation_id, admission_id, operation_id, allowance_key, actor_id, grant_id, budget_digest, unit, denominator,
             windows_json, window_key, max_bound, state, confirmed_amount, settled_window_key, overrun, request_bound,
             warning_threshold, hard_limit, pause_on_threshold, allowance_warning, external_consumption, external_observed_at,
             window_observations_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'outstanding', NULL, NULL, 0, ?, ?, ?, ?, 0, 0, NULL, ?, ?, ?)""",
            ("res-conflict", "adm-conflict", "op-conflict", base["allowance_key"], base["actor_id"], base["grant_id"],
             "digest:conflicting-policy", base["unit"], base["denominator"], base["windows_json"], base["window_key"], base["max_bound"],
             base["request_bound"], base["warning_threshold"], base["hard_limit"], base["pause_on_threshold"],
             base["window_observations_json"], base["created_at"], base["updated_at"]),
        )
        raw.commit(); raw.close()
        self._bound_latch(policy_digest=base["budget_digest"], scope_id="scope:factorist")
        out = self.store.resume_allowance(self.actor("os:owner"), "cmd-tb06-ambiguous", KEY, NOW, reason="reviewed")
        self.assertEqual(out["cleared"], [])
        self.assertEqual(out["preserved"][0]["reason"], "ambiguous_historical_latch")
        self.assertEqual(self.store.latched_windows(KEY), {WINDOW_KEY})

    def test_repair_path_binds_legacy_latch_from_approved_plan_without_explicit_metadata(self):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        admitted = self._admit(max_bound=70)
        self.assertTrue(admitted["admitted"], admitted)
        # legacy latch: no binding row, no reservation context needed for repair lookup
        raw = sqlite3.connect(self.db)
        raw.execute("INSERT INTO allowance_latches VALUES (?, ?, 'factorist', ?, 'olga')", (KEY, WINDOW_KEY, NOW))
        raw.commit(); raw.close()
        before = self.fake.calls
        out = self.store.repair_allowance_latch(
            self.actor("os:owner"), "cmd-tb06-repair-cli-shape",
            {"allowance_key": KEY, "window_key": WINDOW_KEY},
            NOW, reason="manual audit")
        self.assertTrue(out["repaired"])
        self.assertEqual(out["binding"], "bound_v1")
        self.assertEqual(self.store.latched_windows(KEY), {WINDOW_KEY})
        self.assertEqual(self.fake.calls, before)
        resumed = self.store.resume_allowance(self.actor("os:owner"), "cmd-tb06-resume-after-repair-cli", KEY, NOW, reason="reviewed")
        self.assertEqual(resumed["cleared"], [WINDOW_KEY])
        self.assertEqual(self.store.latched_windows(KEY), set())
        self.assertEqual(self.fake.calls, before)

    def test_repair_null_product_legacy_latch_then_resume_clears(self):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        admitted = self._admit(max_bound=70)
        self.assertTrue(admitted["admitted"], admitted)
        # migrated legacy latch shape: product_id NULL, no binding row
        raw = sqlite3.connect(self.db)
        raw.execute("INSERT INTO allowance_latches (allowance_key, window_key, product_id, latched_at, latched_by) VALUES (?, ?, NULL, ?, 'olga')", (KEY, WINDOW_KEY, NOW))
        raw.commit(); raw.close()
        before = self.fake.calls
        out = self.store.repair_allowance_latch(
            self.actor("os:owner"), "cmd-tb06-repair-null-product",
            {"allowance_key": KEY, "window_key": WINDOW_KEY},
            NOW, reason="manual audit")
        self.assertTrue(out["repaired"])
        self.assertEqual(out["binding"], "bound_v1")
        self.assertEqual(self.store.latched_windows(KEY), {WINDOW_KEY})
        self.assertEqual(self.fake.calls, before)
        resumed = self.store.resume_allowance(self.actor("os:owner"), "cmd-tb06-resume-null-product", KEY, NOW, reason="reviewed")
        self.assertEqual(resumed["cleared"], [WINDOW_KEY])
        self.assertEqual(resumed["preserved"], [])
        self.assertEqual(self.store.latched_windows(KEY), set())
        self.assertEqual(self.fake.calls, before)

    def test_repair_null_product_legacy_latch_no_reservation_resolves_from_approved_plan(self):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        # no reservation; migrated legacy latch has NULL product and no binding
        raw = sqlite3.connect(self.db)
        raw.execute("INSERT INTO allowance_latches (allowance_key, window_key, product_id, latched_at, latched_by) VALUES (?, ?, NULL, ?, 'olga')", (KEY, WINDOW_KEY, NOW))
        raw.commit(); raw.close()
        before = self.fake.calls
        out = self.store.repair_allowance_latch(
            self.actor("os:owner"), "cmd-tb06-repair-null-no-res",
            {"allowance_key": KEY, "window_key": WINDOW_KEY},
            NOW, reason="manual audit")
        self.assertTrue(out["repaired"])
        self.assertEqual(out["binding"], "bound_v1")
        self.assertEqual(self.store.latched_windows(KEY), {WINDOW_KEY})
        self.assertEqual(self.fake.calls, before)
        resumed = self.store.resume_allowance(self.actor("os:owner"), "cmd-tb06-resume-null-no-res", KEY, NOW, reason="reviewed")
        self.assertEqual(resumed["cleared"], [WINDOW_KEY])
        self.assertEqual(resumed["preserved"], [])
        self.assertEqual(self.store.latched_windows(KEY), set())
        self.assertEqual(self.fake.calls, before)

    def test_repair_null_product_legacy_latch_does_not_bind_out_of_scope_plan(self):
        # approved plan exists for a different product with same allowance key
        self._amend_and_approve(self._policy(pause=True, warning=80))
        # retarget the approved plan/policy to another product by direct synthetic setup
        raw = sqlite3.connect(self.db)
        raw.row_factory = sqlite3.Row
        plan = dict(raw.execute("SELECT * FROM plans ORDER BY revision DESC LIMIT 1").fetchone())
        pol = json.loads(plan["allowance_policy_json"])
        pol["allowance_key"] = KEY
        raw.execute("DROP TRIGGER IF EXISTS plans_no_update")
        raw.execute("UPDATE plans SET product_id='other-product', allowance_policy_json=? WHERE plan_id=?", (json.dumps(pol), plan["plan_id"]))
        raw.execute("INSERT INTO allowance_latches (allowance_key, window_key, product_id, latched_at, latched_by) VALUES (?, ?, NULL, ?, 'olga')", (KEY, WINDOW_KEY, NOW))
        raw.commit(); raw.close()
        before = self.fake.calls
        out = self.store.repair_allowance_latch(
            self.actor("os:owner"), "cmd-tb06-repair-out-of-scope",
            {"allowance_key": KEY, "window_key": WINDOW_KEY},
            NOW, reason="manual audit")
        # must not bind out-of-scope product; latch remains unbound legacy
        self.assertFalse(out["repaired"])
        self.assertEqual(out.get("binding"), None)
        raw = sqlite3.connect(self.db)
        raw.row_factory = sqlite3.Row
        latch = dict(raw.execute("SELECT * FROM allowance_latches WHERE allowance_key=? AND window_key=?", (KEY, WINDOW_KEY)).fetchone())
        binding = raw.execute("SELECT * FROM allowance_latch_bindings WHERE allowance_key=? AND window_key=?", (KEY, WINDOW_KEY)).fetchone()
        raw.close()
        self.assertIsNone(latch["product_id"])
        self.assertTrue(binding is None or binding["binding"] is None)
        self.assertEqual(self.fake.calls, before)
        resumed = self.store.resume_allowance(self.actor("os:owner"), "cmd-tb06-resume-out-of-scope", KEY, NOW, reason="reviewed")
        self.assertEqual(resumed["cleared"], [])

    def test_cli_repair_allowance_latch_binds_legacy_latch(self):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        admitted = self._admit(max_bound=70)
        self.assertTrue(admitted["admitted"], admitted)
        raw = sqlite3.connect(self.db)
        raw.execute("INSERT INTO allowance_latches VALUES (?, ?, 'factorist', ?, 'olga')", (KEY, WINDOW_KEY, NOW))
        raw.commit(); raw.close()
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "src")
        cmd = [sys.executable, "-m", "factorist.cli",
               "--db", str(self.db),
               "--mapping", str(self.mapping_path),
               "--external-id", "os:owner",
               "repair-allowance-latch",
               "--command-id", "cmd-tb06-cli-repair",
               "--allowance-key", KEY,
               "--window-key", WINDOW_KEY,
               "--reason", "manual audit"]
        proc = subprocess.run(cmd, cwd=str(ROOT), env=env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["repaired"])
        self.assertEqual(payload["binding"], "bound_v1")
        # subsequent authorized resume clears
        cmd2 = [sys.executable, "-m", "factorist.cli",
               "--db", str(self.db),
               "--mapping", str(self.mapping_path),
               "--external-id", "os:owner",
               "resume-allowance",
               "--command-id", "cmd-tb06-cli-resume",
               "--allowance-key", KEY,
               "--reason", "reviewed"]
        proc2 = subprocess.run(cmd2, cwd=str(ROOT), env=env, capture_output=True, text=True)
        self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
        payload2 = json.loads(proc2.stdout)
        self.assertTrue(payload2["ok"])
        self.assertEqual(payload2["cleared"], [WINDOW_KEY])

    def test_repair_path_records_history_no_clear_no_launch(self):
        raw = sqlite3.connect(self.db)
        raw.execute("INSERT INTO allowance_latches VALUES (?, ?, 'factorist', ?, 'olga')", (KEY, WINDOW_KEY, NOW))
        raw.commit(); raw.close()
        before = self.fake.calls
        out = self.store.repair_allowance_latch(
            self.actor("os:owner"), "cmd-tb06-repair",
            {"allowance_key": KEY, "window_key": WINDOW_KEY,
             "policy_revision_digest": "digest:manual-verified", "scope_id": "scope:factorist", "period_key": WINDOW_KEY},
            NOW, reason="manual audit")
        self.assertTrue(out["repaired"])
        self.assertEqual(out["binding"], "bound_v1")
        self.assertEqual(self.store.latched_windows(KEY), {WINDOW_KEY})
        self.assertEqual(self.fake.calls, before)
        # repair binds origin metadata but does not clear/reauthorize/launch;
        # a subsequent authorized resume clears it.
        resumed = self.store.resume_allowance(self.actor("os:owner"), "cmd-tb06-resume-after-repair", KEY, NOW, reason="reviewed")
        self.assertEqual(resumed["cleared"], [WINDOW_KEY])
        self.assertEqual(resumed["preserved"], [])
        self.assertEqual(self.fake.calls, before)

    def test_replay_resume_does_not_clear_newer_state(self):
        self._bound_latch()
        first = self.store.resume_allowance(self.actor("os:owner"), "cmd-tb06-replay", KEY, NOW, reason="reviewed")
        self.assertEqual(first["cleared"], [WINDOW_KEY])
        # recreate latch (newer state)
        self._bound_latch()
        replay = self.store.resume_allowance(self.actor("os:owner"), "cmd-tb06-replay", KEY, NOW, reason="reviewed")
        self.assertTrue(replay["replayed"])
        # replay must not clear the newer latch
        self.assertEqual(self.store.latched_windows(KEY), {WINDOW_KEY})


if __name__ == "__main__":
    unittest.main()
