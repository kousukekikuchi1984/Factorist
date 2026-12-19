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


def _valid_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _by_kind(bundle):
    grouped = {}
    malformed = False
    raw_records = bundle.get("records")
    if raw_records is None:
        raw_records = []
    elif not isinstance(raw_records, list):
        return grouped, True
    for record in raw_records:
        if not isinstance(record, dict):
            malformed = True
            continue
        grouped.setdefault(record.get("kind"), []).append(record)
    return grouped, malformed


def reconcile(bundle):
    """Return {status, reasons, preserved_reservations, block_work}."""
    reasons = []
    grouped, malformed_records = _by_kind(bundle)
    if malformed_records:
        reasons.append("malformed_record")
    attempt_id = bundle.get("attempt_id")
    reconciled_at = bundle.get("reconciled_at")

    for kind in KINDS:
        records = grouped.get(kind, [])
        if len(records) > 1:
            reasons.append(f"duplicate_record:{kind}")
        if not records:
            reasons.append(f"missing_record:{kind}")

    # Cross-attempt detection spans every record kind and the
    # bundle's own attempt id: more than one distinct attempt
    # reference anywhere is reuse across attempts.
    all_attempt_refs = set()
    if attempt_id:
        all_attempt_refs.add(attempt_id)
    for records in grouped.values():
        for record in records:
            if record.get("attempt_id"):
                all_attempt_refs.add(record["attempt_id"])
    if len(all_attempt_refs) > 1:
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
    if receipt and receipt.get("status") != "completed":
        reasons.append("receipt_not_completed")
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
        if billing.get("usage_scope") != "whole_attempt":
            reasons.append("counter_scope_incompatible")
        if not _valid_int(billing.get("amount")) or billing.get("amount") < 0:
            reasons.append("billing_amount_invalid")
        if billing.get("status") != "measured":
            reasons.append("billing_status_not_measured")
        started = ended = None
        if launch is not None:
            window = billing.get("window")
            window = window if isinstance(window, dict) else {}
            start, end = window.get("start"), window.get("end")
            started, ended = launch.get("started_at"), launch.get("ended_at")
            window_ok = _valid_int(start) and _valid_int(end) and start < end
            interval_ok = _valid_int(started) and _valid_int(ended) and started <= ended
            if not window_ok:
                reasons.append("billing_window_malformed")
            if not interval_ok:
                reasons.append("launch_interval_invalid")
            if window_ok and interval_ok and (started < start or ended > end):
                reasons.append("window_conflict")
        reported_at = billing.get("reported_at")
        # P12-RM08-F1 boundary semantics (aligned with product):
        # unknown/non-integer reported_at is unresolved; reported
        # at launch start is valid; one second before is unresolved;
        # reported after reconciliation stays billing_delayed.
        if not _valid_int(reported_at):
            reasons.append("billing_timing_unknown")
        else:
            if _valid_int(started) and reported_at < started:
                reasons.append("billing_reported_before_launch")
            if _valid_int(reconciled_at) and reported_at > reconciled_at:
                reasons.append("billing_delayed")

    status = "matched" if not reasons else "unresolved"
    reservation = bundle.get("reservation") or {}
    if status == "unresolved" and reservation.get("status") == "settled":
        # An already-settled reservation on an unresolved join is a
        # contradiction worth surfacing, not silent preservation.
        reasons.append("settled_reservation_unresolved")
    preserved = []
    if (
        status == "unresolved"
        and reservation.get("id")
        and reservation.get("status") not in ("settled", "released")
    ):
        preserved = [reservation["id"]]
    return {
        "status": status,
        "reasons": reasons,
        "preserved_reservations": preserved,
        "block_work": status != "matched",
    }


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

    def test_missing_launch_record_does_not_crash_timing(self):
        bundle = complete_bundle()
        bundle["records"] = [r for r in bundle["records"] if r["kind"] != "external_launch"]
        result = reconcile(bundle)
        self.assertEqual(result["status"], "unresolved")
        self.assertIn("missing_record:external_launch", result["reasons"])

    def test_before_launch_and_unknown_timing_unresolved(self):
        # P12-RM08-F1 aligned boundary semantics: reported one
        # second before launch start is unresolved; missing
        # reported_at is unknown timing; at launch start matches.
        bundle = complete_bundle()
        record(bundle, "billing_line")["reported_at"] = 999
        result = reconcile(bundle)
        self.assertEqual(result["status"], "unresolved")
        self.assertIn("billing_reported_before_launch", result["reasons"])
        bundle = complete_bundle()
        del record(bundle, "billing_line")["reported_at"]
        result = reconcile(bundle)
        self.assertIn("billing_timing_unknown", result["reasons"])
        bundle = complete_bundle()
        record(bundle, "billing_line")["reported_at"] = record(bundle, "external_launch")["started_at"]
        self.assertEqual(reconcile(bundle)["status"], "matched")

    def test_cross_attempt_reuse_across_kinds_and_bundle(self):
        # Admission/launch/verdict/contextist on attempt 002 while
        # the bundle and billing stay on 001: previously matched.
        def mutate(bundle):
            for kind in ("admission", "external_launch", "artifact_verdict", "contextist_record"):
                record(bundle, kind)["attempt_id"] = "attempt:synthetic-002"

        result = reconcile(mutated(mutate))
        self.assertEqual(result["status"], "unresolved")
        self.assertIn("cross_attempt_reuse", result["reasons"])
        self.assertTrue(result["block_work"])
        # Every record on 002 against bundle attempt 001.
        def mutate_all(bundle):
            for rec in bundle["records"]:
                if "attempt_id" in rec:
                    rec["attempt_id"] = "attempt:synthetic-002"

        result = reconcile(mutated(mutate_all))
        self.assertIn("cross_attempt_reuse", result["reasons"])

    def test_malformed_records_and_windows_fail_closed(self):
        def mutate_scalar(bundle):
            bundle["records"].append("not-a-record")

        result = reconcile(mutated(mutate_scalar))
        self.assertIn("malformed_record", result["reasons"])

        def mutate_window(bundle):
            record(bundle, "billing_line").pop("window")

        self.assertIn(
            "billing_window_malformed", reconcile(mutated(mutate_window))["reasons"]
        )

        def mutate_interval(bundle):
            del record(bundle, "external_launch")["ended_at"]

        self.assertIn(
            "launch_interval_invalid", reconcile(mutated(mutate_interval))["reasons"]
        )

        # Inverted launch intervals are malformed, not contained.
        def mutate_inverted(bundle):
            launch = record(bundle, "external_launch")
            launch["started_at"], launch["ended_at"] = 1100, 1000

        self.assertIn(
            "launch_interval_invalid", reconcile(mutated(mutate_inverted))["reasons"]
        )

        # Both malformations report independently (no elif hiding).
        def mutate_both(bundle):
            record(bundle, "billing_line").pop("window")
            launch = record(bundle, "external_launch")
            launch["started_at"], launch["ended_at"] = 1100, 1000

        both = reconcile(mutated(mutate_both))["reasons"]
        self.assertIn("billing_window_malformed", both)
        self.assertIn("launch_interval_invalid", both)

        # Non-list records container fails closed, never raises.
        bundle = complete_bundle()
        bundle["records"] = 5
        result = reconcile(bundle)
        self.assertEqual(result["status"], "unresolved")
        self.assertEqual(
            result["reasons"],
            ["malformed_record"]
            + [f"missing_record:{kind}" for kind in KINDS]
            + ["settled_reservation_unresolved"],
        )

    def test_billing_amount_and_status_must_be_measured(self):
        def mutate_amount(bundle):
            record(bundle, "billing_line")["amount"] = None

        self.assertIn(
            "billing_amount_invalid", reconcile(mutated(mutate_amount))["reasons"]
        )

        def mutate_negative(bundle):
            record(bundle, "billing_line")["amount"] = -5

        self.assertIn(
            "billing_amount_invalid", reconcile(mutated(mutate_negative))["reasons"]
        )

        def mutate_status(bundle):
            record(bundle, "billing_line")["status"] = "estimated"

        self.assertIn(
            "billing_status_not_measured",
            reconcile(mutated(mutate_status))["reasons"],
        )
        # Missing usage scope is not whole-attempt evidence.
        def mutate_scope(bundle):
            del record(bundle, "billing_line")["usage_scope"]

        self.assertIn(
            "counter_scope_incompatible", reconcile(mutated(mutate_scope))["reasons"]
        )

    def test_failed_receipt_does_not_match(self):
        def mutate(bundle):
            record(bundle, "receipt_report")["status"] = "failed"

        result = reconcile(mutated(mutate))
        self.assertEqual(result["status"], "unresolved")
        self.assertIn("receipt_not_completed", result["reasons"])

    def test_settled_reservation_on_unresolved_join_is_flagged(self):
        bundle = complete_bundle()
        bundle["records"] = [r for r in bundle["records"] if r["kind"] != "billing_line"]
        bundle["reservation"] = {"id": "rsv:synthetic-001", "status": "settled"}
        result = reconcile(bundle)
        self.assertIn("settled_reservation_unresolved", result["reasons"])
        self.assertEqual(result["preserved_reservations"], [])
        self.assertTrue(result["block_work"])

    def test_window_boundary_containment_matches(self):
        def mutate(bundle):
            record(bundle, "billing_line")["window"] = {"start": 1000, "end": 1100}

        self.assertEqual(reconcile(mutated(mutate))["status"], "matched")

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
