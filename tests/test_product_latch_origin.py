"""P12-TB06: latch origin binding / legacy-latch preservation / resume revalidation."""

import json
import sqlite3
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
        # latch for same window but with a different policy revision
        self._bound_latch(policy_digest="digest:old", scope_id="scope:factorist")
        out = self.store.resume_allowance(self.actor("os:owner"), "cmd-tb06-policy", KEY, NOW, reason="reviewed")
        self.assertEqual(out["cleared"], [])
        self.assertEqual(out["preserved"][0]["reason"], "policy_replaced")
        self.assertEqual(self.store.latched_windows(KEY), {WINDOW_KEY})


    def test_ambiguous_historical_rows_block(self):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        admitted = self._admit(max_bound=70)
        self.assertTrue(admitted["admitted"], admitted)
        # bind latch but with mismatched policy digest against reservation
        self._bound_latch(policy_digest="digest:mismatch", scope_id="scope:factorist")
        out = self.store.resume_allowance(self.actor("os:owner"), "cmd-tb06-ambiguous", KEY, NOW, reason="reviewed")
        self.assertEqual(out["cleared"], [])
        self.assertIn(out["preserved"][0]["reason"], ("policy_replaced", "ambiguous_historical_latch"))
        self.assertEqual(self.store.latched_windows(KEY), {WINDOW_KEY})

    def test_repair_path_records_history_no_clear_no_launch(self):
        raw = sqlite3.connect(self.db)
        raw.execute("INSERT INTO allowance_latches VALUES (?, ?, 'factorist', ?, 'olga')", (KEY, WINDOW_KEY, NOW))
        raw.commit(); raw.close()
        before = self.fake.calls
        out = self.store.repair_allowance_latch(
            self.actor("os:owner"), "cmd-tb06-repair",
            {"allowance_key": KEY, "window_key": WINDOW_KEY},
            NOW, reason="manual audit")
        self.assertTrue(out["repaired"])
        self.assertEqual(self.store.latched_windows(KEY), {WINDOW_KEY})
        self.assertEqual(self.fake.calls, before)
        # still preserved on resume (no auto-reauthorization)
        resumed = self.store.resume_allowance(self.actor("os:owner"), "cmd-tb06-resume-after-repair", KEY, NOW, reason="reviewed")
        self.assertEqual(resumed["cleared"], [])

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
