"""P12-TB01: frozen trust-boundary acceptance vectors (offline, synthetic).

Validates tests/fixtures/trust-boundary-vectors.json structurally
in CI and runs the runnable probes. Expected outcomes are frozen
in the fixture (authored independently of the product decisions
under test). Vectors whose owning TB issue has not landed yet
are expected failures naming that issue; they turn green exactly
when the owning PR implements the behavior.
"""

import json
import sqlite3
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.store import AdmissionDenied
from test_product_allowance_pauses import KEY, WINDOW_KEY, AllowancePauseTest
from test_product_allowance_window_attribution import AllowanceWindowAttributionTest
from test_product_reconciliation import BillingReconciliationTest
from test_product_reconciliation_corrections import ReconciliationCorrectionTest
from test_product_verification import NOW

FIXTURE = ROOT / "tests" / "fixtures" / "trust-boundary-vectors.json"
STAGES = {
    "route_and_request_cap", "quota", "resume",
    "observed_execution", "external_usage", "artifact_and_disclosure",
}
PROBE_MODULES = {
    "ResolverProbeTest": "test_trust_boundary_vectors",
    "CoversAllFlagProbeTest": "test_trust_boundary_vectors",
    "LegacyLatchProbeTest": "test_trust_boundary_vectors",
    "BillingAmountProbeTest": "test_trust_boundary_vectors",
    "CorrectionAmountProbeTest": "test_trust_boundary_vectors",
    "FullLifecycleAC11Test": "test_product_full_lifecycle_ac11",
    "NegativeTracesAC12Test": "test_product_negative_traces_ac12",
}


class VectorFixtureStructureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = json.loads(FIXTURE.read_text(encoding="utf-8"))
        cls.vectors = cls.data["vectors"]

    def test_fixture_structure_and_coverage(self):
        self.assertEqual(self.data["schema_version"], 1)
        ids = [v["id"] for v in self.vectors]
        self.assertEqual(len(ids), len(set(ids)), "duplicate vector ids")
        for vector in self.vectors:
            for field in ("id", "owning_issue", "stage", "title", "given", "when",
                          "expected_outcome", "expected_detail", "status", "probe"):
                self.assertIn(field, vector, vector.get("id"))
                if field != "probe":
                    self.assertTrue(vector[field], vector["id"])
            self.assertIn(vector["stage"], STAGES, vector["id"])
            self.assertIn(vector["status"], ("current", "outstanding"), vector["id"])
            self.assertIn(vector["owning_issue"], {f"#{n}" for n in range(169, 179)}, vector["id"])
        # Every downstream TB issue owns at least one frozen vector.
        owning = {v["owning_issue"] for v in self.vectors}
        self.assertEqual(owning, {f"#{n}" for n in range(169, 179)})
        # Every design decision stage is represented.
        self.assertEqual({v["stage"] for v in self.vectors}, STAGES)

    def test_probes_name_real_test_methods(self):
        import importlib

        for vector in self.vectors:
            probe = vector["probe"]
            if probe is None:
                continue
            class_name, method_name = probe.split(".")
            module = importlib.import_module(PROBE_MODULES[class_name])
            cls = getattr(module, class_name)
            self.assertTrue(
                callable(getattr(cls, method_name, None)),
                f"{vector['id']}: probe {probe} not found",
            )


class ResolverProbeTest(unittest.TestCase):
    @unittest.expectedFailure
    def test_resolver_interface_available(self):
        # TB02 (#169) will provide the host resolver interface.
        from factorist import evidence_resolver

        self.assertTrue(hasattr(evidence_resolver, "resolve_fact"))


class CoversAllFlagProbeTest(AllowanceWindowAttributionTest):
    @unittest.expectedFailure
    def test_shared_aggregate_flag_alone_denied(self):
        # TB05 (#172): a Boolean covers_all_windows flag must not
        # substitute for independently verified per-window proof.
        self._amend_and_approve(self._policy(self._two_windows(), denominator=100))
        ev = {
            "status": "measured", "value": 0, "unit": "request",
            "coverage": "whole_attempt", "source_kind": "provider_entitlement",
            "identity": "obs-synth-1", "observed_at": "2025-12-31T00:00:00Z",
            "expires_at": "2027-01-01T00:00:00Z", "other_consumption": 20,
            "covers_all_windows": True,
        }
        with self.assertRaises(AdmissionDenied):
            self._admit(max_bound=10, evidence=ev)


class LegacyLatchProbeTest(AllowancePauseTest):
    @unittest.expectedFailure
    def test_unbound_legacy_latch_preserved(self):
        # TB06 (#173): a latch with unknown pool/period and no
        # outstanding reservation must be preserved, not cleared.
        raw = sqlite3.connect(self.db)
        raw.execute(
            "INSERT INTO allowance_latches VALUES (?, ?, 'factorist', ?, 'owner')",
            (KEY, WINDOW_KEY, NOW),
        )
        raw.commit()
        raw.close()
        self.store.resume_allowance(
            self.actor("os:owner"), "cmd-tb01-legacy-resume", KEY, NOW, reason="reviewed")
        self.assertEqual(self.store.latched_windows(KEY), {WINDOW_KEY})


class BillingAmountProbeTest(BillingReconciliationTest):
    @unittest.expectedFailure
    def test_self_asserted_billing_amount_unresolved(self):
        # TB08 (#175): amount 7 with no independent billing row
        # must not match or settle.
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted, billing_amount=7)
        result = self.execution.reconcile_billing_evidence(
            self.actor("os:olga"), "cmd-tb01-billing7", attempt["attempt_id"], NOW)
        self.assertEqual(result["status"], "unresolved", result)


class CorrectionAmountProbeTest(ReconciliationCorrectionTest):
    @unittest.expectedFailure
    def test_unverified_correction_amount_unresolved(self):
        # TB09 (#176): a correction to an amount no independent
        # replacement row supports must not match.
        admitted = self._admit_w2_with_reservation()
        attempt, _verification = self._execute_and_verify_w2(admitted)
        self._record_all(attempt, admitted, skip_kinds=("billing_line",))
        recorded = self._record_billing_no_time(attempt)
        self._correct(attempt, recorded["evidence_id"], "cmd-tb01-corr7", amount=7)
        evaluation = self.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
        self.assertEqual(evaluation["status"], "unresolved", evaluation)


if __name__ == "__main__":
    unittest.main()
