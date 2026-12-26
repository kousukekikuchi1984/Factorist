"""P12-MD06 (#203): uncertain-send recovery + independent reconciliation.

Deterministic interruptions at allocation/marker/arrival/response/
reconciliation boundaries, reopen-twice stability, verified
non-start release, billing-fact joins (delayed/duplicate/stale/
corrected/cross-request), and single settlement. Mediation
settlement never grants acceptance and never settles the allowance
reservation (accounting/authorization/acceptance stay distinct).
"""

from __future__ import annotations

import hashlib
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.mediation import MediationService  # noqa: E402
from factorist.store import AdmissionDenied, RequestStore  # noqa: E402
from test_product_mediation_md05 import MediationDeliveryTest  # noqa: E402
from test_product_verification import NOW  # noqa: E402


def _digest(label):
    return hashlib.sha256(label.encode()).hexdigest()


class MediationRecoveryTest(MediationDeliveryTest):
    def _register(self, generation_id, request_id, command_id):
        return self.store.register_mediation_request(
            self.actor("os:olga"), command_id,
            {"generation_id": generation_id, "request_id": request_id,
             "product_id": "factorist"}, NOW)

    def _preload_arrival_fact(self, rid, endpoint_digest=None):
        loaded = getattr(self.evidence_resolver, "_md11_loaded", None)
        if loaded is None:
            loaded = set()
            self.evidence_resolver._md11_loaded = loaded
        key = (f"arrival-{rid}", endpoint_digest or _digest(f"endpoint-{rid}"))
        if key in loaded:
            return
        loaded.add(key)
        self.evidence_resolver.load({
            "kind": "mediation_arrival",
            "scope": {"product_id": "factorist", "plan_id": self.plan_id},
            "subject": {},
            "source_authority": "synthetic_endpoint",
            "source_id": f"arrival-{rid}",
            "source_revision": "1",
            "source_content_digest": _digest(f"arrival-{rid}"),
            "row_locator": f"synthetic:arrival:{rid}",
            "normalized_row_digest": _digest(f"arrival-norm-{rid}"),
            "observed_at": NOW,
            "fields": {"generation_id": "gen-md03-1", "request_id": rid,
                       "endpoint_id": "endpoint-synthetic-1",
                       "endpoint_digest": endpoint_digest or _digest(f"endpoint-{rid}")},
        })

    def _arrive(self, rid, command_id, store=None, preload=True):
        if preload:
            self._preload_arrival_fact(rid)
        return (store or self.store).record_mediation_arrival(
            self.actor("os:olga"), command_id,
            {"generation_id": "gen-md03-1", "request_id": rid,
             "product_id": "factorist", "endpoint_id": "endpoint-synthetic-1",
             "arrival_ref": f"arrival-{rid}",
             "endpoint_digest": _digest(f"endpoint-{rid}")}, NOW)

    def _fact(self, rid, billing_id, command_id, store=None, preload=True, **overrides):
        payload = {
            "generation_id": "gen-md03-1", "request_id": rid,
            "product_id": "factorist", "billing_id": billing_id,
            "amount": 0, "currency": "USD",
            "source_digest": _digest(f"billing-{billing_id}"),
        }
        payload.update(overrides)
        if preload:
            self.evidence_resolver.load({
                "kind": "mediation_billing",
                "scope": {"product_id": "factorist", "plan_id": self.plan_id},
                "subject": {},
                "source_authority": "synthetic_billing",
                "source_id": billing_id,
                "source_revision": "1",
                "source_content_digest": _digest(f"billing-src-{billing_id}"),
                "row_locator": f"synthetic:billing:{billing_id}",
                "normalized_row_digest": _digest(f"billing-norm-{billing_id}"),
                "observed_at": NOW,
                "fields": {"generation_id": payload["generation_id"],
                           "request_id": rid, "amount": payload["amount"],
                           "currency": payload["currency"],
                           "source_digest": payload["source_digest"]},
            })
        return (store or self.store).record_mediation_billing_fact(
            self.actor("os:olga"), command_id, payload, NOW)

    def _reconcile(self, rid, command_id, store=None):
        return (store or self.store).reconcile_mediation_request(
            self.actor("os:olga"), command_id,
            {"generation_id": "gen-md03-1", "request_id": rid,
             "product_id": "factorist"}, NOW)

    def _reopen(self):
        self.store.close()
        reopened = RequestStore(self.db, evidence_resolver=self.evidence_resolver)
        self.addCleanup(reopened.close)
        self.store = reopened
        self.service = MediationService(reopened, self.host_binding,
                                        resolver=self.evidence_resolver)
        return reopened

    def _recover(self, command_id, store=None):
        return (store or self.store).recover_mediation_generation(
            self.actor("os:olga"), command_id,
            {"generation_id": "gen-md03-1", "product_id": "factorist"}, NOW)

    def test_crash_after_marker_recovery_blocks_all_downstream(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        self._register_alloc(2)
        self._register("gen-md03-1", "req-md06-3", "cmd-md06-reg-3")
        self._begin(admitted, reservation, "req-md05-1", "cmd-md06-begin-1")

        self._reopen()
        recovered = self._recover("cmd-md06-recover-1")
        self.assertEqual(recovered["recovered"], ["req-md05-1"])
        self.assertEqual(
            self.store.get_mediation_request("gen-md03-1", "req-md05-1")["state"],
            "ambiguous")

        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.allocate_mediation_request(
                self.actor("os:olga"), "cmd-md06-alloc-3",
                {"generation_id": "gen-md03-1", "request_id": "req-md06-3",
                 "product_id": "factorist"}, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "unresolved_exposure")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._begin(admitted, reservation, "req-md05-2", "cmd-md06-begin-2")
        self.assertEqual(ctx.exception.fields["reason"], "unresolved_exposure")
        self._stop("product_pause", "cmd-md06-stop")
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.resume_mediation_generation(
                self.actor("os:olga"), "cmd-md06-resume",
                {"generation_id": "gen-md03-1", "product_id": "factorist",
                 "clears": "product_pause"}, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "unresolved_exposure")

        self._reopen()
        again = self._recover("cmd-md06-recover-2")
        self.assertEqual(again["recovered"], [])
        self.assertEqual(
            self.store.get_mediation_request("gen-md03-1", "req-md05-1")["state"],
            "ambiguous")

    def test_arrival_then_crash_without_return_reconciles_once(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        self._begin(admitted, reservation, "req-md05-1", "cmd-md06-begin-1")
        self._arrive("req-md05-1", "cmd-md06-arrive-1")

        self._reopen()
        recovered = self._recover("cmd-md06-recover-1")
        self.assertEqual(recovered["recovered"], ["req-md05-1"])
        self.assertEqual(
            self.store.get_mediation_request("gen-md03-1", "req-md05-1")["state"],
            "arrived")

        self._fact("req-md05-1", "bill-1", "cmd-md06-fact-1")
        settled = self._reconcile("req-md05-1", "cmd-md06-reconcile-1")
        self.assertEqual(settled["billing_id"], "bill-1")
        self.assertEqual(
            self.store.get_mediation_request("gen-md03-1", "req-md05-1")["state"],
            "billed")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._reconcile("req-md05-1", "cmd-md06-reconcile-2")
        self.assertEqual(ctx.exception.fields["reason"], "duplicate_settlement")
        settlements = self.store._conn.execute(
            "SELECT COUNT(*) FROM mediation_settlements").fetchone()[0]
        self.assertEqual(settlements, 1)

        self._register("gen-md03-1", "req-md06-next", "cmd-md06-reg-next")
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.allocate_mediation_request(
                self.actor("os:olga"), "cmd-md06-alloc-next",
                {"generation_id": "gen-md03-1", "request_id": "req-md06-next",
                 "product_id": "factorist"}, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "unresolved_exposure")

    def test_return_without_arrival_unresolved_then_delayed_arrival_resolves(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        self._begin(admitted, reservation, "req-md05-1", "cmd-md06-begin-1")
        self._complete("req-md05-1", "cmd-md06-complete-1")
        self.assertEqual(self.store.mediation_unresolved_reason("gen-md03-1"),
                         "unresolved_delivery")

        self._register("gen-md03-1", "req-md06-2", "cmd-md06-reg-2")
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.allocate_mediation_request(
                self.actor("os:olga"), "cmd-md06-alloc-2",
                {"generation_id": "gen-md03-1", "request_id": "req-md06-2",
                 "product_id": "factorist"}, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "unresolved_delivery")

        self._arrive("req-md05-1", "cmd-md06-arrive-delayed")
        self.assertIsNone(self.store.mediation_unresolved_reason("gen-md03-1"))
        allocated = self.store.allocate_mediation_request(
            self.actor("os:olga"), "cmd-md06-alloc-2b",
            {"generation_id": "gen-md03-1", "request_id": "req-md06-2",
             "product_id": "factorist"}, NOW)
        self.assertEqual(allocated["state"], "allocated")

    def test_billing_delayed_duplicate_wrong_and_corrected(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        self._register_alloc(2)
        self._begin(admitted, reservation, "req-md05-1", "cmd-md06-begin-1")
        self._arrive("req-md05-1", "cmd-md06-arrive-1")
        self._complete("req-md05-1", "cmd-md06-complete-1")

        with self.assertRaises(AdmissionDenied) as ctx:
            self._reconcile("req-md05-1", "cmd-md06-reconcile-early")
        self.assertEqual(ctx.exception.fields["reason"], "billing_missing")

        self._fact("req-md05-2", "bill-wrong", "cmd-md06-fact-wrong")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._reconcile("req-md05-1", "cmd-md06-reconcile-wrong")
        self.assertEqual(ctx.exception.fields["reason"], "billing_missing")

        self._fact("req-md05-1", "bill-1", "cmd-md06-fact-1")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._fact("req-md05-1", "bill-1", "cmd-md06-fact-dup")
        self.assertEqual(ctx.exception.fields["reason"], "duplicate_billing_fact")

        self._fact("req-md05-1", "bill-2", "cmd-md06-fact-correct",
                   corrects_billing_id="bill-1")
        settled = self._reconcile("req-md05-1", "cmd-md06-reconcile-1")
        self.assertEqual(settled["billing_id"], "bill-2")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._fact("req-md05-1", "bill-3", "cmd-md06-fact-late",
                       corrects_billing_id="bill-2")
        self.assertEqual(ctx.exception.fields["reason"], "correction_after_settlement")
        settlements = self.store._conn.execute(
            "SELECT COUNT(*) FROM mediation_settlements").fetchone()[0]
        self.assertEqual(settlements, 1)

    def test_billing_unexpected_cost_and_future_fact_refused(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        with self.assertRaises(AdmissionDenied) as ctx:
            self._fact("req-md05-1", "bill-cost", "cmd-md06-fact-cost", amount=5)
        self.assertEqual(ctx.exception.fields["reason"], "unexpected_cost")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._fact("req-md05-1", "bill-future", "cmd-md06-fact-future",
                       observed_at="2027-01-01T00:00:00Z")
        self.assertEqual(ctx.exception.fields["reason"], "stale_evidence")

    def _load_no_start_fact(self, request_id):
        self.evidence_resolver.load({
            "kind": "mediation_no_start",
            "scope": {"product_id": "factorist", "plan_id": self.plan_id},
            "subject": {},
            "source_authority": "synthetic_host",
            "source_id": f"nostart-{request_id}",
            "source_revision": "1",
            "source_content_digest": _digest(f"nostart-{request_id}"),
            "row_locator": f"synthetic:nostart:{request_id}",
            "normalized_row_digest": _digest(f"nostart-norm-{request_id}"),
            "observed_at": NOW,
            "fields": {"generation_id": "gen-md03-1", "request_id": request_id,
                       "no_start": True},
        })

    def test_release_requires_verified_nonstart_and_never_recycles_seq(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        with self.assertRaises(AdmissionDenied) as ctx:
            self.service.release_request(
                self.actor("os:olga"), "cmd-md06-release-1",
                {"generation_id": "gen-md03-1", "request_id": "req-md05-1",
                 "product_id": "factorist", "proof_ref": "nostart-req-md05-1"}, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "nonstart_unproven")

        self._load_no_start_fact("req-md05-1")
        released = self.service.release_request(
            self.actor("os:olga"), "cmd-md06-release-1",
            {"generation_id": "gen-md03-1", "request_id": "req-md05-1",
             "product_id": "factorist", "proof_ref": "nostart-req-md05-1"}, NOW)
        self.assertEqual(released["state"], "released")
        seq_before = self.store.get_mediation_request(
            "gen-md03-1", "req-md05-1")["allocated_seq"]
        nxt = self._register_alloc(2)
        self.assertGreater(nxt["allocated_seq"], seq_before)

    def test_release_with_arrival_refused(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        self._begin(admitted, reservation, "req-md05-1", "cmd-md06-begin-1")
        self._arrive("req-md05-1", "cmd-md06-arrive-1")
        self._load_no_start_fact("req-md05-1")
        with self.assertRaises(AdmissionDenied) as ctx:
            self.service.release_request(
                self.actor("os:olga"), "cmd-md06-release-1",
                {"generation_id": "gen-md03-1", "request_id": "req-md05-1",
                 "product_id": "factorist", "proof_ref": "nostart-req-md05-1"}, NOW)
        self.assertEqual(ctx.exception.fields["reason"], "arrival_exists")

    def test_faults_at_boundaries_and_reopen_twice_single_posting(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)

        class Boom(Exception):
            pass

        def boom_hook(point):
            if point == "before_commit":
                raise Boom("boom")

        # Fault before send-start commit: marker rolls back.
        self.store._fault_hook = boom_hook
        with self.assertRaises(Boom):
            self._begin(admitted, reservation, "req-md05-1", "cmd-md06-begin-boom")
        self.assertEqual(
            self.store.get_mediation_request("gen-md03-1", "req-md05-1")["state"],
            "allocated")
        self.store._fault_hook = lambda point: None
        self._begin(admitted, reservation, "req-md05-1", "cmd-md06-begin-1")
        # Fault before arrival commit: no arrival row, retry succeeds.
        self.store._fault_hook = boom_hook
        with self.assertRaises(Boom):
            self._arrive("req-md05-1", "cmd-md06-arrive-boom")
        self.assertIsNone(self.store.get_mediation_arrival("gen-md03-1", "req-md05-1"))
        self.store._fault_hook = lambda point: None
        self._arrive("req-md05-1", "cmd-md06-arrive-1")
        self._complete("req-md05-1", "cmd-md06-complete-1")
        self._fact("req-md05-1", "bill-1", "cmd-md06-fact-1")

        bal_before = self.store.allowance_balances(
            reservation["allowance_key"], reservation["window_key"])
        accept_before = self.store._conn.execute(
            "SELECT COUNT(*) FROM acceptances").fetchone()[0]

        self._reopen()
        settled = self._reconcile("req-md05-1", "cmd-md06-reconcile-1")
        self.assertEqual(settled["billing_id"], "bill-1")
        self._reopen()
        again = self._reconcile("req-md05-1", "cmd-md06-reconcile-1")
        self.assertTrue(again["replayed"])
        with self.assertRaises(AdmissionDenied) as ctx:
            self._reconcile("req-md05-1", "cmd-md06-reconcile-2")
        self.assertEqual(ctx.exception.fields["reason"], "duplicate_settlement")
        settlements = self.store._conn.execute(
            "SELECT COUNT(*) FROM mediation_settlements").fetchone()[0]
        self.assertEqual(settlements, 1)
        bal_after = self.store.allowance_balances(
            reservation["allowance_key"], reservation["window_key"])
        self.assertEqual(bal_after, bal_before,
                         "mediation settlement must not settle the allowance reservation")
        accept_after = self.store._conn.execute(
            "SELECT COUNT(*) FROM acceptances").fetchone()[0]
        self.assertEqual(accept_after, accept_before,
                         "mediation settlement must not grant acceptance")


if __name__ == "__main__":
    unittest.main()
