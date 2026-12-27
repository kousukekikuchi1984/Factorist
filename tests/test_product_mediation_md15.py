"""P12-MD15 (#234): reassess AST-MD-05..AST-MD-08 after MD13/MD14.

Repository-contained replays on fresh synthetic stores with
independent readers: bookkeeping-without-start (AST-MD-05),
rewound return-only delivery (AST-MD-06), historical arrival row
without supporting evidence (AST-MD-07), and unreachable-sibling
audit substitution (AST-MD-08). Each replay pairs the denial with
a legitimate positive control. Audit/fixture/doc evidence only --
no product behavior is changed or assumed from merge success.
Synthetic only; no live trial.
"""

from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.store import AdmissionDenied, RequestStore  # noqa: E402
from tb_audit import (  # noqa: E402
    discover_test_id,
    traced_test_id_texts,
    validate_assertion_refs,
    validate_mandatory_entries,
)
from test_product_mediation_md07_audit import (  # noqa: E402
    MANDATORY_ENTRY_IDS,
)
from test_product_mediation_md13 import (  # noqa: E402
    MediationArrivalEvidenceConsistencyTest,
)
from test_product_verification import NOW  # noqa: E402

COVERAGE_MAP = ROOT / "tests" / "fixtures" / "mediation-coverage-map.json"


class MediationReassessmentTest(MediationArrivalEvidenceConsistencyTest):
    def _set_active(self, rid, command_id, active=True):
        return self.store.set_mediation_request_active(
            self.actor("os:olga"), command_id,
            {"generation_id": "gen-md03-1", "request_id": rid,
             "product_id": "factorist"}, NOW, active=active)

    def test_ast_md05_bookkeeping_without_start_replay(self):
        admitted, reservation = self._open_gen()
        self.store.register_mediation_request(
            self.actor("os:olga"), "cmd-md15-reg-only",
            {"generation_id": "gen-md03-1", "request_id": "req-md15-reg",
             "product_id": "factorist"}, NOW)
        # Writer path: register-only bookkeeping cannot mint active.
        with self.assertRaises(AdmissionDenied) as ctx:
            self._set_active("req-md15-reg", "cmd-md15-fake-activate")
        self.assertEqual(ctx.exception.fields["reason"],
                         "mediation_activation_requires_allocation")
        self.assertEqual(
            self.store.get_mediation_request("gen-md03-1", "req-md15-reg")["state"],
            "registered")
        # Allocated bookkeeping is a recorded no-op, never active.
        self._register_alloc(1)
        noop = self._set_active("req-md05-1", "cmd-md15-noop", active=False)
        self.assertEqual(noop["state"], "allocated")
        # Positive control: protected delivery path starts legitimately.
        started = self._begin(admitted, reservation, "req-md05-1", "cmd-md15-begin-1")
        self.assertEqual(started["state"], "active")

    def test_ast_md06_rewound_return_replay(self):
        admitted, reservation = self._started_returned_first()
        self.assertEqual(self.store.mediation_unresolved_reason("gen-md03-1"),
                         "unresolved_delivery")
        # Historical rewind product: label reset without arrival.
        self.store._conn.execute(
            "UPDATE mediation_requests SET state = 'registered'"
            " WHERE generation_id = 'gen-md03-1' AND request_id = 'req-md05-1'")
        self.store._conn.commit()
        self._reopen()
        self._reopen()
        self.assertEqual(self.store.mediation_unresolved_reason("gen-md03-1"),
                         "unresolved_delivery")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._begin(admitted, reservation, "req-md05-2", "cmd-md15-begin-2")
        self.assertEqual(ctx.exception.fields["reason"], "unresolved_delivery")
        # Positive control (verified delayed arrival resolves) is
        # replayed in test_ast_md07_row_only_arrival_replay's sibling
        # MD13 delayed-arrival method mapped for AST-MD-06; here the
        # rewound label alone must never clear the block.

    def test_ast_md07_row_only_arrival_replay(self):
        admitted, reservation = self._started_returned_first()
        self._insert_arrival_row("req-md05-1")
        self._reopen()
        self._reopen()
        # Row preserved for diagnosis; uncertainty retained (reader path).
        self.assertIsNotNone(
            self.store.get_mediation_arrival("gen-md03-1", "req-md05-1"))
        self.assertEqual(self.store.mediation_unresolved_reason("gen-md03-1"),
                         "unresolved_delivery")
        starts_before = self._starts_count()
        with self.assertRaises(AdmissionDenied) as ctx:
            self._begin(admitted, reservation, "req-md05-2", "cmd-md15-begin-2")
        self.assertEqual(ctx.exception.fields["reason"], "unresolved_delivery")
        self.assertEqual(self._starts_count(), starts_before)

    def test_ast_md08_corrupt_map_rejected_replay(self):
        data = json.loads(COVERAGE_MAP.read_text(encoding="utf-8"))
        entry = next(e for e in data["entries"] if e["id"] == "AST-MD-05")
        texts = {tid: traced_test_id_texts(tid) for tid in entry["test_ids"]}
        # Clean entry validates against its own traced executions.
        self.assertEqual(validate_assertion_refs([entry], texts), [])
        # Exact sibling substitution is rejected with attribution.
        corrupt = copy.deepcopy(entry)
        corrupt["assertion_refs"] = ['self.assertFalse(noop["replayed"])']
        problems = validate_assertion_refs([corrupt], texts)
        self.assertTrue(any(pr.startswith("AST-MD-05:") and "noop" in pr
                            for pr in problems), problems)
        # Generic-prefix truncation is rejected as incomplete/generic.
        corrupt2 = copy.deepcopy(entry)
        corrupt2["assertion_refs"] = ['self.assertEqual(ctx.exception.fields["reason"],']
        problems2 = validate_assertion_refs([corrupt2], texts)
        self.assertTrue(any("incomplete or generic" in pr for pr in problems2), problems2)

    def test_md14_validator_rejections_replay(self):
        data = json.loads(COVERAGE_MAP.read_text(encoding="utf-8"))
        entries = data["entries"]
        # Removed mandatory evidence is rejected by the same validator.
        pruned = [e for e in entries if e["id"] != "MD09-AC1"]
        problems = validate_mandatory_entries(pruned, MANDATORY_ENTRY_IDS)
        self.assertTrue(any("MD09-AC1" in pr for pr in problems), problems)
        # Deleted case: undiscoverable and untraced.
        bogus = ("tests.test_product_mediation_md07_audit."
                 "MediationEndToEndTest.test_no_such_case")
        ok, _reason = discover_test_id(bogus)
        self.assertFalse(ok)
        synth = {"id": "SYNTH-DELETED", "test_ids": [bogus],
                 "assertion_refs": ["self.assertTrue(True)"]}
        problems2 = validate_assertion_refs([synth], {})
        self.assertTrue(any(bogus in pr for pr in problems2), problems2)
        # Unique counting without recursion into the audit class.
        unique_ids = sorted({t for e in entries for t in e["test_ids"]})
        self.assertEqual(len(unique_ids), len(set(unique_ids)))
        self.assertFalse(any("MediationCoverageAuditTest" in t for t in unique_ids))
        self.assertGreater(len(unique_ids), 53)

    def test_full_lifecycle_fresh_reader_two_reopens(self):
        sink_entries = []
        admitted, reservation = self._open_gen()
        bal_before = self.store.allowance_balances(
            reservation["allowance_key"], reservation["window_key"])
        self._register_alloc(1)
        self._register_alloc(2)
        self._register_alloc(3)

        # r1: clean settle.
        self._begin(admitted, reservation, "req-md05-1", "cmd-md15-begin-1")
        sink_entries.append("req-md05-1")
        self._arrive("req-md05-1", "cmd-md15-arrive-1")
        self._complete("req-md05-1", "cmd-md15-complete-1")
        self._fact("req-md05-1", "bill-md15-1", "cmd-md15-fact-1")
        settled1 = self._reconcile("req-md05-1", "cmd-md15-reconcile-1")
        self.assertEqual(settled1["billing_id"], "bill-md15-1")

        # Stop blocks begin; resume (latch) re-enables it.
        self._stop("product_pause", "cmd-md15-stop")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._begin(admitted, reservation, "req-md05-2", "cmd-md15-begin-stopped")
        self.assertEqual(ctx.exception.fields["reason"], "stop_active")
        self.store.resume_mediation_generation(
            self.actor("os:olga"), "cmd-md15-resume",
            {"generation_id": "gen-md03-1", "product_id": "factorist",
             "clears": "product_pause"}, NOW)

        # r2: delayed confirmation across two reopens + correction chain.
        self._begin(admitted, reservation, "req-md05-2", "cmd-md15-begin-2")
        sink_entries.append("req-md05-2")
        self._arrive("req-md05-2", "cmd-md15-arrive-2")
        self._reopen()
        self._reopen()
        recovered = self._recover("cmd-md15-recover-2")
        self.assertEqual(recovered["recovered"], ["req-md05-2"])
        self._complete("req-md05-2", "cmd-md15-complete-2")
        self._fact("req-md05-2", "bill-md15-a", "cmd-md15-fact-a")
        self._fact("req-md05-2", "bill-md15-b", "cmd-md15-fact-b",
                   corrects_billing_id="bill-md15-a")
        settled2 = self._reconcile("req-md05-2", "cmd-md15-reconcile-2")
        self.assertEqual(settled2["billing_id"], "bill-md15-b")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._reconcile("req-md05-2", "cmd-md15-reconcile-dup")
        self.assertEqual(ctx.exception.fields["reason"], "duplicate_settlement")

        # r3: verified non-start release.
        self._load_no_start_fact("req-md05-3")
        released = self.service.release_request(
            self.actor("os:olga"), "cmd-md15-release-3",
            {"generation_id": "gen-md03-1", "request_id": "req-md05-3",
             "product_id": "factorist", "proof_ref": "nostart-req-md05-3"}, NOW)
        self.assertEqual(released["state"], "released")

        closed = self.store.close_mediation_generation(
            self.actor("os:olga"), "cmd-md15-close",
            {"generation_id": "gen-md03-1", "product_id": "factorist"}, NOW)
        self.assertEqual(closed["state"], "closed")

        # Independent fresh reader verifies durable outcome.
        reader = RequestStore(self.db)
        self.addCleanup(reader.close)
        self.assertEqual(reader.get_mediation_generation("gen-md03-1")["state"], "closed")
        states = {r["request_id"]: r["state"]
                  for r in reader.list_mediation_requests("gen-md03-1")}
        self.assertEqual(states, {
            "req-md05-1": "billed", "req-md05-2": "billed", "req-md05-3": "released"})
        self.assertEqual(sink_entries, ["req-md05-1", "req-md05-2"])
        self.assertEqual(reader._conn.execute(
            "SELECT COUNT(*) FROM mediation_arrivals").fetchone()[0], 2)
        self.assertEqual(reader._conn.execute(
            "SELECT COUNT(*) FROM mediation_settlements").fetchone()[0], 2)
        events = reader.list_mediation_events("gen-md03-1")
        self.assertEqual([e["seq"] for e in events], list(range(1, len(events) + 1)))
        self.assertEqual(reader.allowance_balances(
            reservation["allowance_key"], reservation["window_key"]), bal_before)

    def test_slots_and_expiry_boundaries_replay(self):
        self._open_gen()
        slots = {}
        for idx in range(1, 102):
            rid = f"req-md15-slot-{idx}"
            self._register("gen-md03-1", rid, f"cmd-md15-reg-{idx}")
            if idx <= 100:
                result = self.store.allocate_mediation_request(
                    self.actor("os:olga"), f"cmd-md15-alloc-{idx}",
                    {"generation_id": "gen-md03-1", "request_id": rid,
                     "product_id": "factorist"}, NOW)
                self.assertEqual(result["slot"], idx)
                slots[idx] = result["slot"]
            else:
                with self.assertRaises(AdmissionDenied) as ctx:
                    self.store.allocate_mediation_request(
                        self.actor("os:olga"), f"cmd-md15-alloc-{idx}",
                        {"generation_id": "gen-md03-1", "request_id": rid,
                         "product_id": "factorist"}, NOW)
                self.assertEqual(ctx.exception.fields["reason"], "cap_exhausted")
        self.assertEqual([slots[i] for i in (79, 80, 81, 99, 100)],
                         [79, 80, 81, 99, 100])
        warnings = [e for e in self.store.list_mediation_events("gen-md03-1")
                    if e["event_kind"] == "slot_warning_emitted"]
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["reason_code"], "warning_threshold")

        # Expiry: allocation on an expired generation is refused.
        self.store._conn.execute(
            "UPDATE mediation_generations SET expires_at = '2000-01-01T00:00:00Z'"
            " WHERE generation_id = 'gen-md03-1'")
        self.store._conn.commit()
        with self.assertRaises(AdmissionDenied) as ctx:
            self._register("gen-md03-1", "req-md15-expired", "cmd-md15-reg-expired")
        self.assertEqual(ctx.exception.fields["reason"], "stale_generation")


if __name__ == "__main__":
    unittest.main()
