"""P12-AC04: per-window attribution (coverage/identity/units/usage/cutoff).

Offline, synthetic only.
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.store import AdmissionDenied
from test_product_capacity_windows import CapacityWindowsTest, KEY
from test_product_verification import FIXTURE, NOW, patched_validator


class AllowanceWindowAttributionTest(CapacityWindowsTest):
    def _execute_w2(self, admitted, command_id):
        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        return self.execution.execute(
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

    def _release_slot(self, attempt_id, suffix):
        return self.execution.reconcile(
            self.actor("os:olga"), f"cmd-reconcile-{suffix}",
            attempt_id, "accept_outcome", NOW,
        )

    def _two_windows(self):
        return [
            {"kind": "fixed", "start": "2025-01-01T00:00:00Z", "end": "2030-01-01T00:00:00Z"},
            {"kind": "rolling", "anchor_at": "2025-12-01T00:00:00Z", "duration_seconds": 2592000},
        ]

    def _per_window_evidence(self, fixed_total=20, rolling_total=99, *, identity="obs-synth-1",
                             observed_at="2025-12-31T00:00:00Z", expires_at="2027-01-01T00:00:00Z",
                             coverage="whole_attempt", unit="request", sharing="shared",
                             fixed_obs=None, rolling_obs=None):
        from factorist.entitlement import applicable_windows, normalize_allowance_policy
        from factorist.approvals import compute_plan_digests
        policy = self._policy(self._two_windows(), denominator=100)
        normalized = normalize_allowance_policy(policy, approved_budget_digest=policy["budget_revision_digest"], approved_currency="USD")
        # NOW is 2026-01-01T00:00:00Z
        from factorist.freshness import to_epoch
        windows = applicable_windows(normalized, to_epoch(NOW))
        fixed_key = [w["key"] for w in windows if w["kind"] == "fixed"][0]
        rolling_key = [w["key"] for w in windows if w["kind"] == "rolling"][0]
        def mk(key, total, obs_at):
            return {
                "window_key": key,
                "identity": identity,
                "coverage": coverage,
                "unit": unit,
                "value": 0 if sharing == "shared" else total,
                "other_consumption": total if sharing == "shared" else 0,
                "observed_at": obs_at,
                "expires_at": expires_at,
            }
        base = {
            "status": "measured",
            "source_kind": "provider_entitlement",
            "per_window": {
                fixed_key: mk(fixed_key, fixed_total, (fixed_obs or observed_at)),
                rolling_key: mk(rolling_key, rolling_total, (rolling_obs or observed_at)),
            },
        }
        return base

    def test_overlapping_windows_bound10_fails_for_exhausted_window(self):
        self._amend_and_approve(self._policy(self._two_windows(), denominator=100))
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit(max_bound=10, evidence=self._per_window_evidence(fixed_total=20, rolling_total=99))
        self.assertEqual(ctx.exception.fields["reason"], "insufficient_capacity")

    def test_overlapping_windows_bound10_fails_in_either_ordering(self):
        # reverse policy order
        windows = list(reversed(self._two_windows()))
        self._amend_and_approve(self._policy(windows, denominator=100))
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit(max_bound=10, evidence=self._per_window_evidence(fixed_total=20, rolling_total=99))
        self.assertEqual(ctx.exception.fields["reason"], "insufficient_capacity")

    def test_valid_control_at_90(self):
        self._amend_and_approve(self._policy(self._two_windows(), denominator=100))
        admitted = self._admit(max_bound=10, evidence=self._per_window_evidence(fixed_total=20, rolling_total=90))
        self.assertTrue(admitted["admitted"], admitted)

    def test_missing_identity_rejected(self):
        self._amend_and_approve(self._policy(self._two_windows(), denominator=100))
        ev = self._per_window_evidence()
        fixed_key = [k for k in ev["per_window"].keys() if k.startswith("1735689600")][0]
        del ev["per_window"][fixed_key]["identity"]
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit(evidence=ev)
        self.assertIn(ctx.exception.fields["reason"], ("ambiguous_sharing", "unknown_consumption"))

    def test_missing_window_observation_rejected(self):
        self._amend_and_approve(self._policy(self._two_windows(), denominator=100))
        ev = self._per_window_evidence()
        fixed_key = [k for k in ev["per_window"].keys() if k.startswith("1735689600")][0]
        del ev["per_window"][fixed_key]
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit(evidence=ev)
        self.assertIn(ctx.exception.fields["reason"], ("ambiguous_sharing", "unknown_consumption", "partial_coverage"))

    def test_stale_cutoff_rejected(self):
        self._amend_and_approve(self._policy(self._two_windows(), denominator=100))
        ev = self._per_window_evidence(expires_at="2025-01-01T00:00:00Z")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit(evidence=ev)
        self.assertEqual(ctx.exception.fields["reason"], "stale_evidence")

    def test_shared_aggregate_requires_proof(self):
        self._amend_and_approve(self._policy(self._two_windows(), denominator=100))
        # no covers_all_windows / covers_windows / per_window => ambiguous
        ev = {
            "status": "measured", "value": 0, "unit": "request",
            "coverage": "whole_attempt", "source_kind": "provider_entitlement",
            "identity": "obs-synth-1", "observed_at": "2025-12-31T00:00:00Z",
            "expires_at": "2027-01-01T00:00:00Z", "other_consumption": 20,
        }
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit(evidence=ev)
        self.assertIn(ctx.exception.fields["reason"], ("ambiguous_sharing", "partial_coverage"))

    def test_shared_aggregate_with_covers_all_windows_rejected(self):
        # TB05: covers_all_windows flag alone is insufficient; a valid
        # explicit proof binding exact period set/pool/scope/unit/usage/
        # validity/cutoff is required.
        self._amend_and_approve(self._policy(self._two_windows(), denominator=100))
        ev = {
            "status": "measured", "value": 0, "unit": "request",
            "coverage": "whole_attempt", "source_kind": "provider_entitlement",
            "identity": "obs-synth-1", "observed_at": "2025-12-31T00:00:00Z",
            "expires_at": "2027-01-01T00:00:00Z", "other_consumption": 20,
            "covers_all_windows": True,
        }
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit(max_bound=10, evidence=ev)
        self.assertIn(ctx.exception.fields["reason"], ("ambiguous_sharing", "partial_coverage"))
        rows = self.store._conn.execute(
            "SELECT COUNT(*) FROM allowance_reservations").fetchone()[0]
        self.assertEqual(rows, 0)

    def _aggregate_evidence(self, fixed_total=20, rolling_total=90, *, observed_at="2025-12-31T00:00:00Z", expires_at="2027-01-01T00:00:00Z", proof=None, omit_proof=False):
        # For aggregate proof tests the shared usage is the maximum
        # consumption across both periods (conservative common aggregate).
        from factorist.entitlement import applicable_windows, normalize_allowance_policy
        from factorist.freshness import to_epoch
        policy = self._policy(self._two_windows(), denominator=100)
        normalized = normalize_allowance_policy(policy, approved_budget_digest=policy["budget_revision_digest"], approved_currency="USD")
        ws = applicable_windows(normalized, to_epoch(NOW))
        keys = [w["key"] for w in ws]
        other = max(fixed_total, rolling_total)
        ev = {
            "status": "measured", "value": 0, "unit": "request",
            "coverage": "whole_attempt", "source_kind": "provider_entitlement",
            "identity": "obs-synth-1", "observed_at": observed_at,
            "expires_at": expires_at, "other_consumption": other,
        }
        if not omit_proof:
            ev["coverage_proof"] = proof or {
                "window_keys": keys,
                "allowance_key": policy["allowance_key"],
                "scope_id": policy["scope_id"],
                "unit": "request",
                "value": 0,
                "other_consumption": other,
                "observed_at": observed_at,
                "expires_at": expires_at,
            }
        return ev

    def test_tb05_aggregate_proof_accepted_at_20_and_90(self):
        self._amend_and_approve(self._policy(self._two_windows(), denominator=100))
        admitted = self._admit(max_bound=10, evidence=self._aggregate_evidence(fixed_total=20, rolling_total=90))
        self.assertTrue(admitted["admitted"], admitted)

    def test_tb05_aggregate_proof_rejected_missing_incomplete_mismatched(self):
        from factorist.entitlement import applicable_windows, normalize_allowance_policy
        from factorist.freshness import to_epoch
        policy = self._policy(self._two_windows(), denominator=100)
        normalized = normalize_allowance_policy(policy, approved_budget_digest=policy["budget_revision_digest"], approved_currency="USD")
        ws = applicable_windows(normalized, to_epoch(NOW))
        keys = [w["key"] for w in ws]
        base = {"window_keys": keys, "allowance_key": policy["allowance_key"], "scope_id": policy["scope_id"], "unit": "request", "value": 0, "other_consumption": 20, "observed_at": "2025-12-31T00:00:00Z", "expires_at": "2027-01-01T00:00:00Z"}
        cases = [
            ("missing", self._aggregate_evidence(omit_proof=True), ("partial_coverage", "ambiguous_sharing")),
            ("incomplete", self._aggregate_evidence(proof={"window_keys": keys, "allowance_key": policy["allowance_key"]}), ("partial_coverage",)),
            ("mismatched_pool", self._aggregate_evidence(proof={**base, "allowance_key": "allowance:wrong"}), ("ambiguous_sharing",)),
            ("mismatched_scope", self._aggregate_evidence(proof={**base, "scope_id": "scope:other"}), ("ambiguous_sharing",)),
            ("mismatched_unit", self._aggregate_evidence(proof={**base, "unit": "usd"}), ("incompatible_unit", "ambiguous_sharing")),
            ("mismatched_period_set", self._aggregate_evidence(proof={**base, "window_keys": [keys[0]]}), ("partial_coverage",)),
            ("mismatched_value", self._aggregate_evidence(proof={**base, "value": 99}), ("ambiguous_sharing",)),
            ("covers_windows_only", {**self._aggregate_evidence(omit_proof=True), "covers_windows": keys}, ("partial_coverage",)),
            ("unhashable_window_keys", self._aggregate_evidence(proof={**base, "window_keys": [{}]}), ("partial_coverage",)),
            ("contradictory_covers_windows", {**self._aggregate_evidence(proof=base), "covers_windows": ["bogus:1:2"]}, ("partial_coverage",)),
        ]
        for name, ev, expected in cases:
            with self.subTest(name=name):
                self._amend_and_approve(self._policy(self._two_windows(), denominator=100))
                before = self.store._conn.execute("SELECT COUNT(*) FROM allowance_reservations").fetchone()[0]
                with self.assertRaises(AdmissionDenied) as ctx:
                    self._admit(command_id=f"cmd-tb05-{name}", operation_id=f"op-tb05-{name}", evidence=ev)
                self.assertIn(ctx.exception.fields["reason"], expected)
                after = self.store._conn.execute("SELECT COUNT(*) FROM allowance_reservations").fetchone()[0]
                self.assertEqual(before, after)

    def test_dispatch_rechecks_expiry_per_window(self):
        self._amend_and_approve(self._policy(self._two_windows(), denominator=100))
        ev = self._per_window_evidence(fixed_total=0, rolling_total=0, expires_at="2026-01-01T00:00:01Z")
        admitted = self._admit(max_bound=1, evidence=ev)
        self.assertTrue(admitted["admitted"], admitted)
        gate = self.store.allowance_dispatch_gate(self.actor("os:olga"), admitted["admission_id"], now="2026-01-01T00:00:02Z")
        self.assertEqual(gate["outcome"], "deny")
        self.assertEqual(gate["reason"], "stale_evidence")

    def test_equal_cutoffs_per_window_and_settlement_sides(self):
        # Both windows use same cutoff; settlement before cutoff is not double-counted,
        # settlement after cutoff is counted once.
        self._amend_and_approve(self._policy(self._two_windows(), denominator=100))
        first = self._admit(command_id="cmd-ac04-eq-1", operation_id="op-ac04-eq-1", max_bound=10,
                            evidence=self._per_window_evidence(fixed_total=0, rolling_total=0))
        self.assertTrue(first["admitted"], first)
        outcome = self._execute_w2(first, "cmd-exec-ac04-eq-1")
        self._release_slot(outcome["attempt_id"], "ac04-eq-1")
        # settle before cutoff
        reservation = self.store.get_allowance_reservation(KEY, "op-ac04-eq-1")
        self.store.settle_allowance_reservation(self.actor("os:olga"), KEY, "op-ac04-eq-1", 50, "2025-12-30T00:00:00Z", window_key=reservation["window_key"])
        self._amend_and_approve(self._policy(self._two_windows(), denominator=100))
        admitted = self._admit(command_id="cmd-ac04-eq-2", operation_id="op-ac04-eq-2", max_bound=10,
                               evidence=self._per_window_evidence(fixed_total=50, rolling_total=50, observed_at="2025-12-31T00:00:00Z"))
        self.assertTrue(admitted["admitted"], admitted)
        # settlement after cutoff: should be counted once (makes remaining tight)
        outcome2 = self._execute_w2(admitted, "cmd-exec-ac04-eq-2")
        self._release_slot(outcome2["attempt_id"], "ac04-eq-2")
        res2 = self.store.get_allowance_reservation(KEY, "op-ac04-eq-2")
        self.store.settle_allowance_reservation(self.actor("os:olga"), KEY, "op-ac04-eq-2", 45, "2026-01-01T00:00:00Z", window_key=res2["window_key"])
        self._amend_and_approve(self._policy(self._two_windows(), denominator=100))
        # aggregate as-of cutoff misses post-cutoff 45; confirmed(after cutoff)=45, external=50 => 95 used
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit(command_id="cmd-ac04-eq-3", operation_id="op-ac04-eq-3", max_bound=10,
                        evidence=self._per_window_evidence(fixed_total=50, rolling_total=50, observed_at="2025-12-31T00:00:00Z"))
        self.assertEqual(ctx.exception.fields["reason"], "insufficient_capacity")

    def test_independent_per_window_usage(self):
        policy = self._policy(self._two_windows(), denominator=100)
        policy["sharing"] = "independent"
        self._amend_and_approve(policy)
        # Independent: own measured value per window; cutoff does not filter local settlements.
        admitted = self._admit(max_bound=10, evidence=self._per_window_evidence(fixed_total=0, rolling_total=0, sharing="independent"))
        self.assertTrue(admitted["admitted"], admitted)

    def test_single_window_legacy_compatibility(self):
        # Single-window legacy evidence (no identity/covers_all_windows) remains accepted.
        self._amend_and_approve(self._policy([{"kind":"fixed","start":"2025-01-01T00:00:00Z","end":"2030-01-01T00:00:00Z"}], denominator=100))
        ev = {
            "status": "measured", "value": 0, "unit": "request",
            "coverage": "whole_attempt", "source_kind": "provider_entitlement",
            "observed_at": "2025-12-31T00:00:00Z", "expires_at": "2027-01-01T00:00:00Z",
            "other_consumption": 0,
        }
        admitted = self._admit(evidence=ev)
        self.assertTrue(admitted["admitted"], admitted)

    def test_per_window_empty_wrapper_rejected(self):
        # Blocking 1 regression: per-window wrappers must not inherit aggregate fields.
        self._amend_and_approve(self._policy(self._two_windows(), denominator=100))
        from factorist.entitlement import applicable_windows, normalize_allowance_policy
        from factorist.freshness import to_epoch
        policy = self._policy(self._two_windows(), denominator=100)
        normalized = normalize_allowance_policy(policy, approved_budget_digest=policy["budget_revision_digest"], approved_currency="USD")
        windows = applicable_windows(normalized, to_epoch(NOW))
        ev = {
            "status": "measured",
            "source_kind": "provider_entitlement",
            "value": 0,
            "other_consumption": 0,
            "observed_at": "2025-12-31T00:00:00Z",
            "expires_at": "2027-01-01T00:00:00Z",
            "coverage": "whole_attempt",
            "unit": "request",
            "identity": "obs-synth-1",
            "per_window": {w["key"]: {} for w in windows},
        }
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit(evidence=ev)
        self.assertIn(ctx.exception.fields["reason"], ("ambiguous_sharing", "unknown_consumption", "partial_coverage"))

    def test_dispatch_denies_missing_observation_after_rolling_rollover(self):
        # Blocking 2 regression: rolling rollover cannot reuse old-window attribution.
        # TB05: use explicit per-window proof (covers_all_windows flag is insufficient).
        rolling_only = [{"kind": "rolling", "anchor_at": "2025-12-01T00:00:00Z", "duration_seconds": 2592000}]
        self._amend_and_approve(self._policy(rolling_only, denominator=100))
        from factorist.entitlement import applicable_windows, normalize_allowance_policy
        from factorist.freshness import to_epoch
        policy = self._policy(rolling_only, denominator=100)
        normalized = normalize_allowance_policy(policy, approved_budget_digest=policy["budget_revision_digest"], approved_currency="USD")
        windows = applicable_windows(normalized, to_epoch(NOW))
        self.assertEqual(len(windows), 1)
        wk = windows[0]["key"]
        ev = {
            "status": "measured",
            "source_kind": "provider_entitlement",
            "per_window": {
                wk: {
                    "window_key": wk,
                    "identity": "obs-synth-1",
                    "coverage": "whole_attempt",
                    "unit": "request",
                    "value": 0,
                    "other_consumption": 0,
                    "observed_at": "2025-12-31T00:00:00Z",
                    "expires_at": "2027-03-01T00:00:00Z",
                }
            },
        }
        admitted = self._admit(max_bound=1, evidence=ev)
        self.assertTrue(admitted["admitted"], admitted)
        gate = self.store.allowance_dispatch_gate(self.actor("os:olga"), admitted["admission_id"], now="2026-02-01T00:00:00Z")
        self.assertEqual(gate["outcome"], "deny")
        self.assertEqual(gate["reason"], "ambiguous_sharing")
