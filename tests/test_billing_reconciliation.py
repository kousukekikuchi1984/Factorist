"""P12-K: one-to-one attempt and billing reconciliation (offline, test-only).

Reference evaluator for docs/billing-reconciliation.md over the
seven synthetic records. Not imported by the product runtime.
All identifiers are fictional; no real external IDs exist here.
"""

import copy
import unittest


KINDS = [
    "allocist_decision",
    "admission",
    "external_launch",
    "receipt_report",
    "artifact_verdict",
    "contextist_record",
    "billing_line",
]


def complete_bundle():
    return {
        "attempt_id": "attempt:synthetic-001",
        "reconciled_at": 2000,
        "reservation": {"id": "rsv:synthetic-001", "status": "settled"},
        "records": [
            {
                "kind": "allocist_decision",
                "id": "decision:synthetic-001",
                "snapshot_digest": "sha256:synthetic-snapshot-001",
                "catalog_revision": "r1",
                "binding": {
                    "selector": "demo/m",
                    "model": "m",
                    "provider": "vendor",
                    "account": "acct",
                },
            },
            {
                "kind": "admission",
                "id": "admission:synthetic-001",
                "attempt_id": "attempt:synthetic-001",
                "decision_id": "decision:synthetic-001",
                "selector": "demo/m",
                "provider": "vendor",
                "account": "acct",
                "contextist_revision": "ctx-syn-7",
            },
            {
                "kind": "external_launch",
                "id": "launch:synthetic-001",
                "attempt_id": "attempt:synthetic-001",
                "selector": "demo/m",
                "account": "acct",
                "started_at": 1000,
                "ended_at": 1100,
            },
            {
                "kind": "receipt_report",
                "id": "receipt:synthetic-001",
                "launch_id": "launch:synthetic-001",
                "receipt_digest": "sha256:synthetic-receipt-001",
                "report_digest": "sha256:synthetic-report-001",
                "tree_digest": "sha256:synthetic-tree-001",
                "status": "completed",
            },
            {
                "kind": "artifact_verdict",
                "id": "verdict:synthetic-001",
                "attempt_id": "attempt:synthetic-001",
                "artifact_digest": "sha256:synthetic-tree-001",
                "result": "passed",
            },
            {
                "kind": "contextist_record",
                "id": "contextist:synthetic-001",
                "attempt_id": "attempt:synthetic-001",
                "revision": "ctx-syn-7",
                "evidence_ref": "evidence:synthetic-001",
            },
            {
                "kind": "billing_line",
                "id": "billing:synthetic-001",
                "attempt_id": "attempt:synthetic-001",
                "account": "acct",
                "model": "m",
                "amount": 3,
                "currency": "USD",
                "status": "measured",
                "usage_scope": "whole_attempt",
                "window": {"start": 0, "end": 2000},
                "reported_at": 1500,
            },
        ],
    }


def _by_kind(bundle):
    grouped = {}
    for record in bundle.get("records", []):
        grouped.setdefault(record.get("kind"), []).append(record)
    return grouped


def reconcile(bundle):
    """Return {status, reasons, preserved_reservations} for one attempt."""
    reasons = []
    grouped = _by_kind(bundle)
    attempt_id = bundle.get("attempt_id")
    reconciled_at = bundle.get("reconciled_at")

    for kind in KINDS:
        records = grouped.get(kind, [])
        if len(records) > 1:
            reasons.append(f"duplicate_record:{kind}")
        if not records:
            reasons.append(f"missing_record:{kind}")
        attempt_refs = {
            r.get("attempt_id") for r in records if isinstance(r, dict) and r.get("attempt_id")
        }
        if len(attempt_refs) > 1:
            reasons.append("cross_attempt_reuse")

    def first(kind):
        records = grouped.get(kind, [])
        return records[0] if records else None

    decision = first("allocist_decision")
    admission = first("admission")
    launch = first("external_launch")
    receipt = first("receipt_report")
    verdict = first("artifact_verdict")
    contextist = first("contextist_record")
    billing = first("billing_line")

    # Join checks, only where both sides exist.
    if decision and admission and admission.get("decision_id") != decision.get("id"):
        reasons.append("decision_reference_mismatch")
    if admission and launch:
        if launch.get("selector") != admission.get("selector"):
            reasons.append("launch_selector_mismatch")
        if launch.get("account") != admission.get("account"):
            reasons.append("launch_account_mismatch")
    if launch and receipt and receipt.get("launch_id") != launch.get("id"):
        reasons.append("receipt_launch_mismatch")
    if receipt and verdict:
        if verdict.get("artifact_digest") != receipt.get("tree_digest"):
            reasons.append("verdict_artifact_mismatch")
        if verdict.get("result") != "passed":
            reasons.append("verdict_not_passed")
    if verdict and contextist and contextist.get("attempt_id") != verdict.get("attempt_id"):
        reasons.append("contextist_attempt_mismatch")
    if admission and contextist and contextist.get("revision") != admission.get("contextist_revision"):
        reasons.append("contextist_revision_mismatch")
    if billing:
        if billing.get("attempt_id") != attempt_id:
            reasons.append("orphan_billing")
        if admission and billing.get("account") != admission.get("account"):
            reasons.append("billing_account_mismatch")
        if decision is not None:
            model = (decision.get("binding") or {}).get("model")
            if billing.get("model") != model:
                reasons.append("billing_model_mismatch")
        if billing.get("usage_scope") not in (None, "whole_attempt"):
            reasons.append("counter_scope_incompatible")
        if launch is not None:
            window = billing.get("window") or {}
            start, end = window.get("start"), window.get("end")
            if (
                isinstance(start, int)
                and isinstance(end, int)
                and (launch.get("started_at", 0) < start or launch.get("ended_at", 0) > end)
            ):
                reasons.append("window_conflict")
        reported_at = billing.get("reported_at")
        if isinstance(reported_at, int) and isinstance(reconciled_at, int) and reported_at > reconciled_at:
            reasons.append("billing_delayed")

    status = "matched" if not reasons else "unresolved"
    reservation = bundle.get("reservation") or {}
    preserved = []
    if (
        status == "unresolved"
        and reservation.get("id")
        and reservation.get("status") not in ("settled", "released")
    ):
        preserved = [reservation["id"]]
    return {"status": status, "reasons": reasons, "preserved_reservations": preserved}


def mutated(mutator):
    bundle = complete_bundle()
    mutator(bundle)
    return bundle


def record(bundle, kind):
    return next(r for r in bundle["records"] if r["kind"] == kind)


class BillingReconciliationTest(unittest.TestCase):
    def test_fully_matched_attempt(self):
        result = reconcile(complete_bundle())
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["reasons"], [])
        self.assertEqual(result["preserved_reservations"], [])

    def test_measured_zero_billing_matches(self):
        def mutate(bundle):
            billing = record(bundle, "billing_line")
            billing["amount"] = 0
            billing["status"] = "measured"

        result = reconcile(mutated(mutate))
        self.assertEqual(result["status"], "matched")

    def test_missing_record_blocks_and_preserves_reservation(self):
        def mutate(bundle):
            bundle["records"] = [r for r in bundle["records"] if r["kind"] != "billing_line"]
            bundle["reservation"] = {"id": "rsv:synthetic-001", "status": "retained_unknown"}

        result = reconcile(mutated(mutate))
        self.assertEqual(result["status"], "unresolved")
        self.assertIn("missing_record:billing_line", result["reasons"])
        self.assertEqual(result["preserved_reservations"], ["rsv:synthetic-001"])

    def test_duplicate_record_blocks(self):
        def mutate(bundle):
            bundle["records"].append(copy.deepcopy(record(bundle, "billing_line")))

        result = reconcile(mutated(mutate))
        self.assertEqual(result["status"], "unresolved")
        self.assertIn("duplicate_record:billing_line", result["reasons"])

    def test_orphan_charge_blocks(self):
        def mutate(bundle):
            record(bundle, "billing_line")["attempt_id"] = "attempt:synthetic-999"

        result = reconcile(mutated(mutate))
        self.assertIn("orphan_billing", result["reasons"])

    def test_cross_attempt_reuse_blocks(self):
        def mutate(bundle):
            extra = copy.deepcopy(record(bundle, "external_launch"))
            extra["attempt_id"] = "attempt:synthetic-002"
            bundle["records"].append(extra)

        result = reconcile(mutated(mutate))
        self.assertIn("cross_attempt_reuse", result["reasons"])
        self.assertIn("duplicate_record:external_launch", result["reasons"])

    def test_window_conflict_blocks(self):
        def mutate(bundle):
            record(bundle, "billing_line")["window"] = {"start": 1200, "end": 2000}

        result = reconcile(mutated(mutate))
        self.assertIn("window_conflict", result["reasons"])

    def test_account_and_model_mismatches_block(self):
        def mutate_account(bundle):
            record(bundle, "billing_line")["account"] = "other-acct"

        self.assertIn(
            "billing_account_mismatch", reconcile(mutated(mutate_account))["reasons"]
        )

        def mutate_model(bundle):
            record(bundle, "billing_line")["model"] = "other-model"

        self.assertIn(
            "billing_model_mismatch", reconcile(mutated(mutate_model))["reasons"]
        )

    def test_incompatible_counter_scope_blocks(self):
        def mutate(bundle):
            record(bundle, "billing_line")["usage_scope"] = "partial_final_message"

        result = reconcile(mutated(mutate))
        self.assertIn("counter_scope_incompatible", result["reasons"])

    def test_delayed_billing_unresolved_until_reported(self):
        # Reconciling before the billing record exists: missing.
        early = complete_bundle()
        early["records"] = [r for r in early["records"] if r["kind"] != "billing_line"]
        early["reconciled_at"] = 1400
        self.assertIn("missing_record:billing_line", reconcile(early)["reasons"])
        # Record present but reported after the reconciliation time.
        delayed = complete_bundle()
        delayed["reconciled_at"] = 1400
        result = reconcile(delayed)
        self.assertEqual(result["status"], "unresolved")
        self.assertIn("billing_delayed", result["reasons"])
        # After reporting time, the same evidence matches.
        delayed["reconciled_at"] = 1600
        self.assertEqual(reconcile(delayed)["status"], "matched")

    def test_receipt_alone_is_not_acceptance(self):
        # Completed receipt but missing verdict: unresolved.
        def mutate(bundle):
            bundle["records"] = [
                r for r in bundle["records"] if r["kind"] != "artifact_verdict"
            ]

        result = reconcile(mutated(mutate))
        self.assertEqual(result["status"], "unresolved")
        self.assertIn("missing_record:artifact_verdict", result["reasons"])
        # Failed verdict on a completed receipt: still unresolved.
        def mutate_failed(bundle):
            record(bundle, "artifact_verdict")["result"] = "failed"

        result = reconcile(mutated(mutate_failed))
        self.assertIn("verdict_not_passed", result["reasons"])

    def test_join_mismatches_block(self):
        cases = [
            ("decision_reference_mismatch", lambda b: record(b, "admission").update(decision_id="decision:synthetic-999")),
            ("launch_selector_mismatch", lambda b: record(b, "external_launch").update(selector="demo/other")),
            ("receipt_launch_mismatch", lambda b: record(b, "receipt_report").update(launch_id="launch:synthetic-999")),
            ("verdict_artifact_mismatch", lambda b: record(b, "artifact_verdict").update(artifact_digest="sha256:synthetic-other")),
            ("contextist_revision_mismatch", lambda b: record(b, "contextist_record").update(revision="ctx-syn-999")),
        ]
        for reason, mutate in cases:
            with self.subTest(reason=reason):
                bundle = complete_bundle()
                mutate(bundle)
                result = reconcile(bundle)
                self.assertEqual(result["status"], "unresolved")
                self.assertIn(reason, result["reasons"])

    def test_replay_is_idempotent_and_never_double_settles(self):
        bundle = complete_bundle()
        first = reconcile(bundle)
        second = reconcile(copy.deepcopy(bundle))
        self.assertEqual(first, second)
        self.assertEqual(first["status"], "matched")
        # Replaying an unresolved bundle preserves, never retries.
        unresolved = mutated(
            lambda b: b["records"].__setitem__(
                slice(None),
                [r for r in b["records"] if r["kind"] != "billing_line"],
            )
        )
        unresolved["reservation"] = {"id": "rsv:synthetic-001", "status": "outstanding"}
        one = reconcile(unresolved)
        two = reconcile(copy.deepcopy(unresolved))
        self.assertEqual(one, two)
        self.assertEqual(one["preserved_reservations"], ["rsv:synthetic-001"])


if __name__ == "__main__":
    unittest.main()
