"""P12-MD11 (#215): independent provenance for arrivals/billing facts.

The authorized requester alone cannot manufacture delivery or
settlement: endpoint arrivals and billing facts must resolve to
matching protected synthetic observations (typed resolver, exact
scope/route/request/generation/identity/timing fields) both when
recorded and again at settlement point-of-use. Fail-closed on
missing/unavailable/mismatched provenance. Synthetic only.
"""

from __future__ import annotations

import hashlib
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.evidence_resolver import UnavailableResolver  # noqa: E402
from factorist.store import AdmissionDenied, RequestStore  # noqa: E402
from test_product_mediation_md06 import MediationRecoveryTest  # noqa: E402
from test_product_verification import NOW  # noqa: E402


def _digest(label):
    return hashlib.sha256(label.encode()).hexdigest()


class MediationProvenanceTest(MediationRecoveryTest):
    def _begin_arrive_ready(self, rid="req-md05-1"):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        self._begin(admitted, reservation, rid, f"cmd-md11-begin-{rid}")
        return admitted, reservation

    def test_requester_alone_cannot_manufacture_arrival(self):
        self._begin_arrive_ready()
        # No preloaded arrival fact: arbitrary IDs/digests refused.
        with self.assertRaises(AdmissionDenied) as ctx:
            self._arrive("req-md05-1", "cmd-md11-arrive-bogus", preload=False)
        self.assertEqual(ctx.exception.fields["reason"], "arrival_provenance_unverified")
        self.assertIsNone(self.store.get_mediation_arrival("gen-md03-1", "req-md05-1"))

    def test_copied_arrival_fact_for_other_request_refused(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        self._register_alloc(2)
        self._begin(admitted, reservation, "req-md05-1", "cmd-md11-begin-1")
        self._arrive("req-md05-1", "cmd-md11-arrive-1")
        self._complete("req-md05-1", "cmd-md11-complete-1")
        self._begin(admitted, reservation, "req-md05-2", "cmd-md11-begin-2")
        # Reuse req1's arrival_ref/digest for req2: fields bind req1.
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.record_mediation_arrival(
                self.actor("os:olga"), "cmd-md11-arrive-copied",
                {"generation_id": "gen-md03-1", "request_id": "req-md05-2",
                 "product_id": "factorist", "endpoint_id": "endpoint-synthetic-1",
                 "arrival_ref": "arrival-req-md05-1",
                 "endpoint_digest": _digest("endpoint-req-md05-1")}, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "arrival_provenance_unverified")
        self.assertIsNone(self.store.get_mediation_arrival("gen-md03-1", "req-md05-2"))

    def test_billing_fact_without_provenance_refused(self):
        self._begin_arrive_ready()
        self._arrive("req-md05-1", "cmd-md11-arrive-1")
        self._complete("req-md05-1", "cmd-md11-complete-1")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._fact("req-md05-1", "bill-md11-x", "cmd-md11-fact-x", preload=False)
        self.assertEqual(ctx.exception.fields["reason"], "billing_provenance_unverified")
        self.assertEqual(
            self.store.list_mediation_billing_facts("gen-md03-1", "req-md05-1"), [])
        with self.assertRaises(AdmissionDenied) as ctx:
            self._reconcile("req-md05-1", "cmd-md11-reconcile-x")
        self.assertEqual(ctx.exception.fields["reason"], "billing_missing")

    def test_billing_fact_field_mismatch_refused(self):
        self._begin_arrive_ready()
        self._arrive("req-md05-1", "cmd-md11-arrive-1")
        self._complete("req-md05-1", "cmd-md11-complete-1")
        # Fact asserts USD 0 but shares source_digest for another amount
        # via a second preload with mismatched amount: record with
        # payload amount 0 while resolver fact says amount 5.
        self.evidence_resolver.load({
            "kind": "mediation_billing",
            "scope": {"product_id": "factorist", "plan_id": self.plan_id},
            "subject": {}, "source_authority": "synthetic_billing",
            "source_id": "bill-md11-mismatch", "source_revision": "1",
            "source_content_digest": _digest("bill-md11-mismatch"),
            "row_locator": "synthetic:billing:bill-md11-mismatch",
            "normalized_row_digest": _digest("bill-md11-mismatch-norm"),
            "observed_at": NOW,
            "fields": {"generation_id": "gen-md03-1", "request_id": "req-md05-1",
                       "amount": 5, "currency": "USD",
                       "source_digest": _digest("billing-bill-md11-mismatch")},
        })
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.record_mediation_billing_fact(
                self.actor("os:olga"), "cmd-md11-fact-mismatch",
                {"generation_id": "gen-md03-1", "request_id": "req-md05-1",
                 "product_id": "factorist", "billing_id": "bill-md11-mismatch",
                 "amount": 0, "currency": "USD",
                 "source_digest": _digest("billing-bill-md11-mismatch")}, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "billing_provenance_unverified")

    def test_future_arrival_fact_refused(self):
        self._begin_arrive_ready()
        self.evidence_resolver.load({
            "kind": "mediation_arrival",
            "scope": {"product_id": "factorist", "plan_id": self.plan_id},
            "subject": {}, "source_authority": "synthetic_endpoint",
            "source_id": "arrival-future", "source_revision": "1",
            "source_content_digest": _digest("arrival-future"),
            "row_locator": "synthetic:arrival:future",
            "normalized_row_digest": _digest("arrival-future-norm"),
            "observed_at": "2027-01-01T00:00:00Z",
            "fields": {"generation_id": "gen-md03-1", "request_id": "req-md05-1",
                       "endpoint_id": "endpoint-synthetic-1",
                       "endpoint_digest": _digest("endpoint-req-md05-1")},
        })
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.record_mediation_arrival(
                self.actor("os:olga"), "cmd-md11-arrive-future",
                {"generation_id": "gen-md03-1", "request_id": "req-md05-1",
                 "product_id": "factorist", "endpoint_id": "endpoint-synthetic-1",
                 "arrival_ref": "arrival-future",
                 "endpoint_digest": _digest("endpoint-req-md05-1")}, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "arrival_provenance_unverified")

    def test_reconcile_reverifies_provenance_at_point_of_use(self):
        admitted, reservation = self._begin_arrive_ready()
        self._arrive("req-md05-1", "cmd-md11-arrive-1")
        self._complete("req-md05-1", "cmd-md11-complete-1")
        self._fact("req-md05-1", "bill-md11-1", "cmd-md11-fact-1")

        # A store whose resolver lost provenance refuses settlement.
        blind = RequestStore(self.db, evidence_resolver=UnavailableResolver())
        self.addCleanup(blind.close)
        with self.assertRaises(AdmissionDenied) as ctx:
            blind.reconcile_mediation_request(
                self.actor("os:olga"), "cmd-md11-reconcile-blind",
                {"generation_id": "gen-md03-1", "request_id": "req-md05-1",
                 "product_id": "factorist"}, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "arrival_provenance_unverified")
        self.assertIsNone(self.store.get_mediation_settlement("gen-md03-1", "req-md05-1"))

        settled = self._reconcile("req-md05-1", "cmd-md11-reconcile-1")
        self.assertEqual(settled["billing_id"], "bill-md11-1")

    def test_positive_path_after_reopen_exactly_one_posting(self):
        admitted, reservation = self._begin_arrive_ready()
        self._arrive("req-md05-1", "cmd-md11-arrive-1")
        self._complete("req-md05-1", "cmd-md11-complete-1")
        self._fact("req-md05-1", "bill-md11-1", "cmd-md11-fact-1")
        accept_before = self.store._conn.execute(
            "SELECT COUNT(*) FROM acceptances").fetchone()[0]
        self._reopen()
        settled = self._reconcile("req-md05-1", "cmd-md11-reconcile-1")
        self.assertFalse(settled["replayed"])
        with self.assertRaises(AdmissionDenied) as ctx:
            self._reconcile("req-md05-1", "cmd-md11-reconcile-2")
        self.assertEqual(ctx.exception.fields["reason"], "duplicate_settlement")
        self.assertEqual(self.store._conn.execute(
            "SELECT COUNT(*) FROM mediation_settlements").fetchone()[0], 1)
        self.assertEqual(self.store._conn.execute(
            "SELECT COUNT(*) FROM acceptances").fetchone()[0], accept_before)

    def test_correction_chain_and_settlement_race(self):
        admitted, reservation = self._begin_arrive_ready()
        self._arrive("req-md05-1", "cmd-md11-arrive-1")
        self._complete("req-md05-1", "cmd-md11-complete-1")
        self._fact("req-md05-1", "bill-md11-a", "cmd-md11-fact-a")
        self._fact("req-md05-1", "bill-md11-b", "cmd-md11-fact-b",
                   corrects_billing_id="bill-md11-a")
        settled = self._reconcile("req-md05-1", "cmd-md11-reconcile-1")
        self.assertEqual(settled["billing_id"], "bill-md11-b")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._fact("req-md05-1", "bill-md11-c", "cmd-md11-fact-c",
                       corrects_billing_id="bill-md11-b")
        self.assertEqual(ctx.exception.fields["reason"], "correction_after_settlement")

    def test_backdated_arrival_observed_at_refused(self):
        # Iceman R1 blocker: caller-supplied timing must bind to the
        # verified fact's observed_at.
        self._begin_arrive_ready()
        self._preload_arrival_fact("req-md05-1")
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.record_mediation_arrival(
                self.actor("os:olga"), "cmd-md11-arrive-backdated",
                {"generation_id": "gen-md03-1", "request_id": "req-md05-1",
                 "product_id": "factorist", "endpoint_id": "endpoint-synthetic-1",
                 "arrival_ref": "arrival-req-md05-1",
                 "endpoint_digest": _digest("endpoint-req-md05-1"),
                 "observed_at": "2020-01-01T00:00:00Z"}, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "arrival_provenance_unverified")
        self.assertIsNone(self.store.get_mediation_arrival("gen-md03-1", "req-md05-1"))

    def test_backdated_billing_observed_at_refused(self):
        self._begin_arrive_ready()
        self._arrive("req-md05-1", "cmd-md11-arrive-1")
        self._complete("req-md05-1", "cmd-md11-complete-1")
        self._preload_arrival_fact("req-md05-1")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._fact("req-md05-1", "bill-md11-backdated", "cmd-md11-fact-backdated",
                       observed_at="2020-01-01T00:00:00Z")
        self.assertEqual(ctx.exception.fields["reason"], "billing_provenance_unverified")
        self.assertEqual(
            self.store.list_mediation_billing_facts("gen-md03-1", "req-md05-1"), [])

    def test_reconcile_refuses_when_resolved_arrival_timing_conflicts(self):
        # Iceman R1 blocker follow-up: point-of-use re-verification must
        # bind stored arrival timing to the verified fact timing.
        self._begin_arrive_ready()
        self._arrive("req-md05-1", "cmd-md11-arrive-1")
        self._complete("req-md05-1", "cmd-md11-complete-1")
        self._fact("req-md05-1", "bill-md11-1", "cmd-md11-fact-1")
        # Replace resolver fact with same identity/fields but conflicting
        # observed_at; reconcile must refuse rather than settle.
        self.evidence_resolver._facts.clear()
        if hasattr(self.evidence_resolver, "_md11_loaded"):
            self.evidence_resolver._md11_loaded.clear()
        # Restore billing fact provenance (already recorded) without
        # recording a new billing row.
        self.evidence_resolver.load({
            "kind": "mediation_billing",
            "scope": {"product_id": "factorist", "plan_id": self.plan_id},
            "subject": {}, "source_authority": "synthetic_billing",
            "source_id": "bill-md11-1", "source_revision": "1",
            "source_content_digest": _digest("billing-src-bill-md11-1"),
            "row_locator": "synthetic:billing:bill-md11-1",
            "normalized_row_digest": _digest("billing-norm-bill-md11-1"),
            "observed_at": NOW,
            "fields": {"generation_id": "gen-md03-1", "request_id": "req-md05-1",
                       "amount": 0, "currency": "USD",
                       "source_digest": _digest("billing-bill-md11-1")},
        })
        self.evidence_resolver.load({
            "kind": "mediation_arrival",
            "scope": {"product_id": "factorist", "plan_id": self.plan_id},
            "subject": {}, "source_authority": "synthetic_endpoint",
            "source_id": "arrival-req-md05-1", "source_revision": "2",
            "source_content_digest": _digest("arrival-req-md05-1-r2"),
            "row_locator": "synthetic:arrival:req-md05-1",
            "normalized_row_digest": _digest("arrival-norm-req-md05-1-r2"),
            "observed_at": "2020-01-01T00:00:00Z",
            "fields": {"generation_id": "gen-md03-1", "request_id": "req-md05-1",
                       "endpoint_id": "endpoint-synthetic-1",
                       "endpoint_digest": _digest("endpoint-req-md05-1")},
        })
        with self.assertRaises(AdmissionDenied) as ctx:
            self._reconcile("req-md05-1", "cmd-md11-reconcile-timing-conflict")
        self.assertEqual(ctx.exception.fields["reason"], "arrival_provenance_unverified")
        self.assertIsNone(self.store.get_mediation_settlement("gen-md03-1", "req-md05-1"))


if __name__ == "__main__":
    unittest.main()
