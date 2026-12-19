"""P12-L: allowance evidence product evaluator + admission binding.

Exercises src/factorist/entitlement.py against the P12-F synthetic
fixtures and AdmissionService with an allowance policy bound to
the approved plan budget revision. Synthetic values only.
"""

import copy
import hashlib
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.entitlement import (  # noqa: E402
    AllowancePolicyError,
    canonical_policy_digest,
    evaluate_entitlement,
    normalize_allowance_policy,
)
from factorist.measurements import normalize_worker_usage  # noqa: E402
from factorist.store import AdmissionDenied, InvalidPayload  # noqa: E402
from test_product_admission import NOW, AdmissionTestCase  # noqa: E402

APPROVED_DIGEST = "synthetic-approved-budget-digest"


def policy_from_case(case):
    allowance = copy.deepcopy(case["allowance"])
    return {
        "mode": "windowed",
        "allowance_key": allowance["key"],
        "sharing": allowance["sharing"],
        "scope_id": allowance["scope_id"],
        "unit": allowance["unit"],
        "denominator": allowance["denominator"],
        "window": allowance["window"],
        "enforcement": allowance["enforcement"],
        "budget_revision_digest": APPROVED_DIGEST,
    }


class EntitlementFixtureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.doc = json.loads(
            (ROOT / "tests/fixtures/entitlement-evidence.json").read_text(encoding="utf-8")
        )

    def test_p12f_fixtures_classify_through_product_evaluator(self):
        for case in self.doc["cases"]:
            with self.subTest(case=case["id"]):
                policy = normalize_allowance_policy(
                    policy_from_case(case), approved_budget_digest=APPROVED_DIGEST
                )
                evidence = {
                    **case["observation"],
                    "other_consumption": case.get("other_consumption"),
                    "charge": case.get("charge"),
                }
                result = evaluate_entitlement(
                    policy, evidence, case.get("decided_at", self.doc["decided_at"])
                )
                expected = case["expected"]
                self.assertEqual(result["outcome"], expected["outcome"])
                self.assertEqual(result["reasons"], expected["reasons"])
                self.assertEqual(
                    result["remaining_capacity"], expected["remaining_capacity"]
                )

    def test_policy_revision_mismatch_is_rejected(self):
        case = self.doc["cases"][0]
        policy = policy_from_case(case)
        policy["budget_revision_digest"] = "some-other-revision"
        with self.assertRaises(AllowancePolicyError) as ctx:
            normalize_allowance_policy(policy, approved_budget_digest=APPROVED_DIGEST)
        self.assertIn("policy_revision_mismatch", ctx.exception.reasons)

    def test_currency_mismatch_is_rejected(self):
        case = self.doc["cases"][0]
        policy = policy_from_case(case)
        policy["currency"] = "EUR"
        with self.assertRaises(AllowancePolicyError) as ctx:
            normalize_allowance_policy(
                policy,
                approved_budget_digest=APPROVED_DIGEST,
                approved_currency="USD",
            )
        self.assertIn("currency_mismatch", ctx.exception.reasons)

    def test_fixed_request_count_mode(self):
        policy = normalize_allowance_policy(
            {
                "mode": "fixed_request_count",
                "allowance_key": "allowance:synthetic-fixed-001",
                "sharing": "independent",
                "scope_id": "scope:synthetic-actor-a",
                "unit": "request",
                "denominator": 5,
                "enforcement": "provider_enforced",
                "budget_revision_digest": APPROVED_DIGEST,
            },
            approved_budget_digest=APPROVED_DIGEST,
        )
        result = evaluate_entitlement(
            policy,
            {
                "status": "measured",
                "value": 2,
                "unit": "request",
                "coverage": "whole_attempt",
                "source_kind": "provider_entitlement",
                "observed_at": "2026-01-10T00:00:00Z",
                "expires_at": "2026-01-20T00:00:00Z",
            },
            "2026-01-15T00:00:00Z",
        )
        self.assertEqual(result["outcome"], "measurable_complete")
        self.assertEqual(result["remaining_capacity"], 3)
        self.assertEqual(result["mode"], "fixed_request_count")
        # A window on a fixed-count policy is malformed.
        bad = {
            "mode": "fixed_request_count",
            "allowance_key": "allowance:synthetic-fixed-001",
            "sharing": "independent",
            "scope_id": "scope:synthetic-actor-a",
            "unit": "request",
            "denominator": 5,
            "window": {"kind": "fixed", "start": "2026-01-01T00:00:00Z", "end": "2026-02-01T00:00:00Z"},
            "enforcement": "provider_enforced",
            "budget_revision_digest": APPROVED_DIGEST,
        }
        with self.assertRaises(AllowancePolicyError):
            normalize_allowance_policy(bad, approved_budget_digest=APPROVED_DIGEST)

    def test_overlapping_scope_claim_mismatches_policy(self):
        case = copy.deepcopy(self.doc["cases"][1])  # independent_complete
        policy = normalize_allowance_policy(
            policy_from_case(case), approved_budget_digest=APPROVED_DIGEST
        )
        evidence = {
            **case["observation"],
            "allowance": {**case["allowance"], "scope_id": "scope:synthetic-other"},
        }
        result = evaluate_entitlement(policy, evidence, self.doc["decided_at"])
        self.assertEqual(result["outcome"], "evidence_policy_mismatch")

    def test_source_allowlist_and_value_validation(self):
        case = copy.deepcopy(self.doc["cases"][1])  # independent_complete
        policy = normalize_allowance_policy(
            policy_from_case(case), approved_budget_digest=APPROVED_DIGEST
        )
        base_evidence = {
            **case["observation"],
            "other_consumption": None,
        }
        # worker_usage is not an entitlement source (allowlist).
        evidence = {**base_evidence, "source_kind": "worker_usage"}
        result = evaluate_entitlement(policy, evidence, self.doc["decided_at"])
        self.assertEqual(result["outcome"], "unsupported_source")
        # Malformed values fail closed with a reason, never crash
        # or produce arithmetic.
        for bad_value in (-5, True, 1.5, "3"):
            with self.subTest(value=bad_value):
                evidence = {**base_evidence, "value": bad_value}
                result = evaluate_entitlement(policy, evidence, self.doc["decided_at"])
                self.assertEqual(result["outcome"], "evidence_malformed")
                self.assertIsNone(result["remaining_capacity"])
        # Future-dated observations are invalid evidence.
        evidence = {**base_evidence, "observed_at": "2026-03-01T00:00:00Z"}
        result = evaluate_entitlement(policy, evidence, self.doc["decided_at"])
        self.assertEqual(result["outcome"], "observation_time_invalid")

    def test_claimed_allowance_key_mismatch(self):
        case = copy.deepcopy(self.doc["cases"][1])
        policy = normalize_allowance_policy(
            policy_from_case(case), approved_budget_digest=APPROVED_DIGEST
        )
        evidence = {
            **case["observation"],
            "allowance": {"allowance_key": "allowance:synthetic-other"},
        }
        result = evaluate_entitlement(policy, evidence, self.doc["decided_at"])
        self.assertEqual(result["outcome"], "evidence_policy_mismatch")

    def test_rolling_outside_active_window_and_unavailable_with_value(self):
        case = copy.deepcopy(self.doc["cases"][2])  # rolling_window_complete
        policy = normalize_allowance_policy(
            policy_from_case(case), approved_budget_digest=APPROVED_DIGEST
        )
        # Observation from the previous rolling cycle (Dec) judged
        # in February: outside the active window.
        evidence = {
            **case["observation"],
            "observed_at": "2025-12-25T00:00:00Z",
            "expires_at": "2026-03-01T00:00:00Z",
        }
        result = evaluate_entitlement(policy, evidence, "2026-02-05T00:00:00Z")
        self.assertEqual(result["outcome"], "outside_window")
        # Unavailable carrying a non-null value is malformed.
        evidence = {**case["observation"], "status": "unavailable", "value": 5}
        result = evaluate_entitlement(policy, evidence, self.doc["decided_at"])
        self.assertEqual(result["outcome"], "evidence_malformed")

    def test_worker_usage_entitlement_stays_unsupported(self):
        metrics, _ = normalize_worker_usage(
            {"completeness": "reported", "prompt_usage": {"counts": {}}},
            "codex",
            "2026-01-01T00:00:00Z",
        )
        self.assertEqual(metrics["entitlement_consumed"]["status"], "unsupported")


class AllowanceAdmissionTest(AdmissionTestCase):
    def _store_policy(self, policy):
        # P12-RM01-F: payload policy cannot substitute for approval;
        # store the exact policy on a fresh approved revision first.
        self._rev_counter = getattr(self, "_rev_counter", 0) + 1
        n = self._rev_counter
        semantic = {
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
            "target": {"repo": "factorist", "base_commit": "57adbdc6992ee321625d9e90100f99367bf7f61c"},
            "budget": {"cap": "25", "currency": "USD"},
            "allowance_policy": policy,
            "work_items": [
                {"work_id": "W1", "title": "Freeze oracle", "depends_on": []},
                {"work_id": "W2", "title": "Implement", "depends_on": ["W1"]},
            ],
        }
        amended = self.approvals.amend_plan(
            self.actor("os:carol"), f"cmd-amend-ent-{n}",
            {"plan_id": self.plan["plan_id"], **semantic}, NOW,
        )
        plan_id = amended["plan_id"]
        self.plan = {"plan_id": plan_id}
        self.approvals.approve_requirement(
            self.actor("os:paula"), f"cmd-req-ent-{n}", plan_id, NOW
        )
        self.approvals.approve_plan(
            self.actor("os:leo"), f"cmd-planok-ent-{n}", plan_id, NOW
        )
        self.approvals.approve_run(
            self.actor("os:olga"), f"cmd-run-w1-ent-{n}", plan_id, "W1", NOW
        )
        self.approvals.record_work_pass(
            self.actor("os:olga"), f"cmd-pass-w1-ent-{n}", plan_id, "W1", NOW
        )
        self.approvals.approve_run(
            self.actor("os:olga"), f"cmd-run-w2-ent-{n}", plan_id, "W2", NOW
        )
        return plan_id

    def allowance_payload(self, evidence_mutator=None, policy_mutator=None):
        policy = {
            "mode": "windowed",
            "allowance_key": "allowance:synthetic-admission-001",
            "sharing": "independent",
            "scope_id": "scope:factorist",
            "unit": "request",
            "denominator": 100,
            "window": {
                "kind": "fixed",
                "start": "2025-01-01T00:00:00Z",
                "end": "2030-01-01T00:00:00Z",
            },
            "enforcement": "provider_enforced",
            "budget_revision_digest": self.store.get_plan(
                self.actor(), self.plan["plan_id"], NOW
            )["budget_digest"],
        }
        if policy_mutator:
            policy_mutator(policy)
        evidence = {
            "status": "measured",
            "value": 3,
            "unit": "request",
            "coverage": "whole_attempt",
            "source_kind": "provider_entitlement",
            "observed_at": "2025-12-31T00:00:00Z",
            "expires_at": "2027-01-01T00:00:00Z",
        }
        if evidence_mutator:
            evidence_mutator(evidence)
        return {
            "allowance_policy": policy,
            "allowance_evidence": evidence,
            "allowance_operation": {"operation_id": "op-synthetic-001", "max_bound": 10, "request_bound": 100},
        }

    def test_measurable_evidence_admits_and_routes(self):
        extra = self.allowance_payload()
        self._store_policy(extra["allowance_policy"])
        payload = self.admit_payload(**extra)
        outcome = self.service.admit(self.actor(), "cmd-allow-ok", payload, NOW)
        self.assertTrue(outcome["admitted"])
        self.assertEqual(self.fake.calls, 1)

    def test_measured_zero_admits(self):
        extra = self.allowance_payload(evidence_mutator=lambda e: e.update(value=0))
        self._store_policy(extra["allowance_policy"])
        payload = self.admit_payload(**extra)
        outcome = self.service.admit(self.actor(), "cmd-allow-zero", payload, NOW)
        self.assertTrue(outcome["admitted"])
        self.assertEqual(self.fake.calls, 1)
        self.assertIsNotNone(
            self.store.find_admission_by_work(self.plan["plan_id"], "W2")
        )

    def test_policy_revision_mismatch_denies_before_routing(self):
        # P12-RM01-F: an invalid policy now fails at plan approval
        # (amend) with policy_revision_mismatch in the reasons,
        # before any routing/reservation can occur.
        extra = self.allowance_payload(
            policy_mutator=lambda p: p.update(budget_revision_digest="stale-revision")
        )
        with self.assertRaises(InvalidPayload) as ctx:
            self._store_policy(extra["allowance_policy"])
        self.assertIn("policy_revision_mismatch", str(ctx.exception))
        self.assertEqual(self.fake.calls, 0)
        self.assertIsNone(self.store.find_admission_by_work(self.plan["plan_id"], "W2"))

    def test_stale_evidence_denies_before_routing(self):
        extra = self.allowance_payload(
            evidence_mutator=lambda e: e.update(expires_at="2025-12-01T00:00:00Z")
        )
        self._store_policy(extra["allowance_policy"])
        payload = self.admit_payload(**extra)
        with self.assertRaises(AdmissionDenied) as ctx:
            self.service.admit(self.actor(), "cmd-allow-stale", payload, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "stale_evidence")
        self.assertEqual(self.fake.calls, 0)
        self.assertIsNone(self.store.find_admission_by_work(self.plan["plan_id"], "W2"))

    def test_missing_evidence_denies(self):
        extra = self.allowance_payload()
        self._store_policy(extra["allowance_policy"])
        payload = self.admit_payload(allowance_policy=extra["allowance_policy"])
        with self.assertRaises(AdmissionDenied) as ctx:
            self.service.admit(self.actor(), "cmd-allow-missing", payload, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "allowance_evidence_missing")
        self.assertEqual(self.fake.calls, 0)
        self.assertIsNone(self.store.find_admission_by_work(self.plan["plan_id"], "W2"))

    def test_fixed_request_count_admits_via_admission(self):
        # Fixed-count policy admits through the same gate.
        def fixed(policy):
            policy["mode"] = "fixed_request_count"
            policy["window"] = None

        extra = self.allowance_payload(policy_mutator=fixed)
        self._store_policy(extra["allowance_policy"])
        payload = self.admit_payload(**extra)
        outcome = self.service.admit(self.actor(), "cmd-allow-fixed", payload, NOW)
        self.assertTrue(outcome["admitted"])

    def test_currency_mismatch_denies_before_routing(self):
        # P12-RM01-F: currency binding is now enforced at plan
        # approval (amend normalizes against the approved budget).
        extra = self.allowance_payload(
            policy_mutator=lambda p: p.update(currency="EUR")
        )
        with self.assertRaises(InvalidPayload) as ctx:
            self._store_policy(extra["allowance_policy"])
        self.assertIn("currency_mismatch", str(ctx.exception))
        self.assertEqual(self.fake.calls, 0)

    def test_unbounded_fallback_and_outside_window_deny(self):
        extra = self.allowance_payload(
            evidence_mutator=lambda e: e.update(fallback_unbounded=True)
        )
        self._store_policy(extra["allowance_policy"])
        payload = self.admit_payload(**extra)
        with self.assertRaises(AdmissionDenied) as ctx:
            self.service.admit(self.actor(), "cmd-allow-fallback", payload, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "unbounded_fallback")
        self.assertEqual(self.fake.calls, 0)

        def past_window(policy):
            policy["window"] = {
                "kind": "fixed",
                "start": "2020-01-01T00:00:00Z",
                "end": "2021-01-01T00:00:00Z",
            }

        extra = self.allowance_payload(policy_mutator=past_window)
        self._store_policy(extra["allowance_policy"])
        payload = self.admit_payload(**extra)
        with self.assertRaises(AdmissionDenied) as ctx:
            self.service.admit(self.actor(), "cmd-allow-outside", payload, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "outside_window")
        self.assertEqual(self.fake.calls, 0)


class CanonicalCompatibilityTest(unittest.TestCase):
    def test_single_window_canonical_form_has_no_windows_key(self):
        policy = normalize_allowance_policy(
            {
                "mode": "windowed",
                "allowance_key": "allowance:synthetic-compat-001",
                "sharing": "shared",
                "scope_id": "scope:factorist",
                "unit": "request",
                "denominator": 100,
                "currency": "USD",
                "window": {
                    "kind": "fixed",
                    "start": "2025-01-01T00:00:00Z",
                    "end": "2030-01-01T00:00:00Z",
                },
                "enforcement": "provider_enforced",
                "budget_revision_digest": APPROVED_DIGEST,
            },
            approved_budget_digest=APPROVED_DIGEST,
            approved_currency="USD",
        )
        # Pre-RM04 canonical documents carried no "windows" key;
        # stored digests from that era must still verify.
        self.assertNotIn("windows", policy)
        round_tripped = normalize_allowance_policy(
            json.loads(json.dumps(policy)),
            approved_budget_digest=APPROVED_DIGEST,
            approved_currency="USD",
        )
        self.assertEqual(
            canonical_policy_digest(policy), canonical_policy_digest(round_tripped)
        )

    def test_multi_window_round_trip_stable(self):
        policy = normalize_allowance_policy(
            {
                "mode": "windowed",
                "allowance_key": "allowance:synthetic-compat-002",
                "sharing": "shared",
                "scope_id": "scope:factorist",
                "unit": "request",
                "denominator": 100,
                "currency": "USD",
                "window": [
                    {
                        "kind": "fixed",
                        "start": "2025-01-01T00:00:00Z",
                        "end": "2030-01-01T00:00:00Z",
                    },
                    {
                        "kind": "rolling",
                        "anchor_at": "2025-12-01T00:00:00Z",
                        "duration_seconds": 2592000,
                    },
                ],
                "enforcement": "provider_enforced",
                "budget_revision_digest": APPROVED_DIGEST,
            },
            approved_budget_digest=APPROVED_DIGEST,
            approved_currency="USD",
        )
        self.assertEqual(len(policy["windows"]), 2)
        round_tripped = normalize_allowance_policy(
            json.loads(json.dumps(policy)),
            approved_budget_digest=APPROVED_DIGEST,
            approved_currency="USD",
        )
        self.assertEqual(
            canonical_policy_digest(policy), canonical_policy_digest(round_tripped)
        )


if __name__ == "__main__":
    unittest.main()
