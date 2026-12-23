"""P12-TB01: frozen trust-boundary acceptance vectors (offline, synthetic).

Validates tests/fixtures/trust-boundary-vectors.json structurally
in CI and runs the runnable probes. Expected outcomes are frozen
in the fixture (authored independently of the product decisions
under test). Vectors whose owning TB issue has not landed yet
are expected failures naming that issue; they turn green exactly
when the owning PR implements the behavior.
"""

import importlib
import json
import sqlite3
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.store import AdmissionDenied
from test_product_allowance_pauses import KEY, WINDOW_KEY
from test_product_verification import NOW

FIXTURE = ROOT / "tests" / "fixtures" / "trust-boundary-vectors.json"
STAGES = {
    "route_and_request_cap", "quota", "resume",
    "observed_execution", "external_usage", "artifact_and_disclosure",
}
PROBE_MODULES = {
    "HostEnforcementProbeTest": "test_trust_boundary_vectors",
    "ResolverProbeTest": "test_trust_boundary_vectors",
    "CoversAllFlagProbeTest": "test_trust_boundary_vectors",
    "LegacyLatchProbeTest": "test_trust_boundary_vectors",
    "BillingAmountProbeTest": "test_trust_boundary_vectors",
    "CorrectionAmountProbeTest": "test_trust_boundary_vectors",
    "SettlementCorrectionRaceProbeTest": "test_trust_boundary_vectors",
    "TB07DispatchReleaseRacesTest": "test_product_tb07_dispatch_release_races",
    "CapOneEndpointArrivalTest": "test_product_negative_traces_ac12",
    "AllowanceWindowAttributionTest": "test_product_allowance_window_attribution",
    "CurrentLifecycleProbeTest": "test_trust_boundary_vectors",
    "FullLifecycleAC11Test": "test_product_full_lifecycle_ac11",
    "NegativeTracesAC12Test": "test_product_negative_traces_ac12",
}
OUTCOMES = {
    "unresolved",
    "denied_before_invocation",
    "one_delivered_one_refused",
    "denied_no_partial_reservation",
    "latch_preserved",
    "serialized_exactly_one_decision",
    "hold_on_drift",
    "lifecycle_matched_and_negatives_denied",
    "delivered_within_cap",
    "denied_no_reservation",
}


def _run_probe(test_case_cls, method_name):
    case = test_case_cls(method_name)
    result = unittest.TestResult()
    case.run(result)
    if result.skipped:
        raise AssertionError(f"probe {test_case_cls.__name__}.{method_name} was skipped: {result.skipped[0][1]}")
    if result.errors or result.failures:
        # Re-raise the actual failure/error for this test's result.
        tb = result.errors[0][1] if result.errors else result.failures[0][1]
        raise AssertionError(f"probe {test_case_cls.__name__}.{method_name} failed:\n{tb}")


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
                self.assertTrue(vector[field] or field == "probe", vector["id"])
            self.assertIn(vector["stage"], STAGES, vector["id"])
            self.assertIn(vector["status"], ("current", "outstanding"), vector["id"])
            self.assertIn(vector["owning_issue"], {f"#{n}" for n in range(169, 179)}, vector["id"])
            self.assertIn(vector["expected_outcome"], OUTCOMES, vector["id"])
        owning = {v["owning_issue"] for v in self.vectors}
        self.assertEqual(owning, {f"#{n}" for n in range(169, 179)})
        self.assertEqual({v["stage"] for v in self.vectors}, STAGES)

    def test_probes_name_real_test_methods_and_match_status(self):
        for vector in self.vectors:
            probe = vector["probe"]
            if probe is None:
                continue
            class_name, method_name = probe.split(".")
            module = importlib.import_module(PROBE_MODULES[class_name])
            cls = getattr(module, class_name)
            method = getattr(cls, method_name, None)
            self.assertTrue(callable(method), f"{vector['id']}: probe {probe} not found")
            expecting = getattr(method, "__unittest_expecting_failure__", False)
            if vector["status"] == "outstanding":
                self.assertTrue(expecting, f"{vector['id']}: outstanding probe must be expectedFailure")
            else:
                self.assertFalse(expecting, f"{vector['id']}: current probe must not be expectedFailure")

    def test_current_probes_pass(self):
        # Run current probes so "status=current" is mechanically enforced, not prose.
        for vector in self.vectors:
            if vector["status"] != "current" or vector["probe"] is None:
                continue
            class_name, method_name = vector["probe"].split(".")
            module = importlib.import_module(PROBE_MODULES[class_name])
            cls = getattr(module, class_name)
            _run_probe(cls, method_name)

    def test_outstanding_probes_fail_for_intended_reason(self):
        # Outstanding probes must fail on the frozen product behavior,
        # not on harness errors (wrong method name, bad import path, etc.).
        harness_markers = ("no such test method", "setUpClass", "SyntaxError")
        intended = {
            "TB-V01-resolver-unavailable": ("ImportError", "ModuleNotFoundError", "AttributeError"),
            "TB-V04-shared-aggregate-flag": ("AdmissionDenied", "AssertionError"),
            "TB-V05-legacy-latch-only-resume": ("AssertionError",),
        }
        for vector in self.vectors:
            if vector["status"] != "outstanding" or vector["probe"] is None:
                continue
            class_name, method_name = vector["probe"].split(".")
            module = importlib.import_module(PROBE_MODULES[class_name])
            cls = getattr(module, class_name)
            case = cls(method_name)
            result = unittest.TestResult()
            case.run(result)
            self.assertFalse(result.errors, f"{vector['id']}: unexpected harness error: {result.errors}")
            self.assertFalse(result.failures, f"{vector['id']}: unexpected failure (should be expectedFailure): {result.failures}")
            self.assertEqual(len(result.expectedFailures), 1, f"{vector['id']}: expected exactly one expectedFailure, got {result}")
            tb = result.expectedFailures[0][1]
            for marker in harness_markers:
                self.assertNotIn(marker, tb, f"{vector['id']}: probe failed on harness error, not product behavior")
            if vector["id"] in intended:
                self.assertTrue(any(m in tb for m in intended[vector["id"]]),
                                f"{vector['id']}: expected failure reason {intended[vector['id']]}, got:\n{tb}")


class HostEnforcementProbeTest(unittest.TestCase):
    def test_opaque_claim_denied_before_invocation(self):
        # TB03 (#170) TB-V02: adapter claiming bounded=1 that would
        # send three times through its own sink is never invoked
        # without host-verified enforcement; zero arrivals.
        from test_product_fanout_capability import FanoutCapabilityTest

        _run_probe(
            FanoutCapabilityTest,
            "test_bounded_claim_without_host_binding_denied_zero_arrivals",
        )

    def test_valid_mediated_control_within_cap(self):
        # TB03 (#170) TB-V11: approved mediated harness delivers
        # within cap with arrivals counted at the host sink, and
        # excess attempts over cap one are refused before delivery.
        from test_product_fanout_capability import FanoutCapabilityTest

        _run_probe(
            FanoutCapabilityTest,
            "test_mediated_adapter_under_cap_succeeds",
        )
        _run_probe(
            FanoutCapabilityTest,
            "test_mediated_adapter_caps_at_first_send_sink_sees_one",
        )


class ResolverProbeTest(unittest.TestCase):
    def test_resolver_interface_available(self):
        # TB02 (#169): unavailable-by-default host resolver.
        # Frozen expected outcome: unresolved with resolver_unavailable reason.
        from factorist import evidence_resolver

        result = evidence_resolver.resolve_fact(
            kind="billing_line",
            scope={"attempt_id": "attempt:synthetic-001"},
            reference={"source_id": "billing:synthetic-001"},
        )
        self.assertEqual(result["status"], "unresolved")
        self.assertEqual(result["reason"], "resolver_unavailable")


class CoversAllFlagProbeTest(unittest.TestCase):
    def test_shared_aggregate_flag_alone_denied(self):
        # TB05 (#172): a Boolean covers_all_windows flag must not
        # substitute for independently verified per-window proof.
        from test_product_allowance_window_attribution import AllowanceWindowAttributionTest
        t = AllowanceWindowAttributionTest("test_shared_aggregate_requires_proof")
        t.setUp()
        try:
            t._amend_and_approve(t._policy(t._two_windows(), denominator=100))
            ev = {
                "status": "measured", "value": 0, "unit": "request",
                "coverage": "whole_attempt", "source_kind": "provider_entitlement",
                "identity": "obs-synth-1", "observed_at": "2025-12-31T00:00:00Z",
                "expires_at": "2027-01-01T00:00:00Z", "other_consumption": 20,
                "covers_all_windows": True,
            }
            with self.assertRaises(AdmissionDenied):
                t._admit(max_bound=10, evidence=ev)
            # No partial reservation may have been created.
            rows = t.store._conn.execute(
                "SELECT * FROM allowance_reservations WHERE allowance_key=?",
                (KEY,),
            ).fetchall()
            self.assertEqual(rows, [])
        finally:
            t.doCleanups()


class LegacyLatchProbeTest(unittest.TestCase):
    def test_unbound_legacy_latch_preserved(self):
        # TB06 (#173): a legacy latch row (present in today's schema,
        # no bound origin metadata) must be preserved by resume, not
        # cleared. A verifiable (bound) latch with no reservation
        # still clears when authorized (see resume dispatch tests).
        from test_product_resume_dispatch import ResumeDispatchTest
        t = ResumeDispatchTest("test_resume_allowed_without_outstanding_reservation_but_no_work_started")
        t.setUp()
        try:
            raw = sqlite3.connect(t.db)
            raw.execute(
                "INSERT INTO allowance_latches VALUES (?, ?, 'factorist', ?, 'owner')",
                (KEY, WINDOW_KEY, NOW),
            )
            raw.commit()
            raw.close()
            before = t.store.latched_windows(KEY)
            self.assertEqual(before, {WINDOW_KEY})  # precondition: legacy row exists
            t.store.resume_allowance(
                t.actor("os:owner"), "cmd-tb01-legacy-resume", KEY, NOW, reason="reviewed")
            # TB06 expected behavior: unbound/legacy latch preserved.
            self.assertEqual(t.store.latched_windows(KEY), {WINDOW_KEY})
        finally:
            t.doCleanups()


class BillingAmountProbeTest(unittest.TestCase):
    def test_self_asserted_billing_amount_unresolved(self):
        # TB08 (#175): amount 7 with no independent billing row
        # must not match or settle. The billing record is recorded
        # directly WITHOUT freezing it as a resolver row (non-circular):
        # only the launch row is independently captured via _record_all.
        from test_product_reconciliation import REPORTED, WINDOW, BillingReconciliationTest
        t = BillingReconciliationTest("test_matched_reconciliation_settles_exactly_once")
        t.setUp()
        try:
            admitted = t._admit_w2_with_reservation()
            attempt, _verification = t._execute_and_verify_w2(admitted)
            t._record_all(attempt, admitted, skip_kinds=("billing_line",))
            t.store.record_reconciliation_evidence(
                t.actor("os:olga"), "cmd-tb01-billing7-record",
                {
                    "attempt_id": attempt["attempt_id"],
                    "claimed_attempt_id": attempt["attempt_id"],
                    "kind": "billing_line", "record_id": "billing:synthetic-001",
                    "account": "acct", "model": "m", "amount": 7,
                    "currency": "USD", "unit": "request", "status": "measured",
                    "usage_scope": "whole_attempt",
                    "window_start": WINDOW["start"], "window_end": WINDOW["end"],
                    "reported_at": REPORTED, "source": "provider_billing",
                }, NOW)
            evaluation = t.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
            self.assertEqual(evaluation["status"], "unresolved", evaluation)
            self.assertIn("external_source_unresolved:billing_line", evaluation["reasons"], evaluation)
            result = t.execution.reconcile_billing_evidence(
                t.actor("os:olga"), "cmd-tb01-billing7", attempt["attempt_id"], NOW)
            self.assertEqual(result["status"], "unresolved", result)
            # Amount came only from caller evidence, not an independent
            # resolved billing row: reservation must remain unsettled.
            reservation = t.store.get_allowance_reservation_by_admission(admitted["admission_id"])
            self.assertIsNotNone(reservation)
            self.assertEqual(reservation["state"], "outstanding")
        finally:
            t.doCleanups()


class CurrentLifecycleProbeTest(unittest.TestCase):
    def test_lifecycle_and_negatives(self):
        # TB11 current control: full lifecycle + seven negative traces.
        from test_product_full_lifecycle_ac11 import FullLifecycleAC11Test
        from test_product_negative_traces_ac12 import NegativeTracesAC12Test
        _run_probe(FullLifecycleAC11Test, "test_one_attempt_full_lifecycle_continuity")
        for name in [
            "test_trace_missing_authority_reopen",
            "test_trace_stale_evidence_reopen",
            "test_trace_quota_exhaustion_reopen",
            "test_trace_model_substitution_reopen_replay",
            "test_trace_unmatched_charges_reopen",
            "test_trace_changed_snapshot_reopen",
            "test_trace_revoked_access_reopen",
        ]:
            _run_probe(NegativeTracesAC12Test, name)


class CorrectionAmountProbeTest(unittest.TestCase):
    def test_unverified_correction_amount_unresolved(self):
        # TB09 (#176): a correction to an amount no independent
        # replacement row supports must not match. The correction is
        # recorded directly with identical original/proof digests and
        # NO replacement row preloaded (non-circular).
        from test_product_reconciliation import REPORTED
        from test_product_reconciliation_corrections import ReconciliationCorrectionTest
        t = ReconciliationCorrectionTest("test_missing_time_corrected_and_original_preserved")
        t.setUp()
        try:
            admitted = t._admit_w2_with_reservation()
            attempt, _verification = t._execute_and_verify_w2(admitted)
            t._record_all(attempt, admitted, skip_kinds=("billing_line",))
            recorded = t._record_billing_no_time(attempt)
            payload = {
                "attempt_id": attempt["attempt_id"],
                "evidence_id": recorded["evidence_id"],
                "expected_version": 1,
                "source": "provider_billing",
                "reported_at": REPORTED,
                "amount": 7,
                **t._proof_fields(attempt, recorded["evidence_id"]),
            }
            t.store.record_reconciliation_correction(
                t.actor("os:olga"), "cmd-tb01-corr7", payload, NOW,
                reason="Independent provider export supplied reported_at")
            evaluation = t.store.evaluate_reconciliation(attempt["attempt_id"], NOW)
            self.assertEqual(evaluation["status"], "unresolved", evaluation)
            self.assertIn("external_source_unresolved:billing_line", evaluation["reasons"], evaluation)
            # The unverified correction (amount 7) must not be accepted;
            # reservation remains unsettled/outstanding.
            reservation = t.store.get_allowance_reservation_by_admission(admitted["admission_id"])
            self.assertIsNotNone(reservation)
            self.assertEqual(reservation["state"], "outstanding")
        finally:
            t.doCleanups()


class SettlementCorrectionRaceProbeTest(unittest.TestCase):
    def test_correction_racing_settlement_holds_on_drift(self):
        # TB10 (#177): a proven correction lands after disposition
        # selection but before the settle commit; settlement must
        # revalidate the effective version and hold (no posting).
        import threading

        from factorist.execution import ExecutionService
        from factorist.store import RequestStore
        from test_product_reconciliation import REPORTED, WINDOW
        from test_product_reconciliation_corrections import (
            PROOF_DIGEST,
            PROOF_SOURCE_ID,
            ReconciliationCorrectionTest,
            _original_digest,
        )

        class _Pause:
            def __init__(self):
                self.arrived = threading.Barrier(2)
                self.release = threading.Barrier(2)
                self.fired = False

            def __call__(self, point):
                if point == "after_evidence_selection" and not self.fired:
                    self.fired = True
                    self.arrived.wait(timeout=10)
                    self.release.wait(timeout=10)

        t = ReconciliationCorrectionTest("test_missing_time_corrected_and_original_preserved")
        t.setUp()
        try:
            admitted = t._admit_w2_with_reservation()
            attempt, _verification = t._execute_and_verify_w2(admitted)
            t._record_all(attempt, admitted, skip_kinds=("billing_line",))
            billing = {
                "kind": "billing_line", "record_id": "billing:synthetic-001",
                "account": "acct", "model": "m", "amount": 1,
                "currency": "USD", "unit": "request", "status": "measured",
                "usage_scope": "whole_attempt", "window_start": WINDOW["start"],
                "window_end": WINDOW["end"], "reported_at": REPORTED,
                "source": "provider_billing",
            }
            t.preload_external_fact(billing, attempt["attempt_id"])
            t.store.record_reconciliation_evidence(
                t.actor("os:olga"), "cmd-tb01-drift-billing",
                {"attempt_id": attempt["attempt_id"],
                 "claimed_attempt_id": attempt["attempt_id"], **billing}, NOW)
            evidence_id = t._billing_evidence_id(attempt)
            hook = _Pause()
            box = {}

            def do_reconcile():
                store = RequestStore(t.db)
                try:
                    svc = ExecutionService(
                        store, t.fake, t.target, t.adapter_path,
                        Path(t.tmp.name) / "workspaces-tb01-drift",
                        max_snapshot_age_seconds=3600, synthetic_clock=True,
                        host_adapter_binding=t.host_binding, fault_hook=hook)
                    box["value"] = svc.reconcile_billing_evidence(
                        t.actor("os:olga"), "cmd-tb01-drift-recon",
                        attempt["attempt_id"], NOW)
                except BaseException as exc:
                    box["error"] = exc
                finally:
                    store.close()

            thread = threading.Thread(target=do_reconcile)
            thread.start()
            hook.arrived.wait(timeout=10)
            t.store.record_reconciliation_correction(
                t.actor("os:olga"), "cmd-tb01-drift-corr",
                {
                    "attempt_id": attempt["attempt_id"],
                    "evidence_id": evidence_id,
                    "expected_version": 1,
                    "source": "provider_billing",
                    "amount": 7,
                    "reported_at": REPORTED,
                    "registered_source": PROOF_SOURCE_ID,
                    "registered_source_revision": 1,
                    "registered_source_digest": PROOF_DIGEST,
                    "original_digest": _original_digest(t.store, attempt, evidence_id),
                },
                NOW, reason="Provider export corrected the amount")
            hook.release.wait(timeout=10)
            thread.join(timeout=15)
            self.assertFalse(thread.is_alive())
            self.assertNotIn("error", box, box)
            result = box["value"]
            self.assertEqual(result["status"], "unresolved", result)
            self.assertIn("effective_version_drift", result["reasons"], result)
            reservation = t.store.get_allowance_reservation_by_admission(admitted["admission_id"])
            self.assertEqual(reservation["state"], "outstanding")
        finally:
            t.doCleanups()


if __name__ == "__main__":
    unittest.main()
